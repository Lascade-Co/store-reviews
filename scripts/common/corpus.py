"""Curated corpus of human review→reply pairs — the RAG knowledge base.

Two layers, both on the private R2 bucket:

  * a LanceDB table (vector + text + metadata) — the retrieval corpus;
  * append-only "pending" files, ``{R2_CORPUS_PREFIX}/pending/<key>.json`` — one
    per human reply, dropped by the reply workflow and folded into the table by
    the single consolidation job (``consolidate_corpus.py``).

Concurrency: the table is the only shared mutable object, and ONLY the
consolidation job writes it (matrix sync jobs just read). Each pending file has a
unique name (``{appcode}__{store}__{reviewId}``), so parallel reply runs never
collide. That is the whole write-safety design — see review.md.

LanceDB / pyarrow are imported lazily inside the table helpers so modules that
only touch pending files (post_reply.py) don't need those libraries installed.
"""

import json
import logging
import os

from common import publish
from common.state_manager import now_iso


LOG = logging.getLogger(__name__)

TABLE_NAME = "replies"

# The dashboard "View corpus" page reads ONE public snapshot file (like the app
# index). These are the columns it shows — the embedding ``vector`` is NOT
# included: the viewer doesn't display it and it bloats the file ~10KB/row (the
# vectors live in the LanceDB table, which is what retrieval queries).
SNAPSHOT_FILENAME = "corpus.json"
_SNAPSHOT_COLUMNS = ["key", "app", "type", "store", "rating", "lang", "review", "reply", "created_at"]

# SQL filters for the three rating bands (see rating_band). Kept as rating ranges
# so the table needs no extra band column.
_BAND_FILTERS = {"neg": "rating <= 2", "mid": "rating = 3", "pos": "rating >= 4"}

_db = None
_table = None


# --------------------------------------------------------------------------- #
# Rating bands
# --------------------------------------------------------------------------- #
def rating_band(rating: object) -> str:
    """Map a 1–5 rating to a retrieval band: 1–2 neg, 3 mid, 4–5 pos."""
    try:
        value = int(rating)
    except (TypeError, ValueError):
        value = 0
    if value >= 4:
        return "pos"
    if value == 3:
        return "mid"
    return "neg"


# --------------------------------------------------------------------------- #
# R2 / LanceDB wiring
# --------------------------------------------------------------------------- #
def _corpus_prefix() -> str:
    return os.environ.get("R2_CORPUS_PREFIX", "corpus").strip("/")


def _storage_options() -> dict:
    account_id = publish._require_env("R2_ACCOUNT_ID")
    return {
        "endpoint": f"https://{account_id}.r2.cloudflarestorage.com",
        "aws_access_key_id": publish._require_env("R2_ACCESS_KEY_ID"),
        "aws_secret_access_key": publish._require_env("R2_SECRET_ACCESS_KEY"),
        "region": os.environ.get("R2_REGION", "auto").strip() or "auto",
    }


def _db_uri() -> str:
    return f"s3://{publish._require_env('R2_BUCKET')}/{_corpus_prefix()}/lancedb"


def _connect():
    global _db
    if _db is None:
        import lancedb

        _db = lancedb.connect(_db_uri(), storage_options=_storage_options())
    return _db


def _schema(dim: int):
    import pyarrow as pa

    return pa.schema(
        [
            pa.field("key", pa.string()),
            pa.field("vector", pa.list_(pa.float32(), dim)),
            pa.field("review", pa.string()),
            pa.field("reply", pa.string()),
            pa.field("app", pa.string()),
            pa.field("type", pa.string()),
            pa.field("store", pa.string()),
            pa.field("rating", pa.int32()),
            pa.field("lang", pa.string()),
            pa.field("created_at", pa.string()),
            pa.field("model", pa.string()),
        ]
    )


def _get_table(create_dim: int | None = None):
    """Open the corpus table, creating it (when ``create_dim`` is given) if absent.

    Returns None when the table does not exist yet and no dimension was supplied
    (cold start) so readers degrade gracefully to "no examples".
    """
    global _table
    if _table is not None:
        return _table
    db = _connect()
    if TABLE_NAME in set(db.table_names()):
        _table = db.open_table(TABLE_NAME)
    elif create_dim is not None:
        _table = db.create_table(TABLE_NAME, schema=_schema(create_dim))
    else:
        return None
    return _table


