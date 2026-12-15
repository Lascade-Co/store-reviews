"""Workflow entry for the dashboard's corpus actions: feed, edit, clear, delete.

Dispatched by reply-review.yml when a dashboard corpus control fires — the
workflow's ``action`` input routes to the matching job, which runs this script
with ``CORPUS_ACTION`` set. Inputs arrive as environment variables:

  CORPUS_ACTION = "feed" | "edit" | "clear" | "delete"
  APP_CODE      = current app's appcode (feed/edit rows are tagged with it)
  APP_TYPE      = app category from apps.json (default type for fed rows; edit
                  carries its own type in the payload, so this may be empty)
  PAYLOAD       = feed/edit: JSON array (or a single object) of
                  {review, reply, rating, [type], [lang], [store], [key],
                  [created_at]}
  KEY           = delete: the key of the single corpus row to remove

``feed`` embeds each review and upserts it into the LanceDB corpus immediately —
the same write the consolidation job does for a captured human reply, so it is
how examples (real seeds or test data) enter the corpus without waiting for the
capture loop. ``edit`` is the same embed+upsert carrying an existing ``key``, so
it replaces that row in place (re-embedding the new text). ``clear`` drops the
whole corpus table; ``delete`` removes one row by ``KEY``. All run in a job that
shares the ``corpus-consolidate`` concurrency group, so they never write the
table while consolidation is writing it.
"""

import hashlib
import json
import logging
import os
from datetime import datetime, timezone

from common import corpus, embeddings
from consolidate_corpus import build_row


LOG = logging.getLogger(__name__)

# feed rows are not tied to a store review; mark them so they are easy to spot.
# ``store`` is metadata only — retrieval filters on type+rating, not store — so
# this value never affects which examples are returned.
_FEED_STORE_DEFAULT = "manual"


def _feed_key(app: str, review: str, type_: str) -> str:
    """Stable key for a fed pair, SCOPED TO THE APP: re-feeding the same review for
    the same app updates (not dupes), but two different apps feeding the same review
    text never collide — the digest folds in the app (important for typeless apps,
    whose key would otherwise be just feed____<digest>)."""
    digest = hashlib.sha1(f"{app}\n{review}".encode("utf-8")).hexdigest()[:12]
    return f"feed__{type_}__{digest}"


def _legacy_feed_key(review: str, type_: str) -> str:
    """The PRE-app-scoped feed key (digest over the review text alone). Retained
    only so a new seed can drop a row left under the old scheme before writing the
    current app-scoped key — otherwise re-feeding that review would leave a
    duplicate corpus row, skewing the >=K gate count. See ``_feed_key``."""
    digest = hashlib.sha1(review.encode("utf-8")).hexdigest()[:12]
    return f"feed__{type_}__{digest}"


def feed_records(
    records, *, embed_fn=embeddings.embed_texts, upsert_fn=corpus.upsert, delete_fn=corpus.delete
) -> int:
    """Embed + upsert each ``{review, reply, app, type, rating, ...}`` record.

    Returns the number upserted. Raises ValueError on a record missing a required
    field so a malformed payload fails loudly rather than writing a useless row.
    """
    records = list(records)
    LOG.info("Feeding %d review->reply pair(s) into the corpus", len(records))
    count = 0
    for index, rec in enumerate(records):
        if not isinstance(rec, dict):
            raise ValueError(f"record {index} is not an object")
        review = (rec.get("review") or "").strip()
        reply = (rec.get("reply") or "").strip()
        app = (rec.get("app") or "").strip()
        # type may be empty: apps are allowed a blank type (free-form), and
        # retrieval filters on whatever is stored — so a typeless app's rows must
        # still be feedable/editable. Only review/reply/app are mandatory.
        type_ = (rec.get("type") or "").strip()
        if not (review and reply and app):
            raise ValueError(f"record {index} needs non-empty review, reply, and app")
        explicit_key = (rec.get("key") or "").strip()  # set only on edit (keyed upsert)
        key = explicit_key or _feed_key(app, review, type_)
        obj = {
            "key": key,
            "review": review,
            "reply": reply,
            "app": app,
            "type": type_,
            "store": (rec.get("store") or "").strip() or _FEED_STORE_DEFAULT,
            "rating": int(rec.get("rating") or 0),
            "lang": (rec.get("lang") or "").strip(),
            "created_at": (rec.get("created_at") or "").strip()
            or datetime.now(timezone.utc).isoformat(),
        }
        vector = embed_fn([review])[0]
        upsert_fn(build_row(obj, vector))
        # New seed (no explicit key): drop any row left under the pre-app-scoped
        # key for this review so re-feeding updates in place instead of dup'ing.
        if not explicit_key:
            legacy = _legacy_feed_key(review, type_)
            if legacy != key:
                delete_fn(legacy)
        LOG.info("Fed %s (app=%s type=%s rating=%s store=%s)", obj["key"], app, type_, obj["rating"], obj["store"])
        count += 1
    LOG.info("Feed complete: %d pair(s) upserted into the corpus", count)
    return count


