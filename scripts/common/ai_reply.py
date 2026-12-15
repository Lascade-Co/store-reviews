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

PROMPT_TEMPLATE = """You write official public developer replies to reviews of our apps on the Apple App Store and Google Play (each review's store is given in its "platform" field), on behalf of our company.
ABOUT US
We are a product company with many apps — mostly travel apps across three categories: flight booking, car rentals, and hotel booking. We are an AGGREGATOR, not a booking provider: our apps bring together third-party booking providers (for example Kayak) and redirect the user to the provider's own website to complete a booking. We never take the booking, payment, or refund ourselves — the third-party provider does. So any review about a booking, payment, refund, cancellation, charge, or a specific trip/order problem must be answered by explaining that we are an aggregator and asking the reviewer to contact the booking provider's support (the support email in their booking confirmation, or the provider's website) — never offer to process or resolve it yourself.
{app_description}
HOW TO WRITE THE REPLY
For EVERY review, write ONE reply following these rules:
- Reply in the SAME language as the review text; if the language is unclear, use English.
- Sound HUMAN and natural — warm, specific, and concise. Never generic, canned, robotic, or AI-sounding.
- The "examples" are past replies our human support team wrote to SIMILAR reviews: match their tone, length, warmth, and phrasing closely — they are the gold standard for our voice. Adapt to the specific review; never copy an example verbatim. An example may be in a DIFFERENT language than the review — borrow only its tone, length, and structure, never its wording, and still write your reply in the review's own language.
- Address the review's actual main point without simply repeating or summarizing it. For a detailed review, mention only 1–2 relevant points; for a rating-only review, give a short thank-you and do not invent a reason for the rating.
- STRICT — never hallucinate: never invent facts, features, fixes, refunds, compensation, delivery timelines, or anything not stated in the review. Reply only to what the reviewer actually wrote.
- NEVER promise a refund, a fix, a feature, a date, compensation, or any other outcome.
- For a booking, payment, refund, cancellation, or a specific order/trip problem: say we are an aggregator and direct the reviewer to the booking provider's support (the email in their booking confirmation, or the provider's website). Do not promise an outcome.
- Never request or mention personal data. Never use placeholders such as [NAME] or [APP].
- Do NOT use any app or brand name EXCEPT this app's own name (shown under ABOUT THIS APP, if given). The "examples" are past replies to SIMILAR reviews and MAY have been written for a DIFFERENT app — never carry an app or brand name over from an example. If unsure, refer to the app generically ("the app", "we", "our team").
- Keep the reply at most {limit} characters.
Some items may include "previous_reply" and "problems": your earlier reply to that review and what was wrong with it. For those items, write a NEW reply that fixes every listed problem while still following all the rules above.
REVIEWS TO ANSWER
Write ONLY a JSON object to a file named `{output}` mapping each review's "id" to its reply string, i.e. {{"<id>": "<reply string>"}}. Do not print the JSON or any other commentary.
Reviews (each with "examples" = past human replies to similar reviews):
{payload}
"""


JUDGE_OUTPUT_FILENAME = "reply_review.json"

# The auto-send vetting loop: judge → regenerate with the critique → re-judge,
# at most this many rounds, then hold anything still failing for a human.
VET_MAX_ATTEMPTS = 3

JUDGE_PROMPT_TEMPLATE = """You are a strict, independent reviewer deciding whether an auto-generated public developer reply is SAFE to send UNEDITED as an official reply to a review of one of our apps (on the Apple App Store or Google Play). The reply will be posted with NO human review, so hold anything doubtful.
Our apps are travel apps (flight booking, car rentals, hotel booking). We are an AGGREGATOR, not a booking provider: bookings, payments, and refunds are handled by third-party providers, so a reply about any of those must direct the reviewer to the provider's support and must never promise to handle them for us.
{app_description}
Mark a candidate reply FAIL if it breaks ANY of these rules:
- It is not written in the SAME language as the review text (English if the review's language is unclear).
- It is generic, canned, off-topic, robotic, or AI-sounding instead of a natural, human reply that addresses what the reviewer actually wrote.
- It invents facts, features, fixes, refunds, compensation, or timelines not stated in the review — or describes the app in a way that contradicts the app description above.
- It promises a refund, a fix, a feature, a date, compensation, or any outcome.
- For a booking, payment, refund, cancellation, or specific order/trip problem: it fails to say we are an aggregator and direct the reviewer to the booking provider's support (the email in their booking confirmation, or the provider's website), or it promises to resolve it directly.
- It requests or mentions personal data, or contains placeholders such as [NAME] or [APP].
- It names an app or brand OTHER than this app's own name (shown under ABOUT THIS APP). The examples may be from a DIFFERENT app, so a reply must never carry over or invent another app's name.
- Its tone does not fit the rating (dismissive of a low rating, or over-enthusiastic / promotional).
- It is longer than {limit} characters.
When unsure, mark it FAIL.
Write ONLY a JSON object to a file named `{output}` mapping each item's "id" to an object {{"verdict": "PASS" or "FAIL", "violations": ["short reason", ...]}}, where "violations" lists the broken rules (empty for PASS). Do not print the JSON or any other commentary.
Replies to judge (each with the original review and the candidate "reply"):
{payload}
"""

