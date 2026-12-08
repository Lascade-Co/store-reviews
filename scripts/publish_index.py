"""Build the dashboard-wide index (``{R2_DATA_PREFIX}/index.json``).

The combined (WhatsApp-web) dashboard loads its left rail — every app plus an
"unread" badge — from ONE small file, then lazy-loads a per-app review file only
when that app is clicked. This script writes that one file.

It runs as a SINGLE job AFTER every per-app sync job (like consolidate_corpus),
so there is exactly one writer and no concurrent-write race: it reads apps.json
for the app list, downloads each app's already-published ``{appcode}.json`` from
R2, counts the reviews still needing a human reply, and uploads the summary.

It also posts the run's ONE combined Slack message: because the sync matrix fans
a job out per app, no single app job knows the whole run's totals, so each app
writes a per-run summary to R2 and this job — the only one that runs after the
whole matrix — reads them all, keeps this run's, sums them and notifies once.

Resilient by design: an app whose data file is missing or unreadable (e.g. its
sync job failed, or it has never run) is still listed with ``pending: 0`` rather
than dropped, so the rail always shows the full app roster.
"""

import logging
import os
import random
import time

from common import app_registry, publish
from common.state_manager import _is_missing, _is_precondition_failed, now_iso


LOG = logging.getLogger(__name__)

INDEX_FILENAME = "index.json"


def _index_key() -> str:
    prefix = publish._require_env("R2_DATA_PREFIX").strip("/")
    return f"{prefix}/{INDEX_FILENAME}"


def _pending_count(payload: dict | None) -> int:
    """Reviews still awaiting a human reply (auto-replied ones are informational)."""
    if not isinstance(payload, dict):
        return 0
    reviews = payload.get("reviews")
    if not isinstance(reviews, list):
        return 0
    return sum(1 for review in reviews if isinstance(review, dict) and not review.get("auto_replied"))


def _load_apps() -> list[dict]:
    # The registry (R2 apps.json, dashboard-managed) is the source of truth; it
    # falls back to the repo seed until the R2 object exists.
    return app_registry.all_apps()


def build_index(apps: list[dict]) -> dict:
    summaries: list[dict] = []
    for app in apps:
        app_code = str(app.get("appcode", "")).strip()
        if not app_code:
            continue
        payload = publish.download_current(app_code)  # reads {prefix}/{appcode}.json
        summaries.append(
            {
                "appcode": app_code,
                "appname": str(app.get("appname") or app_code),
                # Carry status so the rail can badge a paused app; default active.
                "status": str(app.get("status") or "active"),
                "pending": _pending_count(payload),
                "updated_at": payload.get("generated_at") if isinstance(payload, dict) else None,
            }
        )
    # Most-pending first: the rail shows what needs attention at the top.
    # Most-pending first (apps with new reviews on top); among equal counts, the
    # most recently updated app ranks higher.
    summaries.sort(key=lambda item: (item.get("pending", 0), item.get("updated_at") or ""), reverse=True)
    return {"generated_at": now_iso(), "apps": summaries}


def rebuild_index_atomically(max_attempts: int = 8, apps_hint: list | None = None) -> None:
    """Rebuild and publish index.json from the registry with ETag optimistic
    concurrency.

    Parallel registry ops (and this job) can all write index.json; an
    unconditional PUT could let a STALER rebuild land last and show a deleted app.
    Reading the index's ETag and conditional-putting — rebuilding from the
    FRESHEST ``apps.json`` on a conflict — guarantees the last successful write
    reflects the latest roster. ``apps_hint`` lets the caller reuse an apps list it
    already loaded for the FIRST attempt (a retry always re-reads fresh).
    """
    client = publish._r2_client()
    bucket = publish._require_env("R2_BUCKET")
    key = _index_key()
    for attempt in range(1, max_attempts + 1):
        try:
            current = client.get_object(Bucket=bucket, Key=key)
            etag = current.get("ETag")
        except Exception as exc:
            if not _is_missing(exc):
                raise
            etag = None  # index.json doesn't exist yet → create it
        apps = apps_hint if (attempt == 1 and apps_hint is not None) else app_registry.all_apps()
        index = build_index(apps)
        body = publish.encode_payload(index).encode("utf-8")
        cond = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
        try:
            client.put_object(
                Bucket=bucket, Key=key, Body=body,
                ContentType="application/json; charset=utf-8", CacheControl="no-cache", **cond,
            )
            LOG.info("Published dashboard index with %d app(s)", len(index.get("apps", [])))
            return
        except Exception as exc:
            if not (_is_precondition_failed(exc) or (_is_missing(exc) and etag)):
                raise
            LOG.info("index.json changed under us; rebuilding and retrying (attempt %d/%d)", attempt, max_attempts)
            if attempt < max_attempts:
                time.sleep(random.uniform(0.1, 0.4) * attempt)
    raise RuntimeError(f"Could not publish {INDEX_FILENAME} after {max_attempts} attempts")


def _aggregate_run(apps: list[dict], run_id: str) -> tuple[int, int, list[str]]:
    """Sum THIS run's per-app summaries → (total_new, total_auto, apps_with_new)."""
    # The run id is what separates this run's summaries from stale leftovers. With
    # no run id we can't tell them apart, so fail CLOSED (sum nothing, no Slack)
    # rather than counting every lingering runs/*.json into the combined message.
    if not run_id:
        LOG.warning("GITHUB_RUN_ID is empty; skipping run aggregation (not summing stale summaries)")
        return 0, 0, []
    total_new = 0
    total_auto = 0
    apps_with_new: list[str] = []
    for app in apps:
        app_code = str(app.get("appcode", "")).strip()
        if not app_code:
            continue
        summary = publish.download_run_summary(app_code)
        if not isinstance(summary, dict):
            continue  # app never ran, or its summary is missing/unreadable
        # Count only summaries written by THIS run. A job that failed before
        # writing its summary leaves the previous run's file behind (older run
        # id); skipping it keeps stale counts out of the total.
        if str(summary.get("run_id", "")).strip() != run_id:
            continue
        new = int(summary.get("new", 0) or 0)
        total_new += new
        total_auto += int(summary.get("auto", 0) or 0)
        if new > 0:
            apps_with_new.append(str(summary.get("appname") or app_code))
    return total_new, total_auto, apps_with_new


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    apps = _load_apps()
    if not apps:
        LOG.warning("No apps in apps.json; writing an empty index")
    rebuild_index_atomically(apps_hint=apps)  # reuse the load above for the first build
    # After the index is published, aggregate every app's per-run summary into one
    # combined Slack message (fires only when new reviews arrived this run).
    run_id = os.environ.get("GITHUB_RUN_ID", "").strip()
    total_new, total_auto, apps_with_new = _aggregate_run(apps, run_id)
    publish.notify_slack(total_new, total_auto, apps_with_new)


if __name__ == "__main__":
    main()
