"""Provider-neutral review selection and collection for the web dashboard."""

import hashlib
import logging

from common.state_manager import mark_posted, now_iso, save_state, upsert_review


LOG = logging.getLogger(__name__)


def reply_hash(text: str) -> str:
    """Return a stable hash for the normalized response text."""
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def select_new_reviews(
    reviews: list[dict],
    state: dict,
    review_id_getter,
    stop_at_boundary: bool = True,
) -> list[dict]:
    """Select untracked reviews from a newest-first provider response.

    Only used on incremental (post-baseline) runs — the first run establishes a
    baseline and posts nothing (see ``collect_new_reviews``).

    ``stop_at_boundary`` must only be True when the provider sorts by an
    immutable key (Apple's createdDate). Google sorts by lastModified, which
    edits can bump above a genuinely-new review — breaking at the boundary
    there would shadow (and permanently drop) that review, so Google scans the
    whole fetched window and relies on posted_ids for dedup instead.
    """
    # posted_ids is the permanent dedup source (survives pruning); union it with
    # the active reviews map so nothing already posted is ever re-posted.
    known_ids = set(state.get("posted_ids", [])) | set(state.get("reviews", {}))
    last_review_id = state.get("last_review_id")
    if not last_review_id:
        # No boundary recorded (the app was baselined while it had zero reviews);
        # posted_ids is the only dedup source, so collect everything not seen.
        return [review for review in reviews if review_id_getter(review) not in known_ids]

    new_reviews = []
    boundary_found = False
    for review in reviews:
        review_id = review_id_getter(review)
        if review_id == last_review_id:
            boundary_found = True
            if stop_at_boundary:
                break
            continue
        if review_id not in known_ids:
            new_reviews.append(review)
    if stop_at_boundary and not boundary_found:
        LOG.warning("last_review_id %s was not present in the fetched review set", last_review_id)
    return new_reviews


