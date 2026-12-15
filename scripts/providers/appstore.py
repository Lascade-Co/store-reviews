"""Apple App Store review provider (web-dashboard mode).

Fetches customer reviews, records new ones in state, and returns normalized
entries for the app's pending-list data file. Replies are sent by the reply
workflow via reply_to_review().
"""

import logging
import os

from common.ai_reply import (
    NO_CORPUS_REASON,
    failure_reasons,
    generate_suggested_replies,
    vet_for_autosend,
)
from common.jwt_generator import generate_token
from common.rag import retrieve_examples
from common.review_sync import collect_new_reviews
from common.state_manager import load_state, now_iso, save_state
from common.utils import env_flag, request_with_retries


LOG = logging.getLogger(__name__)
APPLE_API = "https://api.appstoreconnect.apple.com/v1"
PAGE_CAP = 25


def _apple_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def _validate_review(review: object) -> None:
    if not isinstance(review, dict) or not isinstance(review.get("id"), str):
        raise RuntimeError("Apple review has an invalid resource shape")
    attributes = review.get("attributes")
    if not isinstance(attributes, dict) or not isinstance(attributes.get("createdDate"), str):
        raise RuntimeError(f"Apple review {review['id']} has invalid attributes")
    rating = attributes.get("rating", 0)
    if not isinstance(rating, int) or not 0 <= rating <= 5:
        raise RuntimeError(f"Apple review {review['id']} has an invalid rating")


def _has_developer_reply(review: dict) -> bool:
    """True when the review already carries a developer response.

    Requires the list call to include ``?include=response`` (see fetch_reviews):
    an answered review then has ``relationships.response.data`` set.
    """
    if not isinstance(review, dict):
        return False
    response = (review.get("relationships") or {}).get("response") or {}
    return bool(response.get("data"))


def fetch_reviews(token: str, stop_at_id: str | None = None, max_pages: int = PAGE_CAP) -> list[dict]:
    """Fetch Apple reviews, following pagination until the boundary or the cap.

    Apple sorts by createdDate (immutable), so once ``stop_at_id`` appears in a
    page everything older is already known and paging can stop. ``include=response``
    asks for each review's developer response relationship so already-answered
    reviews (e.g. replied in App Store Connect) can be dropped from the dashboard,
    mirroring the Google Play behaviour.
    """
    url = f"{APPLE_API}/apps/{os.environ['APPSTORE_APPLE_ID']}/customerReviews"
    params = {"limit": 200, "sort": "-createdDate", "include": "response"}
    reviews: list[dict] = []
    pages = 0
    stopped_early = False

    while url and pages < max_pages:
        response = request_with_retries(
            "GET",
            url,
            headers=_apple_headers(token),
            params=params,
            timeout=30,
            operation="Apple list customer reviews",
        )
        response.raise_for_status()
        try:
            data = response.json()
        except ValueError as exc:
            raise RuntimeError("Apple customer reviews response was not valid JSON") from exc
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            raise RuntimeError("Apple customer reviews response has no data list")

        page = data["data"]
        for review in page:
            _validate_review(review)
        reviews.extend(page)
        pages += 1

        if stop_at_id is not None and any(review["id"] == stop_at_id for review in page):
            stopped_early = True
            break

        # Apple's next link already carries the cursor + query; drop params.
        url = (data.get("links") or {}).get("next")
        params = None

    if url and not stopped_early:
        LOG.warning(
            "Apple review pagination stopped at page cap %d; older reviews were not fetched this run",
            max_pages,
        )
    LOG.info("Fetched %d Apple review(s) across %d page(s)", len(reviews), pages)
    reviews.sort(key=lambda review: review["attributes"]["createdDate"], reverse=True)
    return reviews


def reply_to_review(token: str, review_id: str, text: str) -> None:
    """Create or replace Apple's single response for a customer review."""
    text = text.strip()
    if not text:
        raise ValueError("Cannot send an empty Apple review response")

    payload = {
        "data": {
            "type": "customerReviewResponses",
            "attributes": {"responseBody": text},
            "relationships": {
                "review": {"data": {"type": "customerReviews", "id": review_id}}
            },
        }
    }
    response = request_with_retries(
        "POST",
        f"{APPLE_API}/customerReviewResponses",
        headers=_apple_headers(token),
        json=payload,
        timeout=30,
        retry_network_errors=False,
        retry_server_errors=False,
        operation=f"Apple reply to review {review_id}",
    )
    response.raise_for_status()
    try:
        data = response.json()
    except ValueError as exc:
        raise RuntimeError(f"Apple reply response for {review_id} was not valid JSON") from exc
    resource = data.get("data") if isinstance(data, dict) else None
    if not isinstance(resource, dict) or resource.get("type") != "customerReviewResponses":
        raise RuntimeError(f"Apple reply response for {review_id} was invalid")


def _review_id(review: dict) -> str:
    return review["id"]


# Per-run cache of the rich generation items (review context + RAG examples)
# built in _suggest_batch, keyed by review id, so _vet_autosend can judge and
# regenerate WITHOUT a second RAG retrieval. Populated then read within one
# collect_new_reviews pass (same process); harmlessly overwritten each run.
_BATCH_ITEMS: dict[str, dict] = {}


