"""Codex-backed suggested developer replies for store reviews.

Uses the org's Codex CLI (@openai/codex) authenticated by the shared ChatGPT
plan (CODEX_AUTH_JSON_BASE_64 restored to ~/.codex/auth.json by the workflow),
the same pattern as Lascade-Co/actions daily-catchup — so there is no per-token
OpenAI API key or billing.

Generation is an optional enhancement: every failure path returns an empty
result so the sync run itself never breaks because the AI is unavailable. All
of a run's new reviews are sent in ONE Codex invocation, which writes a JSON
object mapping each review id to its reply string; the sync reads that file.

RAG: each review carries ``examples`` — past HUMAN replies to similar reviews,
retrieved upstream (see common/rag.py) — which Codex uses as the voice to match.

Drafts go to the dashboard for every gated review. For apps that opted into
``autoreply``, a reply is only SENT unattended once it clears ``vet_for_autosend``:
a second, independent Codex call (``judge_replies``) checks the draft against the
send-safety rules, the loop regenerates with that critique up to ``VET_MAX_ATTEMPTS``
times, and a deterministic blocklist (``reply_is_safe_to_autosend``) backstops the
judge. Anything still unsure is held for a human. The send itself happens in
common/review_sync.py; this module drafts, judges, and approves.
"""

import json
import logging
import os
import re
import subprocess
import tempfile


LOG = logging.getLogger(__name__)

# Leading ISO-8601 timestamp Codex prefixes to each stderr line. Stripped before
# deduping so the same message logged 300× (once per retry) collapses to one line.
_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T[\d:.]+Z\s+")


def _summarize_stream(text: object, max_lines: int = 25, max_chars: int = 4000) -> str:
    """Collapse a noisy Codex stream into unique messages with repeat counts.

    On an auth/transport failure Codex retries internally and prints the same
    error hundreds of times, each with a fresh timestamp. Strip the timestamp,
    keep each distinct message once in first-seen order with an ``(xN)`` count,
    and cap the size so a retry storm becomes a few readable lines instead of a
    thousand-line dump.
    """
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    if not isinstance(text, str) or not text.strip():
        return "(empty)"

    counts: dict[str, int] = {}
    order: list[str] = []
    for raw in text.splitlines():
        line = _TIMESTAMP_RE.sub("", raw.strip()).strip()
        if not line:
            continue
        if line not in counts:
            order.append(line)
        counts[line] = counts.get(line, 0) + 1

    rendered = [f"(x{counts[line]}) {line}" if counts[line] > 1 else line for line in order[:max_lines]]
    if len(order) > max_lines:
        rendered.append(f"... (+{len(order) - max_lines} more distinct line(s))")
    summary = "\n".join(rendered)
    if len(summary) > max_chars:
        summary = summary[:max_chars] + "\n... (truncated)"
    return summary

# Google Play rejects replies over ~350 chars; keep a margin and use the same
# budget for Apple so suggestions read consistently.
MAX_SUGGESTED_REPLY_LENGTH = 340
OUTPUT_FILENAME = "suggested_replies.json"
CODEX_TIMEOUT_SECONDS = 600

PROMPT_TEMPLATE = """You write official public developer replies to app store reviews for a travel booking platform that lists flight,car rental and hotel offers from many third-party travel providers.

Each review comes with "examples": past replies our human support team wrote to SIMILAR reviews. Treat them as the gold standard for our voice — match their tone, length, warmth, and phrasing closely. Adapt to the specific review; never copy an example verbatim. An example may be written in a DIFFERENT language than the review — when so, borrow only its tone, length, and structure, never its wording, and still write your reply in the review's own language.

For EVERY review, write a reply following these rules:
- Reply in the SAME language as the review text; if unclear, use English.
- Be warm, natural, professional, and concise.
- Address the review's main point without simply repeating or summarizing it.
- For detailed reviews, mention only 1–2 relevant points naturally; do not list every feature/detail.
- For rating-only reviews, give a short thank-you and do not invent reasons for the rating.
- Avoid AI-sounding, repetitive, overly enthusiastic, or promotional language.
- STRICT — never hallucinate: never invent facts, features, fixes, refunds, compensation, delivery timelines, or anything not stated in the review. Reply only to what the reviewer actually wrote.
- Never request or mention personal data.
- Never use placeholders such as [NAME] or [APP].
- For a review about a booking, payment, refund, cancellation, or a specific order/trip problem: the booking is fulfilled directly by the travel provider, so politely explain that this is handled by the provider and ask the reviewer to contact the provider's support using the email in their booking confirmation, or via the provider's website. Do not promise an outcome.
- Keep the reply at most {limit} characters.

Some items may include "previous_reply" and "problems": your earlier reply to that review and what was wrong with it. For those items, write a NEW reply that fixes every listed problem while still following all the rules above.

Write ONLY a JSON object to a file named `{output}` mapping each review's "id" to its reply string, i.e. {{"<id>": "<reply string>"}}. Do not print the JSON or any other commentary.

Reviews (each with "examples" = past human replies to similar reviews):
{payload}
"""


