"""Resolve one app's fields from the R2 registry for a dispatched workflow
(reply / feed), emitting them to ``GITHUB_OUTPUT`` (replaces the jq-on-apps.json
resolve step).

Reads ``APP_CODE``; emits ``infisical_slug``, ``appname`` and ``type``. With
``ALLOW_MISSING=true`` (the corpus ``edit`` path, whose payload carries its own
type), a missing app emits an empty ``type`` and succeeds instead of failing —
so a corpus row whose app was purged is still editable. Otherwise a missing app
fails the step.
"""

import logging
import os

from common import app_registry
from common.utils import env_flag, write_github_output


LOG = logging.getLogger(__name__)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    app_code = os.environ.get("APP_CODE", "").strip()
    app = app_registry.find_app(app_code)
    if app is None:
        if env_flag("ALLOW_MISSING"):
            LOG.warning("App %r not in the registry; proceeding (edit carries its own type).", app_code)
            write_github_output({"type": ""})
            return 0
        LOG.error("No app in the registry has appcode %r", app_code)
        return 1
    # Log the non-sensitive resolution (appcode + type); infisical_slug goes to
    # GITHUB_OUTPUT (sealed), never to the log.
    LOG.info("Resolved app %s (type=%s)", app_code, app.get("type") or "(none)")
    write_github_output({"infisical_slug": app["infisical_slug"], "appname": app["appname"], "type": app.get("type", "")})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