def _escape(value: str) -> str:
    return str(value).replace("'", "''")


# --------------------------------------------------------------------------- #
# Table operations (consolidation reads/writes, retrieval reads)
# --------------------------------------------------------------------------- #
def has_corpus() -> bool:
    """True when the table exists and holds at least one row.

    Lets retrieval short-circuit during the seeding period — no point loading the
    embedding model to query an empty corpus.
    """
    try:
        table = _get_table()
        return table is not None and table.count_rows() > 0
    except Exception:
        LOG.warning("Could not check corpus availability; treating as empty", exc_info=True)
        return False


def search(vector, *, type, rating_band, app=None, lang=None, limit=20) -> list[dict]:
    """Nearest human replies in the same band+type, preferring same lang then app.

    Preference ladder (same-app rows first, then TOPPED UP with any-app rows up to
    ``limit``): when ``lang`` is given it is the TOP filter — same app+lang, then any
    app+lang; with no ``lang`` (the default, and the widen call) it is same app, then
    any app. Topping up — rather than returning the first non-empty tier — means a
    single same-app row never shadows the cross-app examples the gate needs; the
    caller (``rag``) re-ranks the union by similarity. The gate-aware widening from
    same-lang to any-lang lives in ``rag.retrieve_examples``: this returns [] only
    when nothing matches so the caller can widen.

    NOTE: the ``lang`` column is the review's ``territory_or_language`` — a real
    language code for Google Play (``reviewerLanguage``) but a territory for the
    App Store (Apple exposes no review language), so same-lang is a same-territory
    proxy there. Harmless: it only reorders within the gate, never relaxes it.

    Returns rows with an added ``similarity`` (cosine, 1.0 = identical). Empty when
    the corpus does not exist yet.
    """
    table = _get_table()
    if table is None:
        return []
    band_filter = _BAND_FILTERS.get(rating_band, _BAND_FILTERS["neg"])
    type_band = f"type = '{_escape(type)}' AND {band_filter}"
    lang_clause = f" AND lang = '{_escape(lang)}'" if lang else ""

    def _run(where: str) -> list[dict]:
        rows = (
            table.search(vector).metric("cosine").where(where, prefilter=True).limit(limit).to_list()
        )
        for row in rows:
            row["similarity"] = 1.0 - float(row.get("_distance", 1.0))
        return rows

    # Same app first, then any app — each honoring the language filter when set.
    # Top up across tiers (deduped by key) up to `limit` so a single same-app row
    # can't shadow strong cross-app precedent; rag re-ranks the union by similarity.
    tiers = []
    if app:
        tiers.append(f"app = '{_escape(app)}' AND {type_band}{lang_clause}")
    tiers.append(f"{type_band}{lang_clause}")
    results: list[dict] = []
    seen: set = set()
    for where in tiers:
        for row in _run(where):
            key = row.get("key")
            # Dedup only on a real key (every stored row has one — it's the upsert
            # key); never let rows with a missing key collapse into one another.
            if key:
                if key in seen:
                    continue
                seen.add(key)
            results.append(row)
        if len(results) >= limit:
            break
    return results[:limit]


# --------------------------------------------------------------------------- #
# ANN vector index (keeps retrieval fast once the corpus is large)
# --------------------------------------------------------------------------- #
def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


# Below ANN_MIN_ROWS the table uses an exact brute-force (flat) scan: faster and
# 100% accurate at small scale, and IVF cannot train on too few rows. At/above it
# the consolidation job builds an ANN index so retrieval stays sub-linear instead
# of O(rows) per query.
#
# IVF_FLAT on purpose — NOT the library default IVF_PQ. PQ compresses vectors and
# returns APPROXIMATE distances, which would corrupt rag.py's exact cosine >=
# THRESHOLD gate (a true 0.91 could be scored 0.89 and wrongly fail, or vice
# versa). IVF_FLAT stores full vectors, so every probed candidate gets an EXACT
# score; only which partitions are probed is approximate — a recall knob (nprobes),
# never the score. And because IVF clusters by similarity, the near-duplicates the
# gate needs land in the same few partitions, so default probing finds them.
#
# Rows added after a build sit in an unindexed tail — still searched correctly
# (flat scan + merge), just slower — until the tail passes ANN_REINDEX_TAIL, when
# the next consolidation run rebuilds.
ANN_MIN_ROWS = _int_env("RAG_ANN_MIN_ROWS", 1000)
ANN_REINDEX_TAIL = _int_env("RAG_ANN_REINDEX_TAIL", 500)
_VECTOR_COLUMN = "vector"


