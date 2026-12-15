import unittest
from unittest.mock import Mock, patch

from common.review_sync import collect_new_reviews, reply_hash, select_new_reviews


def review(review_id: str) -> dict:
    return {"id": review_id}


def _id(item: dict) -> str:
    return item["id"]


class AutoReplyTests(unittest.TestCase):
    """Auto-send fires iff the app opted in, the RAG gate produced a reply, AND
    the vetter approved it.

    The gate (>= K strong human-precedent examples) lives upstream in the
    suggestion_generator, so here a present suggestion means the gate passed and
    an absent one (None) means it closed. The vetter (judge loop) decides which
    drafts are safe to send; ``approved`` simulates its verdict — None = approve
    every draft unchanged, {} = hold all, a dict = the revised text(s) to send.
    """

    def _collect(self, *, suggestion, rating, auto_enabled, reply_sender=None, approved=None, reason=None):
        state = {"last_review_id": "r0", "reviews": {"r0": {}}, "posted_ids": ["r0"]}
        reviews = [review("r1"), review("r0")]  # r1 is new, r0 is the boundary

        def normalizer(r, s):
            return {
                "platform": "playstore",
                "review_id": r["id"],
                "rating": rating,
                "title": None,
                "body": "Great app",
                "suggested_reply": s,
                "replied": False,
                "reply_text": None,
                "auto_replied": False,
            }

        # suggestion is the reply string (gate passed) or None (gate closed).
        suggestions = {"r1": suggestion} if suggestion is not None else {}
        # When `reason` is set, drive the real provider contract: the generator
        # returns (replies, reasons). Otherwise return a bare dict to also cover
        # the back-compat path review_sync tolerates.
        reasons = {"r1": reason} if reason else {}
        generator = (
            (lambda new: (suggestions, reasons)) if reason else (lambda new: suggestions)
        )

        # The vetter returns per-id OUTCOMES: {id: {approved, reply, attempts, reason}}.
        # `approved` is None (approve all unchanged), {} (hold all), or {id: revised}.
        def _outcomes(drafts):
            out = {}
            for rid, txt in drafts.items():
                if approved is None:
                    out[rid] = {"approved": True, "reply": txt, "attempts": 1, "reason": ""}
                elif rid in approved:
                    out[rid] = {"approved": True, "reply": approved[rid], "attempts": 2, "reason": ""}
                else:
                    out[rid] = {"approved": False, "reply": None, "attempts": 3,
                                "reason": "held by the reviewer", "draft": f"{txt} (revised)"}
            return out

        vetter = _outcomes
        with patch("common.review_sync.save_state"):
            entries = collect_new_reviews(
                "playstore", reviews, state, initial_sync=False,
                review_id_getter=_id, normalizer=normalizer,
                reply_sent_key="google_reply_sent", stop_at_boundary=False,
                suggestion_generator=generator,
                reply_sender=reply_sender, auto_reply_enabled=auto_enabled,
                autosend_vetter=vetter,
            )
        return entries, state

    def test_auto_sends_and_records_when_opted_in_with_a_suggestion(self):
        sender = Mock()
        entries, state = self._collect(
            suggestion="Thanks!", rating=5, auto_enabled=True, reply_sender=sender,
        )
        sender.assert_called_once_with("r1", "Thanks!")
        self.assertTrue(entries[0]["auto_replied"])
        self.assertTrue(entries[0]["replied"])
        self.assertEqual(entries[0]["reply_text"], "Thanks!")
        recorded = state["reviews"]["r1"]
        self.assertTrue(recorded["auto_replied"])
        self.assertTrue(recorded["google_reply_sent"])
        self.assertIn("last_sent_reply_hash", recorded)
        self.assertIn("replied_at", recorded)

    def test_low_rating_still_auto_sends_when_gate_produced_a_reply(self):
        # No rating floor anymore: a 1-star review with a gated reply auto-sends.
        sender = Mock()
        entries, _ = self._collect(
            suggestion="Please contact the provider's support.",
            rating=1, auto_enabled=True, reply_sender=sender,
        )
        sender.assert_called_once_with("r1", "Please contact the provider's support.")
        self.assertTrue(entries[0]["auto_replied"])

    def test_suggest_reason_is_surfaced_when_no_reply_was_drafted(self):
        # Gate closed / Codex failed → no suggestion, but the raw cause rides
        # along on the entry so the dashboard can show why the box is empty.
        entries, _ = self._collect(
            suggestion=None, rating=2, auto_enabled=True,
            reason="Codex exited 1: model_not_supported",
        )
        self.assertIsNone(entries[0]["suggested_reply"])
        self.assertEqual(entries[0]["suggest_reason"], "Codex exited 1: model_not_supported")

    def test_no_suggest_reason_key_when_a_reply_was_drafted(self):
        # A review that got a draft must not carry a stale reason.
        entries, _ = self._collect(
            suggestion="Thanks!", rating=5, auto_enabled=False,
            reason="should be ignored because there is a reply",
        )
        self.assertNotIn("suggest_reason", entries[0])

    def test_not_sent_when_app_not_opted_in(self):
        sender = Mock()
        entries, state = self._collect(
            suggestion="Thanks!", rating=5, auto_enabled=False, reply_sender=sender,
        )
        sender.assert_not_called()
        self.assertFalse(entries[0]["auto_replied"])
        # The suggestion is still shown on the dashboard for a manual send.
        self.assertEqual(entries[0]["suggested_reply"], "Thanks!")

    def test_not_sent_when_gate_closed_no_suggestion(self):
        sender = Mock()
        entries, _ = self._collect(
            suggestion=None, rating=5, auto_enabled=True, reply_sender=sender,
        )
        sender.assert_not_called()
        self.assertFalse(entries[0]["auto_replied"])
        self.assertIsNone(entries[0]["suggested_reply"])

    def test_send_failure_leaves_review_pending(self):
        sender = Mock(side_effect=RuntimeError("store rejected"))
        entries, state = self._collect(
            suggestion="Thanks!", rating=5, auto_enabled=True, reply_sender=sender,
        )
        sender.assert_called_once()
        self.assertFalse(entries[0]["auto_replied"])
        recorded = state["reviews"]["r1"]
        self.assertFalse(recorded.get("auto_replied"))
        self.assertFalse(recorded.get("google_reply_sent"))
        self.assertNotIn("last_sent_reply_hash", recorded)

    def test_not_sent_when_vetter_holds_the_draft(self):
        # The gate produced a draft, but the vetter approved nothing -> no send;
        # the draft is still shown on the dashboard for a human, with a held note.
        sender = Mock()
        entries, _ = self._collect(
            suggestion="Thanks!", rating=5, auto_enabled=True, reply_sender=sender, approved={},
        )
        sender.assert_not_called()
        self.assertFalse(entries[0]["auto_replied"])
        self.assertEqual(entries[0]["suggested_reply"], "Thanks!")
        # The dashboard entry explains the hold (outcome + attempts + reason).
        self.assertEqual(entries[0]["vet_outcome"], "held")
        self.assertEqual(entries[0]["vet_attempts"], 3)
        self.assertIn("held", entries[0]["vet_reason"])

    def test_auto_sent_entry_carries_vet_attempts(self):
        entries, _ = self._collect(
            suggestion="Thanks!", rating=5, auto_enabled=True, reply_sender=Mock(),
        )
        self.assertTrue(entries[0]["auto_replied"])
        self.assertEqual(entries[0]["vet_outcome"], "auto_sent")
        self.assertEqual(entries[0]["vet_attempts"], 1)

    def test_vetter_revision_is_the_text_actually_sent(self):
        # When the vetting loop regenerates, the REVISED reply is sent/recorded,
        # while the dashboard draft keeps the original suggestion.
        sender = Mock()
        entries, state = self._collect(
            suggestion="Thanks!", rating=5, auto_enabled=True, reply_sender=sender,
            approved={"r1": "Revised, safer reply."},
        )
        sender.assert_called_once_with("r1", "Revised, safer reply.")
        self.assertEqual(entries[0]["reply_text"], "Revised, safer reply.")
        self.assertEqual(entries[0]["suggested_reply"], "Thanks!")  # draft unchanged
        self.assertEqual(
            state["reviews"]["r1"]["last_sent_reply_hash"], reply_hash("Revised, safer reply.")
        )

    def test_approved_revision_is_shown_when_send_fails(self):
        # An approved (possibly REVISED) reply whose store send fails must surface
        # the APPROVED text on the dashboard for manual send — not the original
        # first draft (which the judge may have failed on attempt 1).
        sender = Mock(side_effect=RuntimeError("store rejected"))
        entries, _ = self._collect(
            suggestion="Thanks!", rating=5, auto_enabled=True, reply_sender=sender,
            approved={"r1": "Revised, safer reply."},
        )
        sender.assert_called_once()
        self.assertFalse(entries[0]["auto_replied"])
        self.assertEqual(entries[0]["vet_outcome"], "send_failed")
        self.assertEqual(entries[0]["reply_text"], "Revised, safer reply.")

    def test_held_reply_offers_the_closest_draft(self):
        # A held reply offers the closest-to-passing draft as the human's starting
        # point (not the original first draft); the reason still explains the hold.
        entries, _ = self._collect(
            suggestion="Thanks!", rating=5, auto_enabled=True, reply_sender=Mock(), approved={},
        )
        self.assertEqual(entries[0]["vet_outcome"], "held")
        self.assertEqual(entries[0]["reply_text"], "Thanks! (revised)")

    def _save_count(self, *, suggestion, auto_enabled, reply_sender):
        """Run a 1-new-review collect and return how many times save_state fired."""
        state = {"last_review_id": "r0", "reviews": {"r0": {}}, "posted_ids": ["r0"]}
        reviews = [review("r1"), review("r0")]
        suggestions = {"r1": suggestion} if suggestion is not None else {}
        with patch("common.review_sync.save_state") as save:
            collect_new_reviews(
                "playstore", reviews, state, initial_sync=False,
                review_id_getter=_id, normalizer=lambda r, s: {"review_id": r["id"], "suggested_reply": s},
                reply_sent_key="google_reply_sent", stop_at_boundary=False,
                suggestion_generator=lambda new: suggestions,
                reply_sender=reply_sender, auto_reply_enabled=auto_enabled,
                autosend_vetter=lambda drafts: {
                    rid: {"approved": True, "reply": txt, "attempts": 1, "reason": ""}
                    for rid, txt in drafts.items()
                },
            )
        return save.call_count

    def test_state_checkpointed_mid_loop_only_after_an_auto_send(self):
        # An auto-send is an irreversible side effect: checkpoint mid-loop (1) AND
        # at end-of-loop (1) so a crash can't cause a duplicate public reply.
        self.assertEqual(
            self._save_count(suggestion="Thanks!", auto_enabled=True, reply_sender=Mock()), 2
        )

    def test_state_saved_once_when_nothing_is_auto_sent(self):
        # No send => no mid-loop network PUT per review; the single end-of-loop save
        # is enough (re-collecting an un-replied review next run is idempotent).
        self.assertEqual(
            self._save_count(suggestion=None, auto_enabled=True, reply_sender=Mock()), 1
        )


