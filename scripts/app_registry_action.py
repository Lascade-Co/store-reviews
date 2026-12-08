"""Workflow entry for the dashboard's app-registry actions.

Dispatched by app-registry.yml when a dashboard "Add app" / "Manage apps"
control fires. One entry point, routed by ``REGISTRY_ACTION``; inputs arrive as
environment variables::

  REGISTRY_ACTION = "upsert" | "pause" | "activate" | "delete"
  APP_CODE        = target appcode (pause/activate/delete; also names delete's data keys)
  PAYLOAD         = upsert: JSON object {appcode, appname, infisical_slug, type,
                    autoreply, features}

* ``upsert`` adds a new app or edits an existing one (appcode is immutable).
* ``pause`` / ``activate`` flip ``status`` — a paused app is kept but not synced.
* ``delete`` removes the app from the registry and deletes its R2 data (the
  dashboard file, the per-run summary, the state objects). The RAG corpus (the
  vector DB) is deliberately left untouched — its examples are shared knowledge.

All registry writes use an ETag conditional put (optimistic lock) via
``common.app_registry``.
"""

import json
import logging
import os

from common import app_registry, publish
from common.state_manager import state_object_key


LOG = logging.getLogger(__name__)


def _state_keys(app_code: str) -> list[str]:
    # Reuse the sync's canonical state-path layout so delete always targets the
    # exact objects the sync wrote.
    return [state_object_key(app_code, "appstore"), state_object_key(app_code, "playstore")]


def _delete_keys(keys: list[str]) -> None:
    """Delete R2 objects, tolerating ones that never existed."""
    client = publish._r2_client()
    bucket = publish._require_env("R2_BUCKET")
    for key in keys:
        try:
            client.delete_object(Bucket=bucket, Key=key)
            LOG.info("Deleted R2 object %s", key)
        except Exception as exc:  # a missing object is fine — purge is idempotent
            LOG.warning("Could not delete %s (continuing): %s", key, exc)


def run_upsert(payload_raw: str) -> int:
    if not (payload_raw or "").strip():
        LOG.error("PAYLOAD (the app fields) is required for upsert")
        return 1
    try:
        fields = json.loads(payload_raw)
    except json.JSONDecodeError as exc:
        LOG.error("upsert PAYLOAD is not valid JSON: %s", exc)
        return 1
    try:
        record = app_registry.upsert_app(fields)
    except ValueError as exc:
        LOG.error("upsert rejected: %s", exc)
        return 1
    LOG.info("Upserted app %s (%s, status=%s)", record["appcode"], record["appname"], record["status"])
    return 0


def run_status(app_code: str, status: str) -> int:
    if not app_code:
        LOG.error("APP_CODE is required for %s", status)
        return 1
    try:
        app_registry.set_status(app_code, status)
    except ValueError as exc:
        LOG.error("%s rejected: %s", status, exc)
        return 1
    LOG.info("Set app %s status=%s", app_code, status)
    return 0


def run_delete(app_code: str) -> int:
    if not app_code:
        LOG.error("APP_CODE is required for delete")
        return 1
    # Remove from the registry first so no sync picks it up again mid-delete,
    # then delete its dashboard data file, per-run summary and state objects. The
    # RAG corpus (vector DB) is left untouched on purpose — its learned examples
    # are shared knowledge, not per-app throwaway data.
    app_registry.remove_app(app_code)
    _delete_keys([publish._object_key(app_code), publish._runs_key(app_code), *_state_keys(app_code)])
    LOG.info("Deleted app %s (registry entry + R2 data; corpus left intact)", app_code)
    return 0


def _refresh_index() -> None:
    """Rebuild the dashboard index (index.json) from the current registry so the
    home rail reflects this change NOW, instead of waiting for the next sync's
    publish-index job. Best-effort: the registry write already succeeded, so an
    index-refresh failure only logs (the next sync rebuilds it anyway)."""
    try:
        from publish_index import rebuild_index_atomically

        rebuild_index_atomically()
    except Exception:
        LOG.warning(
            "Could not refresh the dashboard index after the registry change; "
            "the home rail will catch up on the next sync",
            exc_info=True,
        )


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    action = os.environ.get("REGISTRY_ACTION", "").strip().lower()
    app_code = os.environ.get("APP_CODE", "").strip()
    LOG.info("App-registry action: %s (app_code=%s)", action or "(none)", app_code or "-")
    if action == "upsert":
        rc = run_upsert(os.environ.get("PAYLOAD", ""))
    elif action in ("pause", "activate"):
        rc = run_status(app_code, "paused" if action == "pause" else "active")
    elif action == "delete":
        rc = run_delete(app_code)
    else:
        LOG.error("REGISTRY_ACTION must be one of upsert/pause/activate/delete, got %r", action)
        return 2
    # On success, rebuild index.json so the dashboard home updates immediately.
    if rc == 0:
        _refresh_index()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