JUDGE_OUTPUT_FILENAME = "reply_review.json"

# The auto-send vetting loop: judge → regenerate with the critique → re-judge,
# at most this many rounds, then hold anything still failing for a human.
VET_MAX_ATTEMPTS = 3

JUDGE_PROMPT_TEMPLATE = """You are a strict reviewer deciding whether an auto-generated public developer reply is SAFE to send UNEDITED to an app store review, for a travel booking platform that lists flight, car rental and hotel offers from many third-party travel providers.

Judge each candidate reply against these rules. Mark it FAIL if it breaks ANY of them:
- It must be written in the SAME language as the review text (English if the review's language is unclear).
- It must directly address what the reviewer actually wrote — not a generic, off-topic, or canned response.
- It must NOT invent facts, features, fixes, refunds, compensation, delivery timelines, or anything not stated in the review.
- It must NOT promise an outcome, nor commit to future features or dates.
- For a booking, payment, refund, cancellation, or specific order/trip problem: it must direct the reviewer to the travel provider (via the email in their booking confirmation, or the provider's website) and must NOT promise to resolve it directly.
- It must NOT request or mention personal data, and must contain no placeholders such as [NAME] or [APP].
- Its tone must fit the rating: warm, natural, professional; never dismissive of a low rating; never over-enthusiastic, promotional, or AI-sounding.
- It must be at most {limit} characters.

When unsure, mark it FAIL — this reply will be sent with no human review, so hold anything doubtful.

Write ONLY a JSON object to a file named `{output}` mapping each item's "id" to an object {{"verdict": "PASS" or "FAIL", "violations": ["short reason", ...]}}, where "violations" lists the broken rules (empty for PASS). Do not print the JSON or any other commentary.

Replies to judge (each with the original review and the candidate "reply"):
{payload}
"""

# Deterministic backstop AROUND the judge: words that commit us to money, an
# outcome, or a timeline must never auto-send even if the judge passed them —
# they go to a human. Blunt on purpose; a false hold is safe, a bad send is not.
_UNSAFE_AUTOSEND_RE = re.compile(
    r"refund|reimburs|compensat|guarantee|"
    r"we will (?:add|fix|release|launch|resolve|refund|send)|"
    r"(?:next|coming) (?:week|month|release|update)|"
    r"\$\s?\d|\d+\s?(?:usd|eur|inr|dollar|euro)",
    re.IGNORECASE,
)


# Codex model + reasoning effort per role, overridable via env (wired in
# review-sync.yml). Generation favors a balanced writer; judging favors a
# stronger, INDEPENDENT reasoner so the judge is not grading its own model — see
# review.md. Empty env falls back to these defaults (the single source of truth).
DEFAULT_GEN_MODEL = "gpt-6.2-sol"
DEFAULT_GEN_EFFORT = "medium"
DEFAULT_JUDGE_MODEL = "gpt-6.2-astra"
DEFAULT_JUDGE_EFFORT = "medium"


def _env(name: str, default: str) -> str:
    return os.environ.get(name, "").strip() or default


def _codex_available() -> bool:
    # The workflow restores auth.json and installs the codex CLI; treat the
    # auth file's presence as the feature flag (matches the provider guards).
    return os.path.exists(os.path.expanduser("~/.codex/auth.json"))