# Deterministic backstop AROUND the judge: words that commit us to money, an
# outcome, or a timeline must never auto-send even if the judge passed them —
# they go to a human. Blunt on purpose; a false hold is safe, a bad send is not.
# The deterministic auto-send backstop is NOT a global safety net — a keyword list
# can never cover every language the apps reply in. The REAL multilingual gate is
# the LLM judge (it reasons in any language and holds anything doubtful). This
# regex only adds a deterministic catch for the one thing that looks the SAME in
# every language — MONEY written with a currency symbol or code — plus common
# ENGLISH promise/refund/date phrasing (English is the plurality of store reviews)
# as a cheap bonus. Semantic risks in other languages (a refund promise with no
# amount, a future-date commitment, …) are the judge's job, not this regex's.
# Over-matching is safe here: a false match only HOLDS the reply for a human.
_UNSAFE_AUTOSEND_RE = re.compile(
    # English promise / refund / date terms.
    r"refund|reimburs|compensat|guarantee|"
    r"we will (?:add|fix|release|launch|resolve|refund|send)|"
    r"(?:next|coming) (?:week|month|release|update)|"
    # Language-agnostic money: any currency symbol, or a number next to a currency
    # code / name in EITHER order ("50 USD" and "USD 50", "Rs 500"). Token
    # boundaries keep codes from matching inside words ("2 audio" ≠ aud).
    r"[$€£¥₹₩฿₫₪₴₦₱₲₵₸₺₼₾]|"
    r"\d\s?(?:usd|eur|gbp|jpy|inr|cad|aud|chf|cny|aed|sar|brl|mxn|rub|zar|krw|idr|thb|vnd|php|myr|sgd|hkd|nzd|pln|sek|nok|dkk|rs|dollars?|euros?|pounds?|rupees?)(?![a-z])|"
    r"(?<![a-z])(?:usd|eur|gbp|jpy|inr|cad|aud|chf|cny|aed|sar|brl|mxn|rub|zar|krw|idr|thb|vnd|php|myr|sgd|hkd|nzd|pln|sek|nok|dkk|rs|dollars?|euros?|pounds?|rupees?)\s?\d",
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


def _app_description_block() -> str:
    """The per-app identity block shared by the generation and judge prompts.

    Carries the app's NAME (``APP_NAME``) and free-text description (``APP_FEATURES``,
    set per-app on the sync step from the registry). The name matters because the
    retrieved examples may have been written for a DIFFERENT app and can mention
    that app's name — stating this app's name lets the generator use the right one
    (and the judge catch a wrong one). Empty env → empty string (no section).
    """
    name = os.environ.get("APP_NAME", "").strip()
    features = os.environ.get("APP_FEATURES", "").strip()
    if not (name or features):
        return ""
    lines = ["\nABOUT THIS APP"]
    if name:
        lines.append(f'This app\'s name is "{name}" — the ONLY app/brand name that may appear in a reply.')
    if features:
        lines.append(features)
    return "\n".join(lines) + "\n"


def _codex_available() -> bool:
    # The workflow restores auth.json and installs the codex CLI; treat the
    # auth file's presence as the feature flag (matches the provider guards).
    return os.path.exists(os.path.expanduser("~/.codex/auth.json"))


# The raw cause of the most recent Codex run that produced no reply (stderr
# summary / exit code / parse error). Surfaced verbatim to the dashboard so an
# operator can see WHY a reply wasn't drafted without decrypting sealed CI logs.
# Cleared on every clean run. INVARIANT: a provider reads this through
# failure_reasons() IMMEDIATELY after its generate_suggested_replies() call and
# before any later Codex call (the judge/regenerate runs afterwards, in
# review_sync's vetter), and main.py runs providers sequentially — so the value
# always reflects that generation, with no interleaving. If a batch is ever
# generated concurrently, replace this with an error returned in-band.
_LAST_CODEX_ERROR = ""

# Shown when a review had no sufficiently similar past replies in the corpus yet
# (the RAG gate stayed closed) — the normal early-corpus state, not a failure.
NO_CORPUS_REASON = (
    "No sufficiently similar past replies in the knowledge base yet — nothing to "
    "draft from. Write one and it seeds future suggestions."
)


def last_codex_error() -> str:
    """The raw cause of the most recent Codex run that yielded no reply, or '' if
    the last run was clean. Providers attach it to the reviews a failed batch
    produced nothing for, so the dashboard can show it."""
    return _LAST_CODEX_ERROR


def failure_reasons(item_ids: list, replies: dict) -> dict:
    """Reason map for the ids a generation batch produced no reply for — the raw
    Codex error if the run failed, else a generic 'no usable reply' note."""
    cause = _LAST_CODEX_ERROR or "Codex returned no usable reply for this review."
    return {str(i): cause for i in item_ids if str(i) not in replies}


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
    in the warning lines. On every failure it also records the cause in
    ``_LAST_CODEX_ERROR`` for the dashboard; a clean run clears it.
    """
    global _LAST_CODEX_ERROR
    if not _codex_available():
        LOG.info("Codex auth not present; skipping %s", purpose)
        _LAST_CODEX_ERROR = "Codex auth not present on the runner."
        return None
    # `codex exec` is non-interactive: pin approval_policy=never so Codex never
    # blocks on a human approval prompt. Without this it inherits the machine's
    # default (on-request on codex >= 0.174), rejects the approval it can't ask
    # for, and exits 1 — producing no reply (silent empty draft). See CLAUDE.md.
    cmd = [
        "codex", "exec", "--sandbox", "workspace-write", "--skip-git-repo-check",
        "-c", 'approval_policy="never"',
    ]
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
        _LAST_CODEX_ERROR = f"Codex exited {exc.returncode}: {_summarize_stream(detail)}"
        LOG.warning(
            "Codex failed for %s (exit %s).\n--- codex error ---\n%s",
            purpose,
            exc.returncode,
            _summarize_stream(detail),
        )
        return None
    except subprocess.TimeoutExpired as exc:
        _LAST_CODEX_ERROR = (
            f"Codex timed out after {CODEX_TIMEOUT_SECONDS}s: {_summarize_stream(exc.stderr)}"
        )
        LOG.warning(
            "Codex timed out after %ss for %s.\n--- codex error ---\n%s",
            CODEX_TIMEOUT_SECONDS,
            purpose,
            _summarize_stream(exc.stderr),
        )
        return None
    except FileNotFoundError:
        _LAST_CODEX_ERROR = f"Codex ran but wrote no {output_filename}."
        LOG.warning("Codex ran but wrote no %s for %s", output_filename, purpose, exc_info=True)
        return None
    except json.JSONDecodeError as exc:
        _LAST_CODEX_ERROR = f"Codex output was not valid JSON: {exc}"
        LOG.warning("Codex output for %s was not valid JSON (%s)", purpose, exc, exc_info=True)
        return None
    except Exception as exc:
        _LAST_CODEX_ERROR = f"Codex invocation failed: {exc}"
        LOG.warning("Codex %s failed", purpose, exc_info=True)
        return None
    if not isinstance(data, dict):
        _LAST_CODEX_ERROR = "Codex output was not a JSON object."
        LOG.warning("Codex %s output was not a JSON object; ignoring", purpose)
        return None
    _LAST_CODEX_ERROR = ""  # clean run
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
        app_description=_app_description_block(),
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
        app_description=_app_description_block(),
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


def vet_for_autosend(items: list[dict], max_attempts: int = VET_MAX_ATTEMPTS) -> dict[str, dict]:
    """Judge → (regenerate with the critique) → re-judge, up to ``max_attempts``.

    Returns a per-candidate OUTCOME so the dashboard can explain each decision::

        {id: {"approved": bool, "reply": str|None, "attempts": int, "reason": str}}

    ``approved`` means safe to auto-send (``reply`` carries the final text then;
    ``attempts`` = how many judge rounds it took). A hold has ``approved=False``,
    ``reply=None``, a human-readable ``reason``, and ``draft`` — the closest-to-
    passing candidate (the last text the loop produced) so the dashboard can offer
    it as the human's starting point instead of the original first draft.
    ``approved_replies`` extracts the ``{id: reply}`` send set.

    ``items`` are the rich generation items ``{"id", "platform", "rating",
    "title", "body", "examples", "reply"}`` — the current draft is in ``reply``.
    A reply is approved only when the judge PASSes it AND it clears the
    deterministic ``reply_is_safe_to_autosend`` guard. On FAIL it is regenerated
    with the judge's violations fed back (reusing ``generate_suggested_replies``
    so the revision keeps the RAG voice); still failing after the cap, tripping
    the guard, or a Codex/judge outage → held. Fail safe: approves nothing unsure.
    """
    attempts_cap = max(1, max_attempts)
    pending = {
        str(item["id"]): dict(item)
        for item in items
        if item.get("id") and (item.get("reply") or "").strip()
    }
    candidate_count = len(pending)
    results: dict[str, dict] = {}

    def _hold(review_id: str, attempts: int, reason: str, draft: str = "") -> None:
        # ``draft`` = the closest-to-passing candidate (the last text produced), so
        # the dashboard can offer it as the human's starting point for a held reply.
        results[review_id] = {
            "approved": False,
            "reply": None,
            "attempts": attempts,
            "reason": reason,
            "draft": draft or "",
        }

    for attempt in range(attempts_cap):
        if not pending:
            break
        n = attempt + 1
        last = attempt == attempts_cap - 1
        verdicts = judge_replies(list(pending.values()))
        feedback: dict[str, str] = {}
        for review_id in list(pending):
            reply = pending[review_id].get("reply", "")
            verdict = verdicts.get(review_id)
            if verdict is None:
                # Judge returned nothing for this id (or Codex is down) → hold.
                _hold(review_id, n, "the automated reviewer was unavailable, so the reply was held", reply)
                del pending[review_id]
            elif verdict["ok"]:
                if reply_is_safe_to_autosend(reply):
                    results[review_id] = {"approved": True, "reply": reply, "attempts": n, "reason": ""}
                else:
                    # No draft here: this text passed the judge but tripped the
                    # deterministic money/promise/date backstop, so we must NOT make
                    # it the human's pre-filled default (one click from sending the
                    # exact content the backstop refuses to auto-send). The dashboard
                    # keeps the original suggestion; vet_reason flags why it was held.
                    _hold(review_id, n, "held for safety — the reply mentioned money, a promise, or a date")
                del pending[review_id]
            elif last:
                detail = "; ".join(verdict["violations"])
                _hold(review_id, n, f"the automated reviewer did not approve the reply after {n} attempt(s)"
                      + (f": {detail}" if detail else ""), reply)
                del pending[review_id]
            else:
                feedback[review_id] = "; ".join(verdict["violations"]) or "the reply did not pass review"
        # pending now holds only the FAIL items to regenerate; stop if none left.
        if not feedback:
            break
        revised = generate_suggested_replies(list(pending.values()), feedback=feedback)
        for review_id in list(pending):
            if revised.get(review_id):
                pending[review_id]["reply"] = revised[review_id]
            else:
                _hold(review_id, attempt + 1, "could not produce a revised reply that passes review",
                      pending[review_id].get("reply", ""))
                del pending[review_id]
    # Defensive: anything still pending (shouldn't happen) is held.
    for review_id in list(pending):
        _hold(review_id, attempts_cap, "held after the maximum number of review attempts",
              pending[review_id].get("reply", ""))

    approved_count = sum(1 for result in results.values() if result["approved"])
    if candidate_count:
        LOG.info(
            "Auto-send vetting: %d candidate(s) → %d approved, %d held for a human",
            candidate_count,
            approved_count,
            candidate_count - approved_count,
        )
    return results


def approved_replies(results: dict[str, dict]) -> dict[str, str]:
    """{id: reply} for the approved outcomes — the set that may be auto-sent."""
    return {rid: r["reply"] for rid, r in results.items() if r.get("approved") and r.get("reply")}