def _vector_index_state(table) -> tuple[bool, int]:
    """Return ``(has_vector_index, unindexed_row_count)`` for the vector column.

    Defensive: any failure reading index metadata returns ``(False, 0)`` so the
    caller simply (re)builds rather than crashing.
    """
    try:
        for index in table.list_indices() or []:
            columns = getattr(index, "columns", None) or []
            if _VECTOR_COLUMN in columns:
                try:
                    stats = table.index_stats(getattr(index, "name", None))
                    return True, int(getattr(stats, "num_unindexed_rows", 0) or 0)
                except Exception:
                    return True, 0
    except Exception:
        LOG.warning("Could not read corpus index metadata", exc_info=True)
    return False, 0


def ensure_vector_index(table=None) -> None:
    """Build or refresh the ANN vector index once the corpus is large enough.

    CALL ONLY FROM THE SINGLE CORPUS WRITER (the consolidation job): building an
    index is a write, and parallel builders would race on the table manifest. This
    is a pure optimization — EVERY failure is logged and swallowed, so the table
    always keeps working via the exact flat scan. Below ``ANN_MIN_ROWS`` it does
    nothing; above it, it builds the index (or rebuilds when the unindexed tail has
    grown past ``ANN_REINDEX_TAIL``).
    """
    try:
        table = table if table is not None else _get_table()
        if table is None:
            return
        count = table.count_rows()
        if count < ANN_MIN_ROWS:
            LOG.info(
                "Corpus has %d row(s) (< %d) — keeping exact flat search, no ANN index",
                count, ANN_MIN_ROWS,
            )
            return
        has_index, unindexed = _vector_index_state(table)
        if has_index and unindexed < ANN_REINDEX_TAIL:
            LOG.info(
                "ANN index up to date (%d rows, %d unindexed < %d) — no rebuild",
                count, unindexed, ANN_REINDEX_TAIL,
            )
            return
        LOG.info(
            "%s ANN vector index: %d row(s), %d unindexed",
            "Rebuilding" if has_index else "Building", count, unindexed,
        )
        table.create_index(
            metric="cosine",
            vector_column_name=_VECTOR_COLUMN,
            index_type="IVF_FLAT",
            replace=True,
        )
        LOG.info("ANN vector index ready over %d row(s)", count)
    except Exception:
        LOG.warning(
            "ANN index build skipped — retrieval falls back to the exact flat scan",
            exc_info=True,
        )


def upsert(row: dict) -> None:
    """Insert or replace a corpus row by ``key`` (idempotent)."""
    table = _get_table(create_dim=len(row["vector"]))
    (
        table.merge_insert("key")
        .when_matched_update_all()
        .when_not_matched_insert_all()
        .execute([row])
    )


def export_rows() -> list[dict]:
    """Every corpus row (``_SNAPSHOT_COLUMNS``) for the dashboard viewer. Empty
    when the table does not exist yet. The embedding vector is not exported.
    """
    table = _get_table()
    if table is None:
        return []
    # Project the snapshot columns in the scan itself (via the underlying Lance
    # dataset) so the 1024-dim vector is never read off R2 — reading every vector
    # just to drop it is wasteful and scales with the corpus. The vector column is
    # excluded by _SNAPSHOT_COLUMNS, so it is also never exported.
    dataset = table.to_lance()
    columns = [name for name in _SNAPSHOT_COLUMNS if name in dataset.schema.names]
    return dataset.to_table(columns=columns).to_pylist()


def rows_for_reembed() -> list[dict]:
    """Every row with all columns EXCEPT the embedding vector, plus ``model`` —
    enough to rebuild a row and to spot ones embedded under an old model. Empty
    when the table does not exist yet. The vector is reprojected out, so this does
    not read the (large) embeddings off R2."""
    table = _get_table()
    if table is None:
        return []
    dataset = table.to_lance()
    wanted = _SNAPSHOT_COLUMNS + ["model"]
    columns = [name for name in wanted if name in dataset.schema.names]
    return dataset.to_table(columns=columns).to_pylist()