def collect_new_reviews(
    provider: str,
    reviews: list[dict],
    state: dict,
    initial_sync: bool,
    review_id_getter,
    normalizer,
    reply_sent_key: str,
    reply_sent_getter=None,
    stop_at_boundary: bool = True,
    suggestion_generator=None,
    reply_sender=None,
    auto_reply_enabled: bool = False,
    autosend_vetter=None,
) -> list[dict]:
    """Select new reviews, record them in state, return dashboard entries.

    On the FIRST run for an app (``initial_sync``) nothing is posted: every
    review that exists at connection time is recorded as already-seen and the app
    is marked baselined, so only reviews that arrive AFTER connection are ever
    shown.

    On later runs, new reviews are recorded (posted_at + the reply flag +
    posted_ids), last_review_id advances, and ``normalizer(review,
    suggested_reply)`` dicts are returned for the app's pending-list data file.
    ``suggestion_generator`` is called ONCE with the list of new reviews and
    returns ``{review_id: reply_text}`` (only reviews that cleared the RAG gate
    carry a reply); it must never raise (AI is optional).

    Auto-reply: when ``auto_reply_enabled`` (the app opted in via apps.json
    ``autoreply``) and a ``reply_sender(review_id, text)`` callable is supplied,
    the ``autosend_vetter(drafts)`` callable is run — the judge-backed vetting loop
    (see ai_reply.vet_for_autosend). It returns a per-id OUTCOME map
    ``{id: {"approved": bool, "reply": str|None, "attempts": int, "reason": str}}``;
    only outcomes with ``approved`` (``reply`` is the final, possibly revised text)
    are sent, and the outcome is surfaced on the dashboard entry (``vet_outcome`` /
    ``vet_attempts`` / ``vet_reason``). Without a vetter nothing auto-sends. The
    sent reply is recorded like a manual one (``last_sent_reply_hash`` +
    ``replied_at`` + the reply flag) plus ``auto_replied=True``. A send failure is
    logged and the review stays pending for a manual reply; a held review keeps its
    dashboard draft.
    """
    if initial_sync:
        # Baseline only: mark every existing review as seen (posted_ids), record
        # the boundary, and flag the app baselined — but post nothing this run.
        # Walk oldest-first so that, with mark_posted prepending, the newest
        # review ends up at the top of posted_ids (newest-first ordering).
        for review in reversed(reviews):
            mark_posted(state, review_id_getter(review))
        if reviews:
            state["last_review_id"] = review_id_getter(reviews[0])
        state["baselined"] = True
        save_state(provider, state)
        LOG.info(
            "Baseline for %s: recorded %d existing review(s) as seen; posting none this run",
            provider,
            len(reviews),
        )
        return []

    new_reviews = select_new_reviews(reviews, state, review_id_getter, stop_at_boundary)
    gen_result = suggestion_generator(new_reviews) if (new_reviews and suggestion_generator) else {}
    # Providers return (replies, reasons); older/test generators may return just
    # the replies dict. `suggest_reasons` carries, verbatim, why a review got no
    # draft (gate closed, or the raw Codex error) — surfaced on the dashboard.
    if isinstance(gen_result, tuple):
        suggestions, suggest_reasons = gen_result
    else:
        suggestions, suggest_reasons = gen_result, {}
    # Auto-send gate: only the vetter-approved (judge-passed, possibly revised)
    # replies may be sent unattended. No vetter, auto-reply off, or no drafts =>
    # nothing auto-sends and every review keeps its dashboard draft.
    vet_results = (
        autosend_vetter(suggestions)
        if (auto_reply_enabled and autosend_vetter and reply_sender is not None and suggestions)
        else {}
    )
    entries: list[dict] = []
    if new_reviews:
        LOG.info("Collected %d new %s review(s) for the dashboard", len(new_reviews), provider)
        for review in reversed(new_reviews):
            review_id = review_id_getter(review)
            suggested_reply = suggestions.get(review_id)
            entry = normalizer(review, suggested_reply)
            # No draft? Carry the raw cause (gate closed / Codex error) to the
            # dashboard so a human sees why, instead of a silently empty box.
            if not suggested_reply:
                reason = suggest_reasons.get(review_id)
                if reason:
                    entry["suggest_reason"] = reason

            # Auto-send only the vetter-approved (and possibly revised) reply.
            # The RAG gate selects candidates; the vetting loop confirms each is
            # safe to send unedited and reports how it decided. A send failure
            # leaves the review pending.
            vet = vet_results.get(review_id)
            auto_sent = False
            sent_text = vet["reply"] if (vet and vet.get("approved")) else None
            if sent_text and reply_sender is not None:
                try:
                    reply_sender(review_id, sent_text)
                    auto_sent = True
                    LOG.info(
                        "Auto-replied to %s review %s (approved on vetting attempt %d)",
                        provider, review_id, vet.get("attempts", 1),
                    )
                except Exception:
                    LOG.warning(
                        "Auto-reply failed for %s review %s; leaving it pending for manual reply",
                        provider,
                        review_id,
                        exc_info=True,
                    )

            values = {
                "posted_at": now_iso(),
                reply_sent_key: bool(reply_sent_getter(review)) if reply_sent_getter else False,
            }
            if auto_sent:
                values[reply_sent_key] = True
                values["auto_replied"] = True
                values["replied_at"] = now_iso()
                values["last_sent_reply_hash"] = reply_hash(sent_text)
            upsert_review(state, review_id, **values)
            mark_posted(state, review_id)
            if auto_sent:
                entry["auto_replied"] = True
                entry["replied"] = True
                entry["reply_text"] = sent_text
                # Checkpoint to R2 now, mid-loop: an auto-reply was actually SENT, so
                # a crash before the end-of-loop save must not let the next run
                # re-collect and re-send it (a duplicate PUBLIC reply). When no reply
                # was sent, the single end-of-loop save (below) is enough — a
                # re-collected un-replied review next run is harmless and idempotent —
                # so we avoid a network state PUT on every review.
                save_state(provider, state)
            # Surface the auto-send vetting outcome on the dashboard entry so a
            # human can see WHY a review was auto-replied or held (attempt count +
            # a reason). Absent when no vetting ran (draft-only app or gate closed).
            if vet is not None:
                entry["vet_attempts"] = vet.get("attempts", 0)
                if auto_sent:
                    entry["vet_outcome"] = "auto_sent"
                elif vet.get("approved"):
                    # The approved (judge-passed, possibly REVISED) reply is the
                    # vetted-safe text. Surface it for manual send instead of the
                    # original first draft the entry was built with at line ~135
                    # (which the judge may have FAILED on attempt 1) — otherwise the
                    # human manually sends the wrong, un-vetted text.
                    entry["reply_text"] = sent_text
                    entry["vet_outcome"] = "send_failed"
                    entry["vet_reason"] = (
                        "the reply was approved but could not be sent to the store — please send it manually"
                    )
                else:
                    entry["vet_outcome"] = "held"
                    entry["vet_reason"] = vet.get("reason") or "the automated reviewer did not approve the reply"
                    # Offer the closest-to-passing revision (the last draft the
                    # vetting loop produced) as the human's starting point, rather
                    # than the original first draft the judge may have rejected. The
                    # vet_reason still explains why it was held, so the human edits
                    # from the improved text knowing what to fix. A safety-backstop
                    # hold (money/promise/date) deliberately passes NO draft — blank
                    # the box so the human writes fresh, rather than leaving the
                    # stale first draft that vet_reason no longer describes.
                    entry["reply_text"] = vet.get("draft") or ""
            entries.append(entry)
        state["last_review_id"] = review_id_getter(reviews[0])
        save_state(provider, state)
    else:
        LOG.info("No new %s reviews to collect", provider)
    return entries
