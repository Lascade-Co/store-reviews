import os
import unittest
from unittest.mock import Mock, patch

import providers.appstore as appstore
from providers.appstore import _review_id, _suggest_batch, _vet_autosend, fetch_reviews, normalize_entry
from common.review_sync import select_new_reviews


def review(review_id: str) -> dict:
    return {"id": review_id, "attributes": {"createdDate": review_id, "rating": 5}}


def _new_reviews(reviews, state):
    # Apple uses the shared selection with the boundary stop enabled
    # (createdDate order is immutable, so stopping at last_review_id is safe).
    return select_new_reviews(reviews, state, _review_id, stop_at_boundary=True)


class AppStoreSyncTests(unittest.TestCase):
    def test_incremental_sync_stops_at_last_review(self):
        reviews = [review("12"), review("11"), review("10"), review("9"), review("8")]
        state = {"last_review_id": "10", "reviews": {"10": {}, "9": {}, "8": {}}}

        result = _new_reviews(reviews, state)

        self.assertEqual([item["id"] for item in result], ["12", "11"])

    def test_new_reviews_dedup_via_posted_ids(self):
        # "2" was posted earlier and pruned from reviews, but survives in posted_ids,
        # so it must not be re-selected even though it is not in the reviews map.
        reviews = [review("3"), review("2"), review("1")]
        state = {"last_review_id": "1", "reviews": {}, "posted_ids": ["2", "1"]}

        result = _new_reviews(reviews, state)

        self.assertEqual([item["id"] for item in result], ["3"])

    def test_normalize_entry_shapes_dashboard_fields(self):
        entry = normalize_entry(
            {
                "id": "r1",
                "attributes": {
                    "rating": 2,
                    "title": " Bad price ",
                    "body": "Too costly",
                    "reviewerNickname": "Sam",
                    "territory": "IND",
                    "createdDate": "2026-09-01T00:00:00Z",
                },
            },
            "Sorry to hear!",
        )
        self.assertEqual(entry["platform"], "appstore")
        self.assertEqual(entry["review_id"], "r1")
        self.assertEqual(entry["title"], "Bad price")
        self.assertEqual(entry["suggested_reply"], "Sorry to hear!")
        self.assertFalse(entry["replied"])

    @patch.dict(os.environ, {"APPSTORE_APPLE_ID": "123"})
    @patch("providers.appstore.request_with_retries")
    def test_fetch_reviews_follows_pagination(self, request):
        page1 = Mock()
        page1.raise_for_status.return_value = None
        page1.json.return_value = {"data": [review("2"), review("1")], "links": {"next": "https://api/next"}}
        page2 = Mock()
        page2.raise_for_status.return_value = None
        page2.json.return_value = {"data": [review("0")], "links": {}}
        request.side_effect = [page1, page2]

        result = fetch_reviews("token")

        self.assertEqual(request.call_count, 2)
        self.assertEqual({item["id"] for item in result}, {"2", "1", "0"})

    @patch.dict(os.environ, {"APPSTORE_APPLE_ID": "123"})
    @patch("providers.appstore.request_with_retries")
    def test_fetch_reviews_stops_at_boundary(self, request):
        page1 = Mock()
        page1.raise_for_status.return_value = None
        page1.json.return_value = {"data": [review("5"), review("4")], "links": {"next": "https://api/next"}}
        request.side_effect = [page1]

        result = fetch_reviews("token", stop_at_id="4")

        self.assertEqual(request.call_count, 1)  # stopped without fetching page 2
        self.assertEqual({item["id"] for item in result}, {"5", "4"})


class SuggestAndVetGlueTests(unittest.TestCase):
    """The RAG-gate batch and the auto-send vetter that reuses its cached items."""

    def _rev(self, rid, body, rating=5):
        return {"id": rid, "attributes": {"rating": rating, "title": "T", "body": body, "territory": "US"}}

    def test_suggest_batch_gates_caches_items_and_sends_only_gated_to_codex(self):
        reviews = [self._rev("r1", "good"), self._rev("r2", "bad")]

        def fake_retrieve(body, **kw):  # r1 clears the gate, r2 does not
            return [{"review": "x", "reply": "y"}] if body == "good" else []

        with patch("providers.appstore.retrieve_examples", side_effect=fake_retrieve), \
             patch("providers.appstore.generate_suggested_replies", return_value={"r1": "Thanks!"}) as gen, \
             patch.dict(os.environ, {"APP_CODE": "D1AS", "APP_TYPE": "flight"}):
            replies, reasons = _suggest_batch(reviews)

        self.assertEqual(replies, {"r1": "Thanks!"})
        self.assertIn("r2", reasons)  # gate-closed review carries a reason for the dashboard
        self.assertNotIn("r1", reasons)  # the gated-in review got a draft, so no reason
        self.assertEqual([it["id"] for it in gen.call_args.args[0]], ["r1"])  # only gated review
        self.assertIn("r1", appstore._BATCH_ITEMS)  # cached for vetting
        self.assertNotIn("r2", appstore._BATCH_ITEMS)

    def test_vet_autosend_reuses_cache_without_a_second_retrieval(self):
        appstore._BATCH_ITEMS.clear()
        appstore._BATCH_ITEMS["r1"] = {
            "id": "r1", "platform": "Apple App Store", "rating": 5,
            "title": "T", "body": "good", "examples": [{"review": "x", "reply": "y"}],
        }
        captured = {}

        def fake_vet(items):
            captured["items"] = items
            return {"r1": items[0]["reply"]}

        with patch("providers.appstore.vet_for_autosend", side_effect=fake_vet), \
             patch("providers.appstore.retrieve_examples") as retr:
            approved = _vet_autosend({"r1": "Thanks!"})

        self.assertEqual(approved, {"r1": "Thanks!"})
        retr.assert_not_called()  # reused the cache; no embedding/search again
        self.assertEqual(captured["items"][0]["reply"], "Thanks!")  # draft merged in
        self.assertEqual(captured["items"][0]["examples"], [{"review": "x", "reply": "y"}])  # voice kept

    def test_vet_autosend_skips_drafts_not_in_cache(self):
        appstore._BATCH_ITEMS.clear()
        with patch("providers.appstore.vet_for_autosend", side_effect=lambda items: {}) as vet:
            self.assertEqual(_vet_autosend({"ghost": "x"}), {})
        self.assertEqual(vet.call_args.args[0], [])


if __name__ == "__main__":
    unittest.main()
