import os
import unittest
from unittest.mock import Mock, patch

from common.publish import (
    build_list,
    decode_payload,
    encode_payload,
    notify_slack,
    publish,
    write_run_summary,
)
from common.review_sync import collect_new_reviews


def entry(platform: str, review_id: str, **overrides) -> dict:
    base = {
        "platform": platform,
        "review_id": review_id,
        "rating": 4,
        "title": None,
        "body": "text",
        "reviewer": "A",
        "territory_or_language": "en",
        "reviewed_at": f"2026-09-0{review_id[-1] if review_id[-1].isdigit() else '1'}T00:00:00+00:00",
        "detected_at": "2026-09-04T00:00:00+00:00",
        "suggested_reply": "Thanks!",
        "replied": False,
        "reply_text": None,
    }
    base.update(overrides)
    return base
  

APP = {"appname": "App Name", "appcode": "appcode", "infisical_slug": "slug"}


class BuildListTests(unittest.TestCase):
    def states(self, appstore_reviews=None, playstore_reviews=None) -> dict:
        return {
            "appstore": {"reviews": appstore_reviews or {}},
            "playstore": {"reviews": playstore_reviews or {}},
        }

    def test_payload_roundtrip_is_plain_json(self):
        payload = {"app_details": APP, "reviews": [entry("appstore", "r1")]}
        blob = encode_payload(payload)
        self.assertIn('"reviews"', blob)  # plain, human-inspectable JSON
        self.assertEqual(decode_payload(blob), payload)
        self.assertIsNone(decode_payload("not json"))

    def test_keeps_unreplied_previous_and_appends_new(self):
        previous = {"reviews": [entry("appstore", "old1")]}
        states = self.states(appstore_reviews={"old1": {}, "new1": {}})

        result = build_list(previous, states, [entry("appstore", "new1")], APP)

        ids = {item["review_id"] for item in result["reviews"]}
        self.assertEqual(ids, {"old1", "new1"})
        self.assertEqual(result["app_details"], APP)
        self.assertEqual(result["app_details"]["appcode"], "appcode")

    def test_drops_replied_and_pruned_entries(self):
        previous = {
            "reviews": [
                entry("appstore", "replied1"),
                entry("appstore", "pruned1"),
                entry("playstore", "console1"),
                entry("appstore", "keep1"),
            ]
        }
        states = self.states(
            appstore_reviews={
                "replied1": {"last_sent_reply_hash": "abc"},
                "keep1": {},
                # pruned1 absent from state entirely
            },
            playstore_reviews={"console1": {"google_reply_sent": True}},
        )

        result = build_list(previous, states, [], APP)

        ids = {item["review_id"] for item in result["reviews"]}
        self.assertEqual(ids, {"keep1"})

    def test_reconciles_stale_auto_replied_entry_from_state(self):
        # Entry (carried from a stale R2 file) says not replied, but state is the
        # authority and says it was auto-replied. Output must reflect state so the
        # dashboard shows the badge, not an editable Reply button (no duplicate).
        stale = entry("playstore", "r1", auto_replied=False, replied=False, reply_text=None)
        states = {
            "appstore": {"reviews": {}},
            "playstore": {
                "reviews": {
                    "r1": {
                        "auto_replied": True,
                        "google_reply_sent": True,
                        "last_sent_reply_hash": "h",
                    }
                }
            },
        }

        result = build_list({"reviews": [stale]}, states, [], APP)

        self.assertEqual(len(result["reviews"]), 1)
        self.assertTrue(result["reviews"][0]["auto_replied"])
        self.assertTrue(result["reviews"][0]["replied"])

    def test_deduplicates_and_sorts_newest_first(self):
        previous = {"reviews": [entry("appstore", "r1", reviewed_at="2026-09-01T00:00:00+00:00")]}
        states = self.states(appstore_reviews={"r1": {}, "r2": {}})
        new = [
            entry("appstore", "r1"),  # duplicate of previous
            entry("appstore", "r2", reviewed_at="2026-09-03T00:00:00+00:00"),
        ]

        result = build_list(previous, states, new, APP)

        self.assertEqual([item["review_id"] for item in result["reviews"]], ["r2", "r1"])


