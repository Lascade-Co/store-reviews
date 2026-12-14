"""The app registry: the list of connected apps, persisted on R2.

Source of truth for which apps the sync processes. Moved out of the repo's
``apps.json`` so apps can be added / edited / paused / purged from the dashboard
(via a token-gated workflow) without a commit — the same "state on R2, no
push-to-main" direction the review state took. The repo ``apps.json`` remains
only as the initial **seed / fallback**, used until the R2 object exists.

R2 object: ``{R2_DATA_PREFIX}/apps.json``::

    {"apps": [ {appcode, appname, infisical_slug, type, autoreply,
                features, status, created_at, updated_at} ],
     "updated_at": "…"}

Writes are optimistic-locked (ETag conditional put) exactly like
``state_manager``: ``load_apps`` returns the ETag, ``mutate`` conditional-puts,
and a 412 re-reads and re-applies the mutation. A mutation is a pure function
over the apps list, so a concurrent edit is never lost — the loser re-applies its
one change onto the winner's list.

``appcode`` is **immutable**: it names the app's R2 files, dashboard URL and
state folder, so an upsert matches an existing app BY appcode and can change
everything except the appcode itself (to rename, create a new app and purge the
old one). ``status`` is ``active`` (synced) or ``paused`` (kept, not synced);
purge removes the app and deletes its data (see ``app_registry_action``).
"""

import json
import logging
import random
import re
import time

from common import publish
from common.state_manager import _is_missing, _is_precondition_failed, now_iso


LOG = logging.getLogger(__name__)

APPS_FILENAME = "apps.json"
# Registry ops now run as independent parallel workflow runs (no concurrency
# group), so several may contend on apps.json at once. The ETag reload-and-retry
# serializes them; a generous attempt cap + jittered backoff keeps a burst from
# livelocking on the ETag.
_MAX_SAVE_ATTEMPTS = 10

VALID_STATUSES = {"active", "paused"}
_APPCODE_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
# appname/type are echoed into GITHUB_OUTPUT (key=value lines) by resolve_app, so
# a line break in them could inject a second output line (e.g. override the
# infisical_slug the reply job fetches). Reject control chars at the gate.
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
# `features` is a short free-text summary of the app and what it does.
_MAX_SUMMARY_LEN = 1000


# --------------------------------------------------------------------------- #
# R2 wiring (reuse publish's client + the state_manager error predicates)
# --------------------------------------------------------------------------- #
def _apps_key() -> str:
    prefix = publish._require_env("R2_DATA_PREFIX").strip("/")
    return f"{prefix}/{APPS_FILENAME}"


def _repo_seed() -> list[dict]:
    """The repo's apps.json as the one-time seed / fallback (empty when absent)."""
    try:
        with open(APPS_FILENAME, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError) as exc:
        LOG.warning("Could not read repo %s seed: %s", APPS_FILENAME, exc)
        return []
    apps = data.get("apps") if isinstance(data, dict) else None
    return [a for a in apps or [] if isinstance(a, dict) and a.get("appcode")]


# --------------------------------------------------------------------------- #
# Normalization / validation
# --------------------------------------------------------------------------- #
def _normalize(app: dict) -> dict:
    """Fill defaults for fields added after the seed (status/features/timestamps)."""
    now = now_iso()
    features = app.get("features")
    if isinstance(features, list):  # tolerate an older list-shaped value
        features = ", ".join(str(f).strip() for f in features if str(f).strip())
    features = str(features or "").strip()
    status = app.get("status")
    if status not in VALID_STATUSES:
        status = "active"
    return {
        "appcode": str(app.get("appcode", "")).strip(),
        "appname": str(app.get("appname") or app.get("appcode") or "").strip(),
        "infisical_slug": str(app.get("infisical_slug", "")).strip(),
        "type": str(app.get("type", "")).strip().lower(),
        "autoreply": bool(app.get("autoreply", False)),
        "features": features,
        "status": status,
        "created_at": str(app.get("created_at") or now),
        "updated_at": str(app.get("updated_at") or now),
    }