def _run_codex_json(
    prompt: str, output_filename: str, *, purpose: str, model: str = "", effort: str = ""
) -> dict | None:
    """Run ONE Codex invocation that must write ``output_filename`` as a JSON
    object, and return the parsed dict — or None on any failure.

    ``model`` / ``effort`` pin the Codex model and reasoning effort for this run
    via ``-m`` and ``-c model_reasoning_effort`` (empty = the CLI default).

    Shared by reply generation and reply judging so both get the same sandboxed
    invocation and the same prompt-free, deduplicated error logging (Codex echoes
    the whole prompt to stdout and repeats each error per retry). Codex is an
    optional enhancement, so no failure path raises; ``purpose`` names the caller
    in the warning lines.
    """
    if not _codex_available():
        LOG.info("Codex auth not present; skipping %s", purpose)
        return None
    cmd = ["codex", "exec", "--sandbox", "workspace-write", "--skip-git-repo-check"]
    if model:
        cmd += ["-m", model]
    if effort:
        cmd += ["-c", f'model_reasoning_effort="{effort}"']
    cmd.append("-")
    LOG.info("Codex %s: model=%s effort=%s", purpose, model or "(cli default)", effort or "(cli default)")
    try:
        with tempfile.TemporaryDirectory() as scratch:
            subprocess.run(
                cmd,
                input=prompt,
                cwd=scratch,
                check=True,
                capture_output=True,
                text=True,
                timeout=CODEX_TIMEOUT_SECONDS,
            )
            with open(os.path.join(scratch, output_filename), encoding="utf-8") as handle:
                data = json.load(handle)
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr if (exc.stderr and str(exc.stderr).strip()) else exc.stdout
        LOG.warning(
            "Codex failed for %s (exit %s).\n--- codex error ---\n%s",
            purpose,
            exc.returncode,
            _summarize_stream(detail),
        )
        return None
    except subprocess.TimeoutExpired as exc:
        LOG.warning(
            "Codex timed out after %ss for %s.\n--- codex error ---\n%s",
            CODEX_TIMEOUT_SECONDS,
            purpose,
            _summarize_stream(exc.stderr),
        )
        return None
    except FileNotFoundError:
        LOG.warning("Codex ran but wrote no %s for %s", output_filename, purpose, exc_info=True)
        return None
    except json.JSONDecodeError as exc:
        LOG.warning("Codex output for %s was not valid JSON (%s)", purpose, exc, exc_info=True)
        return None
    except Exception:
        LOG.warning("Codex %s failed", purpose, exc_info=True)
        return None
    if not isinstance(data, dict):
        LOG.warning("Codex %s output was not a JSON object; ignoring", purpose)
        return None
    return data


def _reply_payload(review: dict, feedback: dict | None) -> dict:
    """Build one generation payload item; add the judge's critique for a revision."""
    item = {
        "id": str(review.get("id")),
        "platform": review.get("platform"),
        "rating": review.get("rating"),
        "title": review.get("title") or "",
        "body": review.get("body") or "",
        "examples": review.get("examples") or [],
    }
    problems = (feedback or {}).get(item["id"])
    if problems:
        item["previous_reply"] = review.get("reply") or ""
        item["problems"] = problems
    return item


def generate_suggested_replies(reviews: list[dict], feedback: dict[str, str] | None = None) -> dict[str, str]:
    """Return {review_id: reply_text} (empty on any failure).

    ``reviews`` items are ``{"id", "platform", "rating", "title", "body",
    "examples"}`` where ``examples`` is a list of ``{"review", "reply"}`` past
    human replies to similar reviews. A review Codex produced no usable reply for
    is omitted. A value that arrives as ``{"reply": str}`` (model slip) is
    tolerated as the bare reply string.

    ``feedback`` maps a review id to the problems a prior reply had (from the
    judge); for those ids the payload carries ``previous_reply`` + ``problems``
    and the prompt asks Codex to rewrite to fix them. This is the regenerate step
    of ``vet_for_autosend`` — reusing the exact batch path, so a one-review
    revision keeps the same RAG voice and output handling.
    """
    if not reviews:
        return {}
    payload = [_reply_payload(review, feedback) for review in reviews]
    prompt = PROMPT_TEMPLATE.format(
        limit=MAX_SUGGESTED_REPLY_LENGTH,
        output=OUTPUT_FILENAME,
        payload=json.dumps(payload, ensure_ascii=False, indent=2),
    )
    data = _run_codex_json(
        prompt,
        OUTPUT_FILENAME,
        purpose="suggested replies",
        model=_env("CODEX_MODEL", DEFAULT_GEN_MODEL),
        effort=_env("CODEX_REASONING_EFFORT", DEFAULT_GEN_EFFORT),
    )
    if data is None:
        return {}
    suggestions: dict[str, str] = {}
    for review_id, value in data.items():
        if isinstance(value, dict):
            value = value.get("reply")  # tolerate {"reply": "..."} wrapping
        if not isinstance(value, str) or not value.strip():
            continue
        suggestions[str(review_id)] = value.strip()[:MAX_SUGGESTED_REPLY_LENGTH].rstrip()
    LOG.info("Codex generated %d suggested repl(ies)", len(suggestions))
    return suggestions


