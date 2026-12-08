"""Resolve the sync matrix from the R2 app registry (replaces the old jq-on-
apps.json step in set-matrix).

Emits ``apps=<json-array>`` to ``GITHUB_OUTPUT`` for the matrix. With
``MANUAL_APP_CODE`` set (a single manual run) it resolves just that app — active
or paused, so a paused app can still be synced on demand; otherwise it resolves
every **active** app. A missing R2 registry falls back to the repo seed inside
``app_registry`` (one-shot migration), and any other R2 error raises, so the
matrix is never silently built from stale data.
"""

import json
import logging
import os
import time

from common import app_registry
from common.utils import write_github_output


LOG = logging.getLogger(__name__)

# Only the fields a sync matrix job actually consumes (keeps the matrix small and
# avoids carrying registry-only fields like status into the job). `features` is the
# app description fed into the reply-generation + judge prompts.
_MATRIX_FIELDS = ("appcode", "appname", "infisical_slug", "type", "autoreply", "features")

# A dashboard-triggered baseline sync for a just-added app may start BEFORE the
# app-registry workflow has finished writing apps.json, so a manual single-app
# resolve polls briefly for the appcode to appear (~60s) before giving up.
_POLL_ATTEMPTS = 7
_POLL_DELAY_SECONDS = 10


def _resolve_single(appcode: str) -> dict | None:
    for attempt in range(1, _POLL_ATTEMPTS + 1):
        app = app_registry.find_app(appcode)
        if app is not None:
            return app
        if attempt < _POLL_ATTEMPTS:
            LOG.info("App %r not in the registry yet; waiting for it (attempt %d/%d)", appcode, attempt, _POLL_ATTEMPTS)
            time.sleep(_POLL_DELAY_SECONDS)
    return None


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    manual = os.environ.get("MANUAL_APP_CODE", "").strip()
    if manual:
        app = _resolve_single(manual)
        if app is None:
            LOG.error("No app in the registry has appcode %r (after polling)", manual)
            return 1
        apps = [app]
    else:
        apps = app_registry.active_apps()
    matrix = [{k: a.get(k, "") for k in _MATRIX_FIELDS} for a in apps]
    LOG.info("Resolved %d app(s) for the matrix", len(matrix))
    write_github_output({"apps": json.dumps(matrix)})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