class PublishRunSummaryTests(unittest.TestCase):
    """The recorded run summary must count what the dashboard shows: new AND pending."""

    def _publish(self, new_entries, states):
        with patch("common.publish.download_current", return_value=None), patch(
            "common.publish.upload"
        ), patch("common.publish.write_run_summary") as record:
            publish(APP, states, new_entries)
        return record

    def test_records_only_pending_new_reviews(self):
        # Two freshly-fetched reviews, but "answered1" already had a store reply
        # (its reply_sent flag is set) so it is filtered off the dashboard.
        new_entries = [entry("appstore", "new1"), entry("appstore", "answered1")]
        states = {
            "appstore": {
                "reviews": {
                    "new1": {},
                    "answered1": {"apple_reply_sent": True},
                }
            },
            "playstore": {"reviews": {}},
        }

        record = self._publish(new_entries, states)

        record.assert_called_once_with(APP, 1, 0)  # not 2 — the replied one is excluded

    def test_records_all_when_every_new_review_is_pending(self):
        new_entries = [entry("appstore", "n1"), entry("playstore", "n2")]
        states = {
            "appstore": {"reviews": {"n1": {}}},
            "playstore": {"reviews": {"n2": {}}},
        }

        record = self._publish(new_entries, states)

        record.assert_called_once_with(APP, 2, 0)

    def test_no_summary_written_when_no_pending_new_reviews(self):
        # A freshly-fetched review that already had a store reply is recorded but
        # filtered off the dashboard → 0 pending → no run summary PUT.
        new_entries = [entry("appstore", "answered1")]
        states = {
            "appstore": {"reviews": {"answered1": {"apple_reply_sent": True}}},
            "playstore": {"reviews": {}},
        }

        record = self._publish(new_entries, states)

        record.assert_not_called()

    def test_auto_replied_entry_stays_pending_and_is_counted(self):
        # An auto-replied review: its state carries auto_replied + a reply hash,
        # yet it must remain on the dashboard (badge) and be counted as auto.
        new_entries = [
            entry("playstore", "auto1", auto_replied=True, replied=True, reply_text="Thanks!"),
        ]
        states = {
            "appstore": {"reviews": {}},
            "playstore": {
                "reviews": {
                    "auto1": {
                        "auto_replied": True,
                        "google_reply_sent": True,
                        "last_sent_reply_hash": "abc",
                    }
                }
            },
        }

        record = self._publish(new_entries, states)

        record.assert_called_once_with(APP, 1, 1)  # pending=1, auto=1


class CollectNewReviewsTests(unittest.TestCase):
    def test_first_run_baselines_and_returns_no_entries(self):
        state = {"reviews": {}, "posted_ids": []}
        reviews = [{"id": f"r{n}"} for n in range(7, 0, -1)]  # newest first

        with patch("common.review_sync.save_state"):
            entries = collect_new_reviews(
                "appstore",
                reviews,
                state,
                initial_sync=True,
                review_id_getter=lambda r: r["id"],
                normalizer=lambda r, s: {"platform": "appstore", "review_id": r["id"], "suggested_reply": s},
                reply_sent_key="apple_reply_sent",
                suggestion_generator=lambda new: {r["id"]: "AI!" for r in new},
            )

        self.assertEqual(entries, [])  # nothing posted on the baseline run
        self.assertTrue(state["baselined"])
        self.assertEqual(state["last_review_id"], "r7")
        self.assertEqual(state["reviews"], {})  # no reviews recorded as pending
        self.assertEqual(set(state["posted_ids"]), {f"r{n}" for n in range(1, 8)})

    def test_incremental_collect_respects_boundary_and_dedup(self):
        state = {"last_review_id": "r5", "reviews": {"r5": {}}, "posted_ids": ["r5", "r4"]}
        reviews = [{"id": "r7"}, {"id": "r6"}, {"id": "r5"}, {"id": "r4"}]

        with patch("common.review_sync.save_state"):
            entries = collect_new_reviews(
                "appstore",
                reviews,
                state,
                initial_sync=False,
                review_id_getter=lambda r: r["id"],
                normalizer=lambda r, s: {"platform": "appstore", "review_id": r["id"]},
                reply_sent_key="apple_reply_sent",
                stop_at_boundary=True,
            )

        self.assertEqual([e["review_id"] for e in entries], ["r6", "r7"])  # oldest-first
        self.assertEqual(state["last_review_id"], "r7")


class NotifySlackMessageTests(unittest.TestCase):
    def test_combined_message_lists_apps_and_run_totals(self):
        inst = Mock()
        with patch.dict(os.environ, {"SITE_BASE_URL": "https://x.example"}), patch(
            "common.publish.SlackClient", return_value=inst
        ):
            notify_slack(7, 5, ["Kayak", "Hotels.com", "Skyscanner"])
        text = inst.post_review.call_args.args[0]
        self.assertIn("*Apps:* Kayak, Hotels.com, Skyscanner", text)
        self.assertIn("*New Reviews:* 7", text)
        self.assertIn("*Auto-replied:* 5", text)
        self.assertIn("*Needs manual reply:* 2", text)  # 7 - 5
        # Links to the single combined dashboard root — never a per-app ?app= link.
        self.assertIn("*Dashboard:* https://x.example/", text)
        self.assertNotIn("?app=", text)

    def test_no_message_when_no_new_reviews(self):
        with patch("common.publish.SlackClient") as slack:
            notify_slack(0, 0, [])
        slack.assert_not_called()


class WriteRunSummaryTests(unittest.TestCase):
    def test_writes_runs_key_stamped_with_run_id(self):
        with patch.dict(os.environ, {"R2_DATA_PREFIX": "pfx", "GITHUB_RUN_ID": "RUN42"}), patch(
            "common.publish.put_json"
        ) as put:
            write_run_summary(APP, 5, 2)
        key, payload = put.call_args.args
        self.assertEqual(key, "pfx/runs/appcode.json")  # under the runs/ prefix
        self.assertEqual(payload["run_id"], "RUN42")
        self.assertEqual(payload["new"], 5)
        self.assertEqual(payload["auto"], 2)
        self.assertEqual(payload["manual"], 3)  # new - auto
        self.assertEqual(payload["appcode"], "appcode")


if __name__ == "__main__":
    unittest.main()