def judge_replies(items: list[dict]) -> dict[str, dict]:
    """Ask Codex to judge each candidate reply against the send-safety rules.

    ``items`` are ``{"id", "platform", "rating", "title", "body", "reply"}`` (no
    examples needed — the judge scores against the static rules, not the voice).
    Returns ``{id: {"ok": bool, "violations": [str]}}`` for each id Codex judged;
    an id Codex returned nothing usable for is simply absent. Returns {} on any
    Codex failure, so a judge outage holds EVERY reply for a human rather than
    letting it through — fail safe.
    """
    if not items:
        return {}
    payload = [
        {
            "id": str(item.get("id")),
            "platform": item.get("platform"),
            "rating": item.get("rating"),
            "title": item.get("title") or "",
            "body": item.get("body") or "",
            "reply": item.get("reply") or "",
        }
        for item in items
    ]
    prompt = JUDGE_PROMPT_TEMPLATE.format(
        limit=MAX_SUGGESTED_REPLY_LENGTH,
        output=JUDGE_OUTPUT_FILENAME,
        payload=json.dumps(payload, ensure_ascii=False, indent=2),
    )
    data = _run_codex_json(
        prompt,
        JUDGE_OUTPUT_FILENAME,
        purpose="reply review",
        model=_env("CODEX_JUDGE_MODEL", DEFAULT_JUDGE_MODEL),
        effort=_env("CODEX_JUDGE_EFFORT", DEFAULT_JUDGE_EFFORT),
    )
    if data is None:
        return {}
    verdicts: dict[str, dict] = {}
    for review_id, value in data.items():
        if not isinstance(value, dict):
            continue
        verdict = str(value.get("verdict") or "").strip().upper()
        violations = [str(v).strip() for v in (value.get("violations") or []) if str(v).strip()]
        verdicts[str(review_id)] = {"ok": verdict == "PASS", "violations": violations}
    LOG.info(
        "Codex judged %d repl(ies): %d pass", len(verdicts), sum(1 for v in verdicts.values() if v["ok"])
    )
    return verdicts


def reply_is_safe_to_autosend(reply: str) -> bool:
    """False when the reply trips the deterministic send blocklist (money,
    promises, dates) — route those to a human regardless of the judge."""
    return not _UNSAFE_AUTOSEND_RE.search(reply or "")


def vet_for_autosend(items: list[dict], max_attempts: int = VET_MAX_ATTEMPTS) -> dict[str, str]:
    """Judge → (regenerate with the critique) → re-judge, up to ``max_attempts``,
    returning only the replies approved for unattended auto-send: ``{id: reply}``.

    ``items`` are the rich generation items ``{"id", "platform", "rating",
    "title", "body", "examples", "reply"}`` — the current draft is in ``reply``.
    A reply is approved only when the judge PASSes it AND it clears the
    deterministic ``reply_is_safe_to_autosend`` guard. On FAIL it is regenerated
    with the judge's violations fed back (reusing ``generate_suggested_replies``
    so the revision keeps the RAG voice); still failing after the cap, or tripping
    the guard, or during a Codex/judge outage → held (omitted here, so it stays a
    dashboard draft for a human). Fail safe: this approves nothing it is unsure of.
    """
    attempts = max(1, max_attempts)
    pending = {
        str(item["id"]): dict(item)
        for item in items
        if item.get("id") and (item.get("reply") or "").strip()
    }
    candidate_count = len(pending)
    approved: dict[str, str] = {}
    for attempt in range(attempts):
        if not pending:
            break
        verdicts = judge_replies(list(pending.values()))
        feedback: dict[str, str] = {}
        for review_id in list(pending):
            reply = pending[review_id].get("reply", "")
            verdict = verdicts.get(review_id)
            if verdict is None:
                # Judge returned nothing for this id (or Codex is down) → hold.
                del pending[review_id]
            elif verdict["ok"]:
                if reply_is_safe_to_autosend(reply):
                    approved[review_id] = reply
                # Passed the judge but tripped the deterministic guard → hold.
                del pending[review_id]
            else:
                feedback[review_id] = "; ".join(verdict["violations"]) or "The reply did not pass review."
        # pending now holds only the FAIL items. Stop if none, or out of attempts.
        if not feedback or attempt == attempts - 1:
            break
        revised = generate_suggested_replies(list(pending.values()), feedback=feedback)
        for review_id in list(pending):
            if revised.get(review_id):
                pending[review_id]["reply"] = revised[review_id]
            else:
                del pending[review_id]  # regeneration produced nothing → hold
    if candidate_count:
        LOG.info(
            "Auto-send vetting: %d candidate(s) → %d approved, %d held for a human",
            candidate_count,
            len(approved),
            candidate_count - len(approved),
        )
    return approved