def parse_payload(raw: str) -> list[dict]:
    """Parse the feed PAYLOAD env into a list of record dicts.

    Tolerates a single object as well as an array. Raises on anything else.
    """
    data = json.loads(raw)
    if isinstance(data, dict):
        data = [data]  # a single pair is allowed
    if not isinstance(data, list):
        raise ValueError("feed PAYLOAD must be a JSON array (or a single object)")
    return data


def run_feed(app: str, app_type: str, raw_payload: str) -> int:
    """Stamp the current app/type onto each record and feed them. Returns rc."""
    if not app:
        LOG.error("APP_CODE is required for feed")
        return 1
    if not (raw_payload or "").strip():
        LOG.error("PAYLOAD is required for feed")
        return 1
    try:
        records = parse_payload(raw_payload)
    except (ValueError, json.JSONDecodeError) as exc:
        LOG.error("feed PAYLOAD is not valid JSON: %s", exc)
        return 1
    # The dashboard is scoped to one app, so stamp its app/type onto each record
    # (a record may still carry its own type for cross-category seeding).
    for rec in records:
        if isinstance(rec, dict):
            rec.setdefault("app", app)
            if not (rec.get("type") or "").strip():
                rec["type"] = app_type
    LOG.info("Feed request: app=%s type=%s, %d record(s)", app, app_type, len(records))
    try:
        feed_records(records)
    except ValueError as exc:
        LOG.error("feed rejected: %s", exc)
        return 1
    return 0


def _refresh_snapshot() -> None:
    """Re-publish the dashboard viewer snapshot after a table write. Best-effort:
    the primary action already succeeded, so a snapshot failure only logs."""
    try:
        corpus.publish_snapshot()
    except Exception:
        LOG.warning("Could not publish corpus snapshot; the viewer may be stale", exc_info=True)


def run_delete(key: str) -> int:
    """Remove one corpus row by key (dashboard per-row delete). Returns rc."""
    if not key:
        LOG.error("KEY is required for delete")
        return 1
    corpus.delete(key)
    return 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    action = os.environ.get("CORPUS_ACTION", "").strip().lower()
    LOG.info("Corpus action: %s", action or "(none)")
    if action == "clear":
        corpus.clear()
        _refresh_snapshot()  # reflect the now-empty corpus in the viewer
        return 0
    if action == "delete":
        rc = run_delete(os.environ.get("KEY", "").strip())
        if rc == 0:
            _refresh_snapshot()  # the removed row is gone from the viewer now
        return rc
    # feed (new seed) and edit (upsert carrying an existing key) are the SAME
    # embed+upsert; edit just replaces the keyed row in place. run_feed handles
    # both — a record with a key updates it, one without gets a content-hash key.
    if action in ("feed", "edit"):
        rc = run_feed(
            os.environ.get("APP_CODE", "").strip(),
            os.environ.get("APP_TYPE", "").strip(),
            os.environ.get("PAYLOAD", ""),
        )
        if rc == 0:
            _refresh_snapshot()  # upserted rows are live immediately — show them now
        return rc
    LOG.error("CORPUS_ACTION must be one of feed/edit/clear/delete, got %r", action)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
