import io
import json
import os
import unittest
from unittest.mock import Mock, patch

from common import corpus


class RatingBandTests(unittest.TestCase):
    def test_bands(self):
        self.assertEqual(corpus.rating_band(1), "neg")
        self.assertEqual(corpus.rating_band(2), "neg")
        self.assertEqual(corpus.rating_band(3), "mid")
        self.assertEqual(corpus.rating_band(4), "pos")
        self.assertEqual(corpus.rating_band(5), "pos")

    def test_unparseable_rating_falls_back_to_neg(self):
        self.assertEqual(corpus.rating_band(None), "neg")
        self.assertEqual(corpus.rating_band("x"), "neg")


class ClearTests(unittest.TestCase):
    def setUp(self):
        # clear() caches the table at module level; reset it around each test.
        self._saved_table = corpus._table
        corpus._table = Mock()
        self.addCleanup(lambda: setattr(corpus, "_table", self._saved_table))

    def test_drops_table_when_present_and_resets_cache(self):
        db = Mock()
        db.table_names.return_value = [corpus.TABLE_NAME, "other"]
        with patch("common.corpus._connect", return_value=db):
            corpus.clear()
        db.drop_table.assert_called_once_with(corpus.TABLE_NAME)
        self.assertIsNone(corpus._table)  # cache cleared so next op reopens

    def test_no_op_when_table_absent(self):
        db = Mock()
        db.table_names.return_value = ["other"]
        with patch("common.corpus._connect", return_value=db):
            corpus.clear()
        db.drop_table.assert_not_called()
        self.assertIsNone(corpus._table)


class SearchTests(unittest.TestCase):
    def setUp(self):
        self._saved = corpus._table
        self.addCleanup(lambda: setattr(corpus, "_table", self._saved))
        self.captured: list[str] = []

    def _patch_table(self, rows_by_where):
        """Fake the fluent LanceDB chain; record each where-clause, return its rows."""
        def where_side_effect(clause, prefilter=True):
            self.captured.append(clause)
            limited = Mock()
            limited.to_list.return_value = rows_by_where.get(clause, [])
            builder = Mock()
            builder.limit.return_value = limited
            return builder

        metric = Mock()
        metric.where.side_effect = where_side_effect
        search = Mock()
        search.metric.return_value = metric
        table = Mock()
        table.search.return_value = search
        return patch("common.corpus._get_table", return_value=table)

    def test_prefers_same_lang_and_adds_cosine_similarity(self):
        where = "app = 'D1AS' AND type = 'flight' AND rating >= 4 AND lang = 'es'"
        with self._patch_table({where: [{"key": "k1", "_distance": 0.05}]}):
            rows = corpus.search([0.1], type="flight", rating_band="pos", app="D1AS", lang="es")
        self.assertEqual(rows[0]["key"], "k1")
        self.assertAlmostEqual(rows[0]["similarity"], 0.95)  # 1 - distance
        self.assertEqual(self.captured[0], where)  # same-lang app tier tried first

    def test_returns_empty_when_no_same_language_rows_so_caller_can_widen(self):
        with self._patch_table({}):  # every tier empty
            rows = corpus.search([0.1], type="flight", rating_band="pos", app="D1AS", lang="es")
        self.assertEqual(rows, [])
        self.assertEqual(
            self.captured,
            [
                "app = 'D1AS' AND type = 'flight' AND rating >= 4 AND lang = 'es'",
                "type = 'flight' AND rating >= 4 AND lang = 'es'",
            ],
        )

    def test_no_lang_keeps_the_original_two_tier_app_preference(self):
        with self._patch_table({}):
            corpus.search([0.1], type="flight", rating_band="pos", app="D1AS")
        self.assertEqual(
            self.captured,
            [
                "app = 'D1AS' AND type = 'flight' AND rating >= 4",
                "type = 'flight' AND rating >= 4",
            ],
        )


class DeleteRowTests(unittest.TestCase):
    def setUp(self):
        self._saved = corpus._table
        self.addCleanup(lambda: setattr(corpus, "_table", self._saved))

    def test_delete_returns_false_when_table_absent(self):
        with patch("common.corpus._get_table", return_value=None):
            self.assertFalse(corpus.delete("k1"))

    def test_delete_issues_a_single_escaped_keyed_delete(self):
        table = Mock()
        with patch("common.corpus._get_table", return_value=table):
            self.assertTrue(corpus.delete("k'1"))
        table.delete.assert_called_once_with("key = 'k''1'")  # quote escaped


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self._saved = corpus._table
        self.addCleanup(lambda: setattr(corpus, "_table", self._saved))

    def test_export_rows_is_empty_when_table_absent(self):
        with patch("common.corpus._get_table", return_value=None):
            self.assertEqual(corpus.export_rows(), [])

    def test_export_rows_projects_snapshot_columns_without_reading_the_vector(self):
        # export_rows projects columns in the scan (table.to_lance().to_table),
        # so the vector is never read off R2 — assert on what columns it requests.
        captured: dict[str, list[str]] = {}

        class _FakeProjected:
            def to_pylist(self):
                return [{"key": "k1", "review": "r", "reply": "p", "type": "flight"}]

        class _FakeSchema:
            names = ["key", "vector", "review", "reply", "app", "type",
                     "store", "rating", "lang", "created_at", "model", "_distance"]

        class _FakeDataset:
            schema = _FakeSchema()

            def to_table(self, columns):
                captured["columns"] = columns
                return _FakeProjected()

        table = Mock()
        table.to_lance.return_value = _FakeDataset()
        with patch("common.corpus._get_table", return_value=table):
            rows = corpus.export_rows()
        self.assertNotIn("vector", captured["columns"])  # embedding never read from storage
        self.assertIn("type", captured["columns"])  # but type is shown in the viewer
        self.assertNotIn("_distance", captured["columns"])  # non-snapshot columns excluded
        self.assertEqual(rows[0]["key"], "k1")

    def test_publish_snapshot_writes_sorted_payload_to_the_data_prefix(self):
        rows = [
            {"key": "old", "created_at": "2026-01-01T00:00:00+00:00"},
            {"key": "new", "created_at": "2026-09-01T00:00:00+00:00"},
        ]
        with patch("common.corpus.export_rows", return_value=rows), patch(
            "common.publish._require_env", return_value="pfx"
        ), patch("common.publish.put_json") as put_json:
            count = corpus.publish_snapshot()
        self.assertEqual(count, 2)
        key, payload = put_json.call_args.args
        self.assertEqual(key, "pfx/corpus.json")
        self.assertEqual(payload["count"], 2)
        self.assertEqual([r["key"] for r in payload["rows"]], ["new", "old"])  # newest first
        self.assertIn("generated_at", payload)


class PendingFileTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"R2_BUCKET": "b"}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.client = Mock()
        self.client_patch = patch("common.publish._r2_client", return_value=self.client)
        self.client_patch.start()
        self.addCleanup(self.client_patch.stop)

    def test_write_pending_uses_namespaced_key(self):
        corpus.write_pending("D1AS__playstore__r1", {"key": "D1AS__playstore__r1", "review": "hi"})
        self.client.put_object.assert_called_once()
        kwargs = self.client.put_object.call_args.kwargs
        self.assertEqual(kwargs["Bucket"], "b")
        self.assertEqual(kwargs["Key"], "corpus/pending/D1AS__playstore__r1.json")
        self.assertEqual(json.loads(kwargs["Body"].decode("utf-8"))["review"], "hi")

    def test_list_pending_reads_and_parses_each_file(self):
        self.client.list_objects_v2.return_value = {
            "Contents": [
                {"Key": "corpus/pending/k1.json"},
                {"Key": "corpus/pending/"},  # the folder marker, skipped (no .json)
            ],
            "IsTruncated": False,
        }
        body = io.BytesIO(json.dumps({"key": "k1", "review": "r"}).encode("utf-8"))
        self.client.get_object.return_value = {"Body": body}

        result = corpus.list_pending()

        self.assertEqual(result, [("corpus/pending/k1.json", {"key": "k1", "review": "r"})])

    def test_list_pending_skips_unreadable_file(self):
        self.client.list_objects_v2.return_value = {
            "Contents": [{"Key": "corpus/pending/bad.json"}],
            "IsTruncated": False,
        }
        self.client.get_object.return_value = {"Body": io.BytesIO(b"{not json")}

        self.assertEqual(corpus.list_pending(), [])

    def test_delete_pending_targets_the_object_key(self):
        corpus.delete_pending("corpus/pending/k1.json")
        self.client.delete_object.assert_called_once_with(Bucket="b", Key="corpus/pending/k1.json")


def _fake_table(*, rows, indices=None, unindexed=0):
    """A stand-in LanceDB table for ensure_vector_index tests."""
    table = Mock()
    table.count_rows.return_value = rows
    table.list_indices.return_value = indices or []
    table.index_stats.return_value = Mock(num_unindexed_rows=unindexed)
    return table


def _vector_index(name="vector_idx"):
    idx = Mock()
    idx.columns = ["vector"]
    idx.name = name
    return idx


class EnsureVectorIndexTests(unittest.TestCase):
    def test_below_threshold_no_index_built(self):
        table = _fake_table(rows=corpus.ANN_MIN_ROWS - 1)
        corpus.ensure_vector_index(table)
        table.create_index.assert_not_called()

    def test_at_threshold_builds_ivf_flat_index_with_cosine(self):
        table = _fake_table(rows=corpus.ANN_MIN_ROWS, indices=[])
        corpus.ensure_vector_index(table)
        table.create_index.assert_called_once()
        kwargs = table.create_index.call_args.kwargs
        self.assertEqual(kwargs.get("index_type"), "IVF_FLAT")  # exact scores, not PQ
        self.assertEqual(kwargs.get("metric"), "cosine")
        self.assertEqual(kwargs.get("vector_column_name"), "vector")

    def test_existing_index_small_tail_no_rebuild(self):
        table = _fake_table(
            rows=corpus.ANN_MIN_ROWS + 50,
            indices=[_vector_index()],
            unindexed=corpus.ANN_REINDEX_TAIL - 1,
        )
        corpus.ensure_vector_index(table)
        table.create_index.assert_not_called()

    def test_existing_index_large_tail_rebuilds(self):
        table = _fake_table(
            rows=corpus.ANN_MIN_ROWS + 5000,
            indices=[_vector_index()],
            unindexed=corpus.ANN_REINDEX_TAIL + 1,
        )
        corpus.ensure_vector_index(table)
        table.create_index.assert_called_once()

    def test_build_failure_is_swallowed(self):
        table = _fake_table(rows=corpus.ANN_MIN_ROWS, indices=[])
        table.create_index.side_effect = RuntimeError("index boom")
        # Must not raise — a failed index build falls back to the flat scan.
        corpus.ensure_vector_index(table)

    def test_cold_start_no_table_is_a_noop(self):
        # No table yet (cold start): _get_table() returns None → clean no-op.
        with patch("common.corpus._get_table", return_value=None):
            corpus.ensure_vector_index()


if __name__ == "__main__":
    unittest.main()
