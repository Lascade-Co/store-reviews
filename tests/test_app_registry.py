import unittest
from unittest.mock import patch

from common import app_registry


class FakeStore:
    """A stand-in for the R2 apps.json: load_apps returns its list + etag; _put
    records the written list."""

    def __init__(self, apps=None, etag="etag-1"):
        self.apps = apps or []
        self.etag = etag
        self.writes = []

    def load(self):
        return [dict(a) for a in self.apps], self.etag

    def put(self, apps, etag):
        self.writes.append((apps, etag))
        self.apps = apps


def _with(store):
    return patch.multiple(app_registry, load_apps=store.load, _put=store.put)


class ValidateFieldsTests(unittest.TestCase):
    def good(self, **over):
        base = {"appcode": "demo", "appname": "Demo", "infisical_slug": "demo-proj", "type": "flight", "autoreply": False}
        base.update(over)
        return base

    def test_valid_record_is_normalized(self):
        rec = app_registry.validate_fields(self.good(features="  A flight deals app. ", autoreply="true"))
        self.assertEqual(rec["appcode"], "demo")
        self.assertEqual(rec["features"], "A flight deals app.")  # trimmed summary string
        self.assertTrue(rec["autoreply"])  # string "true" coerced
        self.assertEqual(rec["status"], "active")

    def test_control_chars_rejected_in_appname_type_and_features(self):
        # appname/type/features are echoed into GITHUB_OUTPUT — a line break could
        # inject an extra output line, so the gate must reject it on every field.
        with self.assertRaises(ValueError):
            app_registry.validate_fields(self.good(appname="Acme\ninfisical_slug=evil"))
        with self.assertRaises(ValueError):
            app_registry.validate_fields(self.good(type="fli\nght"))
        with self.assertRaises(ValueError):
            app_registry.validate_fields(self.good(features="Flight deals\ninfisical_slug=evil"))

    def test_slug_charset_enforced_but_accepts_real_infisical_slugs(self):
        # The gate rejects anything outside [A-Za-z0-9_-]{1,128} (the slug is piped
        # into GITHUB_OUTPUT and a third-party `with: project-slug`), yet must never
        # reject a real Infisical slug (lowercase/digits/-/_, ≤64).
        for bad in ("my slug", "proj.v2", "flight/prod", "", "a" * 129):
            with self.assertRaises(ValueError):
                app_registry.validate_fields(self.good(infisical_slug=bad))
        for ok in ("flight-prod", "flight_prod", "app123", "a"):
            self.assertEqual(
                app_registry.validate_fields(self.good(infisical_slug=ok))["infisical_slug"], ok
            )

    def test_bad_appcode_rejected(self):
        for bad in ("", "has space", "slash/x", "a" * 65):
            with self.assertRaises(ValueError):
                app_registry.validate_fields(self.good(appcode=bad))

    def test_missing_name_or_slug_rejected(self):
        with self.assertRaises(ValueError):
            app_registry.validate_fields(self.good(appname="  "))
        with self.assertRaises(ValueError):
            app_registry.validate_fields(self.good(infisical_slug=""))

    def test_type_is_trimmed_and_lowercased_and_free_form(self):
        # No fixed enum — any category is allowed so new app types can be added
        # later; it is just normalized to trimmed lowercase.
        self.assertEqual(app_registry.validate_fields(self.good(type="  Flight "))["type"], "flight")
        self.assertEqual(app_registry.validate_fields(self.good(type="Insurance"))["type"], "insurance")
        self.assertEqual(app_registry.validate_fields(self.good(type=""))["type"], "")

    def test_features_summary_kept_as_string(self):
        rec = app_registry.validate_fields(self.good(features="Compares airline prices, price alerts, booking."))
        self.assertEqual(rec["features"], "Compares airline prices, price alerts, booking.")

    def test_long_summary_rejected(self):
        with self.assertRaises(ValueError):
            app_registry.validate_fields(self.good(features="x" * 1001))


