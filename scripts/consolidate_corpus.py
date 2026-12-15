"""Fold pending human replies into the corpus — the ONLY LanceDB writer.

Runs once per sync as a single post-matrix job (see review-sync.yml). For each
pending file on R2 it embeds the review text, upserts the row into the LanceDB
table by key, and deletes the pending file ONLY after a successful upsert — so a
transient failure simply leaves the file for the next run (self-healing). One
bad file never aborts the rest.
"""

import logging

from common import corpus, embeddings


LOG = logging.getLogger(__name__)


def build_row(obj: dict, vector: list[float]) -> dict:
    """Build a corpus table row from a pending/feed dict and its embedding.

    Shared by consolidation (pending files) and corpus_action.feed (dashboard
    seeds) so both produce exactly the same schema, including the ``model`` tag.
    """
    return {
        "key": obj["key"],
        "vector": vector,
        "review": (obj.get("review") or "").strip(),
        "reply": (obj.get("reply") or "").strip(),
        "app": obj.get("app") or "",
        "type": obj.get("type") or "",
        "store": obj.get("store") or "",
        "rating": int(obj.get("rating") or 0),
        "lang": obj.get("lang") or "",
        "created_at": obj.get("created_at") or "",
        "model": embeddings.MODEL_NAME,
    }


def consolidate(pending, *, embed_fn, upsert_fn, delete_pending_fn) -> tuple[int, int]:
    """Embed → upsert → delete each pending entry. Returns (upserted, left)."""
    upserted = 0
    left = 0
    for object_key, obj in pending:
        try:
            review = (obj.get("review") or "").strip()
            key = obj.get("key")
            if not review or not key:
                # Unusable (no text or no primary key) — never embeddable; drop it
                # so it doesn't block the queue forever.
                LOG.warning("Pending file %s has no review/key; discarding as unusable", object_key)
                delete_pending_fn(object_key)
                continue
            vector = embed_fn([review])[0]
            upsert_fn(build_row(obj, vector))
            delete_pending_fn(object_key)
            upserted += 1
        except Exception:
            LOG.warning("Could not consolidate %s; leaving it for the next run", object_key, exc_info=True)
            left += 1
    LOG.info("Corpus consolidation complete: %d upserted, %d left for retry", upserted, left)
    return upserted, left


def reembed_stale(
    *, rows_fn=corpus.rows_for_reembed, embed_fn=embeddings.embed_texts, upsert_fn=corpus.upsert
) -> int:
    """Re-embed any corpus row whose stored ``model`` differs from the current
    embedding model (e.g. after an EMBED_MODEL change), so old rows share the new
    query vector space — otherwise their cosine scores against new queries are
    meaningless and the RAG gate misfires. Best-effort, single-writer
    (consolidation); a no-op when every row is already on the current model.
    """
    rows = rows_fn()
    stale = [
        r for r in rows
        if (r.get("model") or "") != embeddings.MODEL_NAME and (r.get("review") or "").strip()
    ]
    if not stale:
        return 0
    try:
        vectors = embed_fn([r["review"] for r in stale])
        for row, vector in zip(stale, vectors):
            upsert_fn(build_row(row, vector))  # build_row re-stamps model = current MODEL_NAME
    except Exception:
        LOG.warning("Could not re-embed stale-model corpus rows; leaving them for the next run", exc_info=True)
        return 0
    LOG.info("Re-embedded %d corpus row(s) onto the current model %s", len(stale), embeddings.MODEL_NAME)
    return len(stale)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    pending = corpus.list_pending()
    if pending:
        LOG.info("Consolidating %d pending corpus file(s)", len(pending))
        consolidate(
            pending,
            embed_fn=embeddings.embed_texts,
            upsert_fn=corpus.upsert,
            delete_pending_fn=corpus.delete_pending,
        )
    else:
        LOG.info("No pending corpus files; nothing to consolidate")
    # Bring any rows embedded under an old model onto the current one BEFORE
    # (re)building the index, so the index covers consistent vectors. Best-effort
    # and a no-op once every row is current.
    reembed_stale()
    # Maintain the ANN vector index from this single-writer job (no-op until the
    # corpus crosses RAG_ANN_MIN_ROWS; below that, retrieval uses an exact flat
    # scan). Best-effort: ensure_vector_index swallows its own failures.
    corpus.ensure_vector_index()
    # Refresh the dashboard "View corpus" snapshot whether or not anything was
    # folded in — keeps corpus.json fresh and creates it on first run. Best-effort:
    # a snapshot failure must not fail the sync.
    try:
        corpus.publish_snapshot()
    except Exception:
        LOG.warning("Could not publish corpus snapshot; the viewer may be stale", exc_info=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