def validate_fields(fields: dict) -> dict:
    """Validate a dashboard-submitted app and return the cleaned record.

    Raises ``ValueError`` (the workflow turns it into a failed run the dashboard
    can see) on anything that would clobber data or produce a broken app. This is
    the trusted gate — the client form is only a convenience.
    """
    if not isinstance(fields, dict):
        raise ValueError("app must be a JSON object")
    appcode = str(fields.get("appcode", "")).strip()
    if not _APPCODE_RE.match(appcode):
        raise ValueError("appcode must be 1–64 chars of letters, digits or underscore (it names R2 paths)")
    appname = str(fields.get("appname", "")).strip()
    if not appname:
        raise ValueError("appname is required")
    if _CONTROL_RE.search(appname):
        raise ValueError("appname must not contain line breaks or control characters")
    slug = str(fields.get("infisical_slug", "")).strip()
    if not _SLUG_RE.match(slug):
        raise ValueError("infisical_slug is required (letters, digits, '-' or '_')")
    # Free-form category, normalized to trimmed lowercase. No fixed enum, so new
    # app types can be added later; retrieval just filters on whatever is stored.
    type_ = str(fields.get("type", "")).strip().lower()
    if _CONTROL_RE.search(type_):
        raise ValueError("type must not contain line breaks or control characters")
    autoreply = fields.get("autoreply", False)
    if isinstance(autoreply, str):
        autoreply = autoreply.strip().lower() in {"true", "1", "yes", "on"}
    # A short free-text summary of the app and its features.
    features_in = fields.get("features", "")
    if isinstance(features_in, list):  # tolerate an older list-shaped payload
        features_in = ", ".join(str(f).strip() for f in features_in if str(f).strip())
    features = str(features_in or "").strip()
    if _CONTROL_RE.search(features):
        raise ValueError("the summary must not contain line breaks or control characters")
    if len(features) > _MAX_SUMMARY_LEN:
        raise ValueError(f"the summary must be ≤ {_MAX_SUMMARY_LEN} characters")
    status = str(fields.get("status", "active")).strip().lower() or "active"
    if status not in VALID_STATUSES:
        raise ValueError(f"status must be active or paused, got {status!r}")
    return {
        "appcode": appcode,
        "appname": appname,
        "infisical_slug": slug,
        "type": type_,
        "autoreply": bool(autoreply),
        "features": features,
        "status": status,
    }


# --------------------------------------------------------------------------- #
# Load / save (R2, ETag optimistic lock)
# --------------------------------------------------------------------------- #
def load_apps() -> tuple[list[dict], str | None]:
    """Return ``(apps, etag)``. A missing R2 object falls back to the repo seed
    with ``etag=None`` (the first write then creates the R2 object, migrating the
    seed in one shot). Any other R2 error is raised, so a transient failure never
    silently runs a stale list."""
    key = _apps_key()
    client = publish._r2_client()
    try:
        response = client.get_object(Bucket=publish._require_env("R2_BUCKET"), Key=key)
    except Exception as exc:
        if _is_missing(exc):
            LOG.info("No R2 %s yet; seeding from the repo file (%d app(s))", key, len(_repo_seed()))
            return [_normalize(a) for a in _repo_seed()], None
        raise
    body = response["Body"].read().decode("utf-8")
    data = json.loads(body)
    apps = data.get("apps") if isinstance(data, dict) else None
    if not isinstance(apps, list):
        raise RuntimeError(f"R2 {key} has no 'apps' list")
    return [_normalize(a) for a in apps if isinstance(a, dict) and a.get("appcode")], response.get("ETag")


def _put(apps: list[dict], etag: str | None):
    client = publish._r2_client()
    body = (json.dumps({"apps": apps, "updated_at": now_iso()}, ensure_ascii=False, indent=2)).encode("utf-8")
    cond = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
    return client.put_object(
        Bucket=publish._require_env("R2_BUCKET"),
        Key=_apps_key(),
        Body=body,
        ContentType="application/json; charset=utf-8",
        CacheControl="no-cache",
        **cond,
    )


