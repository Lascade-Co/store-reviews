import json
import os
import tempfile
import unittest
from unittest.mock import patch

import app_registry_action
import resolve_app
import resolve_matrix
from common.utils import write_github_output


class RouterTests(unittest.TestCase):
    def test_upsert_valid(self):
        with patch.object(
            app_registry_action.app_registry,
            "upsert_app",
            return_value={"appcode": "demo", "appname": "Demo", "status": "active"},
        ) as up:
            rc = app_registry_action.run_upsert('{"appcode":"demo","appname":"Demo","infisical_slug":"s","type":"flight"}')
        self.assertEqual(rc, 0)
        up.assert_called_once()

    def test_upsert_bad_json_returns_1(self):
        self.assertEqual(app_registry_action.run_upsert("not json"), 1)

    def test_upsert_empty_payload_returns_1(self):
        self.assertEqual(app_registry_action.run_upsert("  "), 1)

    def test_upsert_validation_error_returns_1(self):
        with patch.object(app_registry_action.app_registry, "upsert_app", side_effect=ValueError("bad")):
            self.assertEqual(app_registry_action.run_upsert('{"appcode":"x"}'), 1)

    def test_status(self):
        with patch.object(app_registry_action.app_registry, "set_status") as ss:
            self.assertEqual(app_registry_action.run_status("demo", "paused"), 0)
        ss.assert_called_once_with("demo", "paused")

    def test_status_requires_appcode(self):
        self.assertEqual(app_registry_action.run_status("", "paused"), 1)

    def test_delete_removes_registry_and_data_not_corpus(self):
        with patch.dict(os.environ, {"R2_DATA_PREFIX": "pfx"}), patch.object(
            app_registry_action.app_registry, "remove_app"
        ) as rm, patch.object(app_registry_action, "_delete_keys") as dk:
            rc = app_registry_action.run_delete("demo")
        self.assertEqual(rc, 0)
        rm.assert_called_once_with("demo")
        keys = dk.call_args.args[0]
        self.assertIn("pfx/demo.json", keys)  # dashboard data file
        self.assertIn("pfx/runs/demo.json", keys)  # per-run summary
        self.assertIn("pfx/state/demo/appstore.json", keys)  # state
        self.assertIn("pfx/state/demo/playstore.json", keys)
        # The corpus/vector DB keys are NOT in the delete set.
        self.assertFalse(any("corpus" in k or "lancedb" in k for k in keys))

    def test_main_rejects_unknown_action(self):
        with patch.dict(os.environ, {"REGISTRY_ACTION": "nope"}):
            self.assertEqual(app_registry_action.main(), 2)

    def test_main_refreshes_index_after_success(self):
        with patch.object(app_registry_action, "run_delete", return_value=0) as rd, patch.object(
            app_registry_action, "_refresh_index"
        ) as refresh, patch.dict(os.environ, {"REGISTRY_ACTION": "delete", "APP_CODE": "demo"}):
            self.assertEqual(app_registry_action.main(), 0)
        rd.assert_called_once()
        refresh.assert_called_once()  # index.json rebuilt so the home rail updates

    def test_main_skips_index_refresh_on_failure(self):
        with patch.object(app_registry_action, "run_delete", return_value=1), patch.object(
            app_registry_action, "_refresh_index"
        ) as refresh, patch.dict(os.environ, {"REGISTRY_ACTION": "delete", "APP_CODE": "demo"}):
            self.assertEqual(app_registry_action.main(), 1)
        refresh.assert_not_called()


def _run_capturing_output(fn, env):
    """Run a resolver with GITHUB_OUTPUT pointed at a temp file; return its lines."""
    fd, path = tempfile.mkstemp()
    os.close(fd)
    try:
        with patch.dict(os.environ, {**env, "GITHUB_OUTPUT": path}):
            rc = fn()
        with open(path, encoding="utf-8") as handle:
            return rc, handle.read()
    finally:
        os.unlink(path)


