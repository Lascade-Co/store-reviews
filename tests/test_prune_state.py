import unittest
from datetime import datetime, timedelta, timezone

from prune_state import OPEN_POLL_WINDOW_DAYS, REPLY_EDIT_WINDOW_DAYS, prune_inactive


NOW = datetime(2026, 8, 14, 12, 0, 0, tzinfo=timezone.utc)


def days_ago(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat()


def prune(reviews: dict, posted_ids=None) -> dict:
    state = {"reviews": reviews, "posted_ids": list(posted_ids or [])}
    return prune_inactive(state, NOW)


class PruneStateTests(unittest.TestCase):
    def test_both_windows_are_seven_days(self):
        self.assertEqual(OPEN_POLL_WINDOW_DAYS, 7)
        self.assertEqual(REPLY_EDIT_WINDOW_DAYS, 7)

    def test_open_review_kept_while_recent_dropped_when_old(self):
        # The un-replied window is 7 days: a 10-day-old open review is dropped.
        state = prune(
            {
                "recent": {"posted_at": days_ago(5)},
                "old": {"posted_at": days_ago(10)},
            }
        )
        self.assertIn("recent", state["reviews"])
        self.assertNotIn("old", state["reviews"])
        # ids of pruned reviews are kept for dedup
        self.assertEqual(set(state["posted_ids"]), {"recent", "old"})

    def test_replied_review_kept_inside_seven_day_window_dropped_after(self):
        # Replied reviews now share the 7-day window: a 3-day-old reply is kept,
        # a 10-day-old one is dropped (auto-replies thus stay shown ~7 days).
        state = prune(
            {
                "fresh_reply": {"replied_at": days_ago(3)},
                "stale_reply": {"replied_at": days_ago(10)},
            }
        )
        self.assertIn("fresh_reply", state["reviews"])
        self.assertNotIn("stale_reply", state["reviews"])

    def test_missing_timestamp_is_kept(self):
        state = prune({"no_ts": {}})
        self.assertIn("no_ts", state["reviews"])

    def test_existing_posted_ids_preserved(self):
        state = prune({"r1": {"posted_at": days_ago(1)}}, posted_ids=["old1", "old2"])
        self.assertEqual(set(state["posted_ids"]), {"old1", "old2", "r1"})

    def test_posted_ids_keep_order_newest_first(self):
        # Existing ids keep their exact order (no re-sort); an active review id not
        # yet recorded is recent, so it is prepended (top = newest).
        state = prune(
            {"newish": {"posted_at": days_ago(1)}},
            posted_ids=["newest", "middle", "oldest"],
        )
        self.assertEqual(state["posted_ids"], ["newish", "newest", "middle", "oldest"])

    def test_already_recorded_id_is_not_reordered(self):
        # A review whose id is already in posted_ids must not be moved to the top.
        state = prune(
            {"middle": {"posted_at": days_ago(1)}},
            posted_ids=["newest", "middle", "oldest"],
        )
        self.assertEqual(state["posted_ids"], ["newest", "middle", "oldest"])


if __name__ == "__main__":
    unittest.main()