def _suggest_batch(new_reviews: list[dict]) -> tuple[dict[str, str], dict[str, str]]:
    """RAG-gate each new review, then one Codex call.

    Returns ``(replies, reasons)``: ``{review_id: reply_text}`` for the reviews
    that got a draft, and ``{review_id: raw_cause}`` for those that did not — a
    gate-closed note, or the raw Codex error — so the dashboard can show WHY no
    reply was drafted. Only reviews that clear the gate (>= K similar human
    replies) are sent to Codex with those examples attached.
    """
    app = os.environ.get("APP_CODE", "").strip()
    app_type = os.environ.get("APP_TYPE", "").strip()
    items = []
    reasons: dict[str, str] = {}
    for review in new_reviews:
        attr = review.get("attributes", {})
        rating = attr.get("rating", 0)
        body = str(attr.get("body") or "").strip() or "No review text provided."
        lang = str(attr.get("territory") or "").strip()  # Apple exposes territory, not language
        examples = retrieve_examples(body, app=app, type=app_type, rating=rating, lang=lang)
        if not examples:
            reasons[review["id"]] = NO_CORPUS_REASON  # gate closed → manual (seeds corpus)
            continue
        items.append(
            {
                "id": review["id"],
                "platform": "Apple App Store",
                "rating": rating,
                "title": str(attr.get("title") or "").strip() or "No Title",
                "body": body,
                "examples": examples,
            }
        )
    LOG.info(
        "App Store RAG gate: %d of %d new review(s) cleared the gate and will be sent to Codex",
        len(items),
        len(new_reviews),
    )
    _BATCH_ITEMS.clear()
    _BATCH_ITEMS.update({item["id"]: item for item in items})
    if not items:
        return {}, reasons
    replies = generate_suggested_replies(items)
    # Any gated-in review Codex still produced nothing for gets the raw failure cause.
    reasons.update(failure_reasons([item["id"] for item in items], replies))
    return replies, reasons


def _vet_autosend(drafts: dict[str, str]) -> dict[str, dict]:
    """Vet drafts for auto-send (judge + regenerate loop). Returns the per-id
    OUTCOME map ``{id: {approved, reply, attempts, reason}}`` from
    ``vet_for_autosend`` — not a flat ``{id: text}``. Reuses the cached generation
    items so the judge/regeneration needs no second retrieval."""
    items = [dict(_BATCH_ITEMS[rid], reply=text) for rid, text in drafts.items() if rid in _BATCH_ITEMS]
    return vet_for_autosend(items)


def normalize_entry(review: dict, suggested_reply: str | None) -> dict:
    """Convert an Apple review into the dashboard data-file entry."""
    attr = review.get("attributes", {})
    return {
        "platform": "appstore",
        "review_id": review["id"],
        "rating": attr.get("rating", 0),
        "title": str(attr.get("title") or "").strip() or None,
        "body": str(attr.get("body") or "").strip() or "No review text provided.",
        "reviewer": str(attr.get("reviewerNickname") or "Anonymous"),
        "territory_or_language": str(attr.get("territory") or "Unknown"),
        "reviewed_at": attr.get("createdDate"),
        "detected_at": now_iso(),
        "suggested_reply": suggested_reply,
        "replied": False,
        "reply_text": None,
        "auto_replied": False,
    }


REQUIRED_APPSTORE_ENV = (
    "APPSTORE_API_KEY_ID",
    "APPSTORE_ISSUER_ID",
    "APPSTORE_API_PRIVATE_KEY",
    "APPSTORE_APPLE_ID",
)


def run_appstore_collect() -> tuple[list[dict], dict]:
    """Fetch + record new reviews in state, return (entries, state)."""
    if not all(os.environ.get(name) for name in REQUIRED_APPSTORE_ENV):
        LOG.info("App Store not configured for this app; skipping")
        return [], load_state("appstore")

    LOG.info("Generating App Store Connect JWT")
    token = generate_token()
    state = load_state("appstore")
    # First run for this app = never baselined. On that run we record a baseline
    # and post nothing, so only reviews that arrive after connection are shown.
    initial_sync = not (state.get("baselined") or state.get("last_review_id"))

    LOG.info("Fetching App Store reviews%s", " (baseline run)" if initial_sync else "")
    if initial_sync:
        # Only the newest page is needed to establish the baseline boundary.
        reviews = fetch_reviews(token, max_pages=1)
    else:
        reviews = fetch_reviews(token, stop_at_id=state.get("last_review_id"))
    LOG.info("Fetched %d review(s)", len(reviews))

    # Reviews already answered at the store (e.g. via App Store Connect) carry a
    # developer response relationship; flag them so they never appear as pending.
    flags_changed = False
    for review in reviews:
        review_id = _review_id(review)
        entry = state.get("reviews", {}).get(review_id)
        if entry is not None and _has_developer_reply(review) and not entry.get("apple_reply_sent"):
            entry["apple_reply_sent"] = True
            flags_changed = True
    if flags_changed:
        save_state("appstore", state)

    entries = collect_new_reviews(
        "appstore",
        reviews,
        state,
        initial_sync,
        _review_id,
        normalize_entry,
        "apple_reply_sent",
        reply_sent_getter=_has_developer_reply,
        # createdDate order is immutable, so stopping the scan at the
        # last_review_id boundary is safe for Apple (unlike Google).
        stop_at_boundary=True,
        suggestion_generator=_suggest_batch,
        reply_sender=lambda review_id, text: reply_to_review(token, review_id, text),
        auto_reply_enabled=env_flag("APP_AUTO_REPLY"),
        autosend_vetter=_vet_autosend,
    )
    return entries, state