def mutate(mutation) -> list[dict]:
    """Load the apps, apply ``mutation(apps) -> new_apps`` (a pure function), and
    conditional-put. On a concurrent-write conflict, re-read and re-apply the same
    mutation, so the loser's change is never lost. Returns the written list."""
    for attempt in range(1, _MAX_SAVE_ATTEMPTS + 1):
        apps, etag = load_apps()
        new_apps = mutation([dict(a) for a in apps])
        try:
            _put(new_apps, etag)
            return new_apps
        except Exception as exc:
            if not (_is_precondition_failed(exc) or (_is_missing(exc) and etag)):
                raise
            LOG.info("apps.json changed under us; reloading and retrying (attempt %d/%d)", attempt, _MAX_SAVE_ATTEMPTS)
            # Jittered backoff so a burst of parallel writers each wait a slightly
            # different amount and serialize instead of colliding every retry.
            if attempt < _MAX_SAVE_ATTEMPTS:
                time.sleep(random.uniform(0.1, 0.4) * attempt)
    raise RuntimeError(f"Could not persist {APPS_FILENAME} after {_MAX_SAVE_ATTEMPTS} attempts")


# --------------------------------------------------------------------------- #
# Reader helpers (used by the matrix / index / reply resolve)
# --------------------------------------------------------------------------- #
def all_apps() -> list[dict]:
    """Every registered app (active + paused)."""
    return load_apps()[0]


def active_apps() -> list[dict]:
    """Only apps the sync should process (``status == 'active'``)."""
    return [a for a in all_apps() if a.get("status") == "active"]


def find_app(app_code: str) -> dict | None:
    for app in all_apps():
        if app.get("appcode") == app_code:
            return app
    return None


# --------------------------------------------------------------------------- #
# Mutations (used by the registry workflow)
# --------------------------------------------------------------------------- #
def upsert_app(fields: dict) -> dict:
    """Add a new app or edit an existing one (matched by appcode). appcode is
    immutable; created_at is preserved on edit. Returns the written record."""
    clean = validate_fields(fields)

    def _apply(apps: list[dict]) -> list[dict]:
        existing = next((a for a in apps if a.get("appcode") == clean["appcode"]), None)
        now = now_iso()
        record = dict(clean)
        if existing:
            record["created_at"] = existing.get("created_at") or now
            # status is owned by pause/activate, NOT by edit: the edit form never
            # sends a status, so preserve the existing one (editing a paused app
            # must not silently re-activate it).
            record["status"] = existing.get("status") or record["status"]
            record["updated_at"] = now
            return [record if a.get("appcode") == clean["appcode"] else a for a in apps]
        record["created_at"] = now
        record["updated_at"] = now
        return apps + [record]

    written = mutate(_apply)
    return next(a for a in written if a.get("appcode") == clean["appcode"])


def set_status(app_code: str, status: str) -> None:
    """Pause or re-activate an app (keeps all data; a paused app is not synced)."""
    if status not in VALID_STATUSES:
        raise ValueError(f"status must be active or paused, got {status!r}")

    def _apply(apps: list[dict]) -> list[dict]:
        if not any(a.get("appcode") == app_code for a in apps):
            raise ValueError(f"no app with appcode {app_code!r}")
        out = []
        for a in apps:
            if a.get("appcode") == app_code:
                a = {**a, "status": status, "updated_at": now_iso()}
            out.append(a)
        return out

    mutate(_apply)


def remove_app(app_code: str) -> None:
    """Remove an app from the registry entirely (used by purge, after its data is
    deleted). Idempotent: a missing appcode is a no-op."""

    def _apply(apps: list[dict]) -> list[dict]:
        return [a for a in apps if a.get("appcode") != app_code]

    mutate(_apply)
