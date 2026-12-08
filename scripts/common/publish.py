"""Build and publish the per-app pending-reviews file for the web dashboard.

The data file is a living pending-list: each run appends new reviews (full
content captured at fetch time) and drops replied/expired entries. State stays
the authority on which entries exist; the file carries the words between runs
(git state deliberately stores no review content). The payload is stored as
plain JSON — access control is the unguessable R2 path prefix, and plain JSON
keeps the file directly inspectable when debugging.
"""

import json
import logging
import os

from common.slack_client import SlackClient
from common.state_manager import now_iso


LOG = logging.getLogger(__name__)


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is required to publish the dashboard data file")
    return value


# Lazy singleton: boto3 clients are thread-safe and meant to be reused, so with
# state now on R2 (many ops per run) we build + connect once, not per operation.
_R2_CLIENT = None


def _r2_client():
    # R2 speaks the S3 API; boto3 is the supported client. Imported lazily so
    # the test suite and Slack-mode runs never need boto3 installed.
    global _R2_CLIENT
    if _R2_CLIENT is not None:
        return _R2_CLIENT
    import boto3
    from botocore.config import Config

    account_id = _require_env("R2_ACCOUNT_ID")
    _R2_CLIENT = boto3.client(
        "s3",
        endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
        aws_access_key_id=_require_env("R2_ACCESS_KEY_ID"),
        aws_secret_access_key=_require_env("R2_SECRET_ACCESS_KEY"),
        region_name="auto",
        # Newer boto3 defaults to streaming CRC checksums that R2's S3 layer
        # does not accept on all operations; compute only when required.
        config=Config(
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )
    return _R2_CLIENT


def _object_key(app_code: str) -> str:
    prefix = _require_env("R2_DATA_PREFIX").strip("/")
    return f"{prefix}/{app_code}.json"


def encode_payload(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def decode_payload(blob: str) -> dict | None:
    try:
        data = json.loads(blob)
    except Exception:
        LOG.warning("Existing dashboard data file could not be parsed; starting a fresh list")
        return None
    return data if isinstance(data, dict) else None


def _download_json(key: str, describe: str) -> dict | None:
    """Fetch and decode a JSON object from R2 by key, or None when absent/invalid."""
    client = _r2_client()
    try:
        response = client.get_object(Bucket=_require_env("R2_BUCKET"), Key=key)
    except client.exceptions.NoSuchKey:
        return None
    except Exception as exc:  # first run, missing bucket perms, etc.
        LOG.warning("Could not download %s: %s", describe, exc)
        return None
    return decode_payload(response["Body"].read().decode("utf-8"))


def download_current(app_code: str) -> dict | None:
    """Fetch the previous pending-list from R2, or None when absent/invalid."""
    return _download_json(_object_key(app_code), "previous dashboard file")


def _runs_key(app_code: str) -> str:
    prefix = _require_env("R2_DATA_PREFIX").strip("/")
    return f"{prefix}/runs/{app_code}.json"


def write_run_summary(app_details: dict, new_count: int, auto_count: int) -> None:
    """Record this app's per-run counts to R2 for the combined Slack message.

    The sync matrix fans one job out per app, so no single job knows the whole
    run's totals. Each app writes its own tiny summary here (stamped with the
    GitHub run id); the single publish-index job that runs after the matrix reads
    them all back, keeps only this run's, sums them and posts ONE message. Written
    every run (even with zero new) so a stale file left by a job that failed
    before this step — it keeps an older run id — is ignored by the aggregator.
    """
    app_code = app_details.get("appcode", "")
    summary = {
        "run_id": os.environ.get("GITHUB_RUN_ID", "").strip(),
        "appcode": app_code,
        "appname": app_details.get("appname") or app_code,
        "new": int(new_count),
        "auto": int(auto_count),
        "manual": max(int(new_count) - int(auto_count), 0),
        "at": now_iso(),
    }
    put_json(_runs_key(app_code), summary)
    LOG.info("Recorded run summary for %s: %d new, %d auto-replied", app_code, summary["new"], summary["auto"])


def download_run_summary(app_code: str) -> dict | None:
    """Read one app's per-run summary (written by ``write_run_summary``)."""
    return _download_json(_runs_key(app_code), f"run summary for {app_code}")


def put_json(key: str, payload: dict) -> None:
    """Write a JSON object to an R2 key (no-cache, UTF-8).

    The single place that uploads a dashboard JSON file to R2 — reused by the
    per-app data file (``upload``) and the dashboard index (``publish_index``),
    so the content type and cache policy stay identical.
    """
    client = _r2_client()
    client.put_object(
        Bucket=_require_env("R2_BUCKET"),
        Key=key,
        Body=encode_payload(payload).encode("utf-8"),
        ContentType="application/json; charset=utf-8",
        # The page must always see the latest upload through the fixed URL.
        CacheControl="no-cache",
    )


def upload(payload: dict, app_code: str) -> None:
    put_json(_object_key(app_code), payload)
    LOG.info("Uploaded dashboard data file for %s (%d pending review(s))", app_code, len(payload.get("reviews", [])))


def _entry_is_pending(entry: dict, states: dict) -> bool:
    """Keep an entry only while its review is active in state and un-replied."""
    state = states.get(entry.get("platform"))
    if not isinstance(state, dict):
        return False
    review = state.get("reviews", {}).get(entry.get("review_id"))
    if not isinstance(review, dict):
        return False  # pruned/expired
    if review.get("auto_replied"):
        return True  # keep showing with the "Auto replied" badge until pruned (~7 days)
    if review.get("last_sent_reply_hash"):
        return False  # replied via the dashboard — never shown again
    if any(key.endswith("_reply_sent") and value for key, value in review.items()):
        return False  # already answered at the store (e.g. via the console)
    return True


def _reconcile_status(entry: dict, states: dict) -> dict:
    """Refresh an entry's status fields from the authoritative state.

    State is the source of truth for whether a review was (auto-)replied; the
    entry only carries the words. A carried-forward entry can be stale — e.g. a
    review re-collected while Codex was down writes ``auto_replied: False`` even
    though an earlier run already auto-replied it (state says ``True``). Without
    this, the dashboard would show an already-replied review as an editable
    pending one and invite a DUPLICATE reply. So trust state for the flag.
    """
    state = states.get(entry.get("platform"))
    review = state.get("reviews", {}).get(entry.get("review_id")) if isinstance(state, dict) else None
    if isinstance(review, dict) and review.get("auto_replied"):
        entry["auto_replied"] = True
        entry["replied"] = True
    return entry


def build_list(
    previous: dict | None,
    states: dict,
    new_entries: list[dict],
    app_details: dict,
) -> dict:
    """previous non-replied entries + new reviews; state decides both.

    ``app_details`` is the app object from apps.json ({appname, appcode,
    infisical_slug}); it is stored under "app_details" so the dashboard reads the
    display name and code straight from the data file (keyed only by appcode in
    the URL).
    """
    reviews: list[dict] = []
    seen: set[tuple] = set()
    old_reviews = previous.get("reviews", []) if isinstance(previous, dict) else []
    for entry in old_reviews:
        if not isinstance(entry, dict):
            continue
        key = (entry.get("platform"), entry.get("review_id"))
        if key in seen or not _entry_is_pending(entry, states):
            continue
        seen.add(key)
        reviews.append(_reconcile_status(entry, states))
    for entry in new_entries:
        key = (entry.get("platform"), entry.get("review_id"))
        if key in seen or not _entry_is_pending(entry, states):
            continue
        seen.add(key)
        reviews.append(_reconcile_status(entry, states))
    reviews.sort(key=lambda item: item.get("reviewed_at") or "", reverse=True)
    return {
        "app_details": app_details,
        "generated_at": now_iso(),
        "reviews": reviews,
    }


def notify_slack(total_new: int, total_auto: int, app_names: list[str]) -> None:
    """Post ONE combined run notification covering every app.

    The dashboard is unified (one left-rail list of all apps), so a single
    message per run — not one per app — matches it. Fires only when new reviews
    arrived this run; lists the apps that got them plus run-wide totals, and
    links the single combined dashboard root (never a per-app ``?app=`` URL).
    Called once by the publish-index job after it aggregates every app's
    per-run summary.
    """
    if total_new <= 0:
        return
    site = os.environ.get("SITE_BASE_URL", "").strip().rstrip("/")
    if not site:
        LOG.warning("SITE_BASE_URL not set; skipping Slack notification")
        return
    # How many of the run's new reviews still need a human on the dashboard.
    manual_count = max(total_new - total_auto, 0)
    apps_label = ", ".join(name for name in app_names if name) or "—"
    try:
        slack = SlackClient()
        # Labelled fields (bold labels via *…*). Slack trims real leading/trailing
        # whitespace, so U+2800 (Braille blank — a printable Symbol, not
        # whitespace) is used to frame the message with a blank line at the bottom.
        slack.post_review(
            f"*Apps:* {apps_label}\n"
            f"*New Reviews:* {total_new}\n"
            f"*Auto-replied:* {total_auto}\n"
            f"*Needs manual reply:* {manual_count}\n"
            f"*Dashboard:* {site}/\n"
            f"⠀\n"
        )
    except Exception:
        # Notification is best-effort: the data files are already uploaded.
        LOG.warning("Slack notification failed; dashboard data was published anyway", exc_info=True)


def publish(app_details: dict, states: dict, new_entries: list[dict]) -> None:
    """Merge, upload, and record this app's run summary. states = {"appstore": ..., "playstore": ...}.

    ``app_details`` is the app object from apps.json ({appname, appcode,
    infisical_slug}); appcode names the R2 file and dashboard link. The Slack
    notification is NOT sent here: the matrix runs one job per app, so each app
    only records its counts and the single publish-index job posts one combined
    message for the whole run.
    """
    app_code = app_details["appcode"]
    previous = download_current(app_code)
    payload = build_list(previous, states, new_entries, app_details)
    upload(payload, app_code)
    # Count only NEW reviews that are actually pending — i.e. shown on the
    # dashboard. A freshly-fetched review that already had a store reply is
    # recorded but filtered out of the dashboard; it must not inflate the
    # "new reviews received" number so the combined message matches the dashboard.
    new_pending = sum(1 for entry in new_entries if _entry_is_pending(entry, states))
    auto_count = sum(1 for entry in new_entries if entry.get("auto_replied"))
    # Only write a run summary when this app actually has new pending reviews. An
    # app with none contributes 0 to the combined Slack message whether or not it
    # writes (the aggregator is run-id gated and ignores absent/stale summaries),
    # so skipping saves one R2 PUT per quiet app each run.
    if new_pending:
        write_run_summary(app_details, new_pending, auto_count)
    else:
        LOG.info("No new pending reviews for %s; skipping run summary", app_details.get("appcode", ""))