APP = {"appcode": "demo", "appname": "Demo", "infisical_slug": "demo-proj", "type": "flight", "autoreply": False}


class ResolveMatrixTests(unittest.TestCase):
    def test_emits_active_apps(self):
        with patch.object(resolve_matrix.app_registry, "active_apps", return_value=[APP, {**APP, "appcode": "two"}]):
            rc, out = _run_capturing_output(resolve_matrix.main, {})
        self.assertEqual(rc, 0)
        line = next(x for x in out.splitlines() if x.startswith("apps="))
        apps = json.loads(line[len("apps="):])
        self.assertEqual([a["appcode"] for a in apps], ["demo", "two"])
        self.assertEqual(set(apps[0]), {"appcode", "appname", "infisical_slug", "type", "autoreply", "features"})

    def test_manual_single_app(self):
        with patch.object(resolve_matrix.app_registry, "find_app", return_value=APP):
            rc, out = _run_capturing_output(resolve_matrix.main, {"MANUAL_APP_CODE": "demo"})
        self.assertEqual(rc, 0)
        self.assertIn('"appcode": "demo"', out)

    def test_manual_missing_app_fails(self):
        # Polls (then fails) when the app never appears — patch sleep so it's instant.
        with patch.object(resolve_matrix.app_registry, "find_app", return_value=None), patch.object(
            resolve_matrix.time, "sleep"
        ):
            rc, _ = _run_capturing_output(resolve_matrix.main, {"MANUAL_APP_CODE": "ghost"})
        self.assertEqual(rc, 1)

    def test_manual_resolves_after_polling(self):
        # Appears on the 2nd poll (dashboard triggered before apps.json was written).
        calls = {"n": 0}

        def flaky_find(_code):
            calls["n"] += 1
            return APP if calls["n"] >= 2 else None

        with patch.object(resolve_matrix.app_registry, "find_app", side_effect=flaky_find), patch.object(
            resolve_matrix.time, "sleep"
        ):
            rc, out = _run_capturing_output(resolve_matrix.main, {"MANUAL_APP_CODE": "demo"})
        self.assertEqual(rc, 0)
        self.assertIn('"appcode": "demo"', out)


class ResolveAppTests(unittest.TestCase):
    def test_emits_fields(self):
        with patch.object(resolve_app.app_registry, "find_app", return_value=APP):
            rc, out = _run_capturing_output(resolve_app.main, {"APP_CODE": "demo"})
        self.assertEqual(rc, 0)
        self.assertIn("infisical_slug=demo-proj", out)
        self.assertIn("type=flight", out)

    def test_missing_app_fails_without_allow(self):
        with patch.object(resolve_app.app_registry, "find_app", return_value=None):
            rc, _ = _run_capturing_output(resolve_app.main, {"APP_CODE": "ghost"})
        self.assertEqual(rc, 1)

    def test_missing_app_tolerated_with_allow_missing(self):
        with patch.object(resolve_app.app_registry, "find_app", return_value=None):
            rc, out = _run_capturing_output(resolve_app.main, {"APP_CODE": "ghost", "ALLOW_MISSING": "true"})
        self.assertEqual(rc, 0)
        self.assertIn("type=", out)


class GithubOutputTests(unittest.TestCase):
    def test_rejects_newline_value(self):
        fd, path = tempfile.mkstemp()
        os.close(fd)
        try:
            with patch.dict(os.environ, {"GITHUB_OUTPUT": path}), self.assertRaises(ValueError):
                write_github_output({"appname": "Acme\ninfisical_slug=evil"})
        finally:
            os.unlink(path)

    def test_writes_normal_value(self):
        fd, path = tempfile.mkstemp()
        os.close(fd)
        try:
            with patch.dict(os.environ, {"GITHUB_OUTPUT": path}):
                write_github_output({"k": "v"})
            with open(path, encoding="utf-8") as handle:
                self.assertIn("k=v", handle.read())
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