def _snapshot_key() -> str:
    prefix = publish._require_env("R2_DATA_PREFIX").strip("/")
    return f"{prefix}/{SNAPSHOT_FILENAME}"


def publish_snapshot() -> int:
    """Write the public corpus snapshot (``{R2_DATA_PREFIX}/corpus.json``) that the
    dashboard "View corpus" page reads. Returns the row count.

    Reuses ``publish.put_json`` (same content-type + no-cache as the other
    dashboard files). Called after every write to the table — the consolidation
    job (folded human replies) and the feed/clear action — so the viewer stays in
    step with the live corpus without a separate workflow.
    """
    rows = export_rows()
    rows.sort(key=lambda row: row.get("created_at") or "", reverse=True)  # newest first
    payload = {"generated_at": now_iso(), "count": len(rows), "rows": rows}
    publish.put_json(_snapshot_key(), payload)
    LOG.info("Published corpus snapshot with %d row(s)", len(rows))
    return len(rows)


def delete(key: str) -> bool:
    """Remove one corpus row by ``key``. Returns False when the table is absent.

    Used by the dashboard's per-row delete. No-op (returns True) when the key is
    simply not present — ``table.delete`` matches nothing and leaves the table as
    is, which is the desired idempotent outcome.
    """
    table = _get_table()
    if table is None:
        LOG.info("Delete corpus row %s: table does not exist yet — nothing to delete", key)
        return False
    table.delete(f"key = '{_escape(key)}'")
    LOG.info("Deleted corpus row key=%s", key)
    return True


def clear() -> None:
    """Drop the whole corpus table (removes every row).

    Used by the dashboard "clear" action to reset the corpus. The next ``upsert``
    recreates the table from the row's vector dimension, so a cleared corpus
    simply behaves like a cold start ("no examples") until fed again. No-op when
    the table does not exist yet.
    """
    global _table
    db = _connect()
    if TABLE_NAME in set(db.table_names()):
        db.drop_table(TABLE_NAME)
        LOG.info("Cleared corpus: dropped table %s", TABLE_NAME)
    else:
        LOG.info("Clear corpus: table %s does not exist yet — nothing to drop", TABLE_NAME)
    _table = None


# --------------------------------------------------------------------------- #
# Pending files (reply workflow writes, consolidation drains)
# --------------------------------------------------------------------------- #
def _pending_prefix() -> str:
    return f"{_corpus_prefix()}/pending/"


def _pending_key(key: str) -> str:
    return f"{_pending_prefix()}{key}.json"


def write_pending(key: str, obj: dict) -> None:
    """Drop one pending human reply. Unique key => no overwrite race."""
    client = publish._r2_client()
    client.put_object(
        Bucket=publish._require_env("R2_BUCKET"),
        Key=_pending_key(key),
        Body=json.dumps(obj, ensure_ascii=False).encode("utf-8"),
        ContentType="application/json; charset=utf-8",
    )


def list_pending() -> list[tuple[str, dict]]:
    """Return ``(object_key, obj)`` for every pending file (object_key is the R2
    key, passed straight back to ``delete_pending``)."""
    client = publish._r2_client()
    bucket = publish._require_env("R2_BUCKET")
    prefix = _pending_prefix()
    out: list[tuple[str, dict]] = []
    token = None
    while True:
        kwargs = {"Bucket": bucket, "Prefix": prefix}
        if token:
            kwargs["ContinuationToken"] = token
        response = client.list_objects_v2(**kwargs)
        for item in response.get("Contents", []):
            object_key = item.get("Key", "")
            if not object_key.endswith(".json"):
                continue
            try:
                body = client.get_object(Bucket=bucket, Key=object_key)["Body"].read().decode("utf-8")
                obj = json.loads(body)
            except Exception:
                LOG.warning("Pending corpus file %s unreadable; skipping this run", object_key, exc_info=True)
                continue
            if isinstance(obj, dict):
                out.append((object_key, obj))
        if response.get("IsTruncated"):
            token = response.get("NextContinuationToken")
        else:
            break
    return out


def delete_pending(object_key: str) -> None:
    client = publish._r2_client()
    client.delete_object(Bucket=publish._require_env("R2_BUCKET"), Key=object_key)