class MutationTests(unittest.TestCase):
    def test_upsert_adds_new_app(self):
        store = FakeStore([])
        with _with(store):
            app_registry.upsert_app({"appcode": "demo", "appname": "Demo", "infisical_slug": "s", "type": "car"})
        self.assertEqual([a["appcode"] for a in store.apps], ["demo"])
        self.assertEqual(store.apps[0]["type"], "car")
        self.assertEqual(store.apps[0]["status"], "active")
        self.assertIn("created_at", store.apps[0])

    def test_upsert_edits_existing_and_keeps_created_at(self):
        store = FakeStore([
            {"appcode": "demo", "appname": "Old", "infisical_slug": "s", "type": "flight", "autoreply": False,
             "features": [], "status": "active", "created_at": "2020-01-01T00:00:00+00:00", "updated_at": "x"},
        ])
        with _with(store):
            app_registry.upsert_app({"appcode": "demo", "appname": "New", "infisical_slug": "s2", "type": "hotel", "autoreply": True})
        self.assertEqual(len(store.apps), 1)  # edited in place, not duplicated
        self.assertEqual(store.apps[0]["appname"], "New")
        self.assertEqual(store.apps[0]["infisical_slug"], "s2")
        self.assertTrue(store.apps[0]["autoreply"])
        self.assertEqual(store.apps[0]["created_at"], "2020-01-01T00:00:00+00:00")  # preserved

    def test_upsert_edit_preserves_status(self):
        # Editing a paused app (the form sends no status) must NOT re-activate it.
        store = FakeStore([
            {"appcode": "demo", "appname": "Old", "infisical_slug": "s", "type": "flight",
             "autoreply": False, "features": "", "status": "paused", "created_at": "2020-01-01T00:00:00+00:00"},
        ])
        with _with(store):
            app_registry.upsert_app({"appcode": "demo", "appname": "New", "infisical_slug": "s", "type": "flight"})
        self.assertEqual(store.apps[0]["appname"], "New")
        self.assertEqual(store.apps[0]["status"], "paused")  # preserved, not reset to active

    def test_set_status_pauses(self):
        store = FakeStore([{"appcode": "demo", "appname": "D", "infisical_slug": "s", "type": "flight",
                            "autoreply": False, "features": [], "status": "active"}])
        with _with(store):
            app_registry.set_status("demo", "paused")
        self.assertEqual(store.apps[0]["status"], "paused")

    def test_set_status_unknown_app_raises(self):
        store = FakeStore([])
        with _with(store), self.assertRaises(ValueError):
            app_registry.set_status("ghost", "paused")

    def test_remove_app(self):
        store = FakeStore([
            {"appcode": "a", "appname": "A", "infisical_slug": "s", "type": "flight", "autoreply": False, "features": [], "status": "active"},
            {"appcode": "b", "appname": "B", "infisical_slug": "s", "type": "flight", "autoreply": False, "features": [], "status": "active"},
        ])
        with _with(store):
            app_registry.remove_app("a")
        self.assertEqual([a["appcode"] for a in store.apps], ["b"])

    def test_active_apps_excludes_paused(self):
        store = FakeStore([
            {"appcode": "a", "appname": "A", "infisical_slug": "s", "type": "flight", "autoreply": False, "features": [], "status": "active"},
            {"appcode": "b", "appname": "B", "infisical_slug": "s", "type": "flight", "autoreply": False, "features": [], "status": "paused"},
        ])
        with patch.object(app_registry, "load_apps", store.load):
            self.assertEqual([a["appcode"] for a in app_registry.active_apps()], ["a"])


class LoadAppsConflictTests(unittest.TestCase):
    def test_mutate_retries_on_precondition_and_reapplies(self):
        # First put is rejected (another writer won); mutate must reload and
        # re-apply the same change onto the fresh list, then succeed.
        store = FakeStore([])
        calls = {"n": 0}

        def flaky_put(apps, etag):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            store.apps = apps

        with patch.object(app_registry, "load_apps", store.load), patch.object(
            app_registry, "_put", flaky_put
        ), patch.object(app_registry, "_is_precondition_failed", return_value=True), patch.object(
            app_registry, "_is_missing", return_value=False
        ), patch.object(app_registry.time, "sleep"):  # skip the real backoff delay
            app_registry.upsert_app({"appcode": "demo", "appname": "D", "infisical_slug": "s", "type": "flight"})

        self.assertEqual(calls["n"], 2)  # retried once
        self.assertEqual([a["appcode"] for a in store.apps], ["demo"])


if __name__ == "__main__":
    unittest.main()