class BoundarySelectionTests(unittest.TestCase):
    def test_google_scan_does_not_shadow_review_below_edited_boundary(self):
        # Google sorts by lastModified: the boundary review was edited and now
        # sorts above a genuinely-new review. Without stop_at_boundary the new
        # review must still be selected.
        reviews = [review("boundary"), review("new"), review("old")]
        state = {
            "last_review_id": "boundary",
            "reviews": {"boundary": {}},
            "posted_ids": ["boundary", "old"],
        }

        result = select_new_reviews(
            reviews, state, review_id_getter=_id, stop_at_boundary=False,
        )

        self.assertEqual([item["id"] for item in result], ["new"])

    def test_apple_scan_still_stops_at_boundary(self):
        reviews = [review("new"), review("boundary"), review("below")]
        state = {
            "last_review_id": "boundary",
            "reviews": {"boundary": {}},
            "posted_ids": ["boundary"],
        }

        result = select_new_reviews(
            reviews, state, review_id_getter=_id, stop_at_boundary=True,
        )

        self.assertEqual([item["id"] for item in result], ["new"])

    def test_first_run_baselines_and_posts_nothing_then_only_new_after(self):
        # First run posts NOTHING — it just records every existing review as seen
        # and marks the app baselined. Only reviews that arrive AFTER connection
        # are posted on later runs.
        state = {"posted_ids": [], "reviews": {}}
        window = [review(f"r{n}") for n in range(9, 0, -1)]  # r9 newest .. r1

        with patch("common.review_sync.save_state"):
            entries = collect_new_reviews(
                "playstore", window, state, initial_sync=True,
                review_id_getter=_id, normalizer=lambda r, s: {"review_id": r["id"]},
                reply_sent_key="google_reply_sent", stop_at_boundary=False,
            )
        self.assertEqual(entries, [])  # nothing published on the baseline run
        self.assertTrue(state["baselined"])
        self.assertEqual(set(state["posted_ids"]), {f"r{n}" for n in range(1, 10)})

        # Second run: window now also holds new reviews r10 and r11.
        window2 = [review(f"r{n}") for n in range(11, 0, -1)]
        with patch("common.review_sync.save_state"):
            entries2 = collect_new_reviews(
                "playstore", window2, state, initial_sync=False,
                review_id_getter=_id, normalizer=lambda r, s: {"review_id": r["id"]},
                reply_sent_key="google_reply_sent", stop_at_boundary=False,
            )
        self.assertEqual([e["review_id"] for e in entries2], ["r10", "r11"])  # old r1-r9 never published

    def test_first_run_with_zero_reviews_still_posts_the_first_review_later(self):
        # App connected while it had no reviews: the baseline run sets the flag
        # even with an empty window, so the first real review is NOT missed.
        state = {"posted_ids": [], "reviews": {}}
        with patch("common.review_sync.save_state"):
            entries = collect_new_reviews(
                "playstore", [], state, initial_sync=True,
                review_id_getter=_id, normalizer=lambda r, s: {"review_id": r["id"]},
                reply_sent_key="google_reply_sent", stop_at_boundary=False,
            )
        self.assertEqual(entries, [])
        self.assertTrue(state["baselined"])
        self.assertIsNone(state.get("last_review_id"))

        # A review now appears; the run is incremental (baselined) and posts it.
        with patch("common.review_sync.save_state"):
            entries2 = collect_new_reviews(
                "playstore", [review("r1")], state, initial_sync=False,
                review_id_getter=_id, normalizer=lambda r, s: {"review_id": r["id"]},
                reply_sent_key="google_reply_sent", stop_at_boundary=False,
            )
        self.assertEqual([e["review_id"] for e in entries2], ["r1"])


if __name__ == "__main__":
    unittest.main()
