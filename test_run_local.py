import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import run_local


class LocalSetupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.patch = patch.object(run_local, "BASE_DIR", self.base)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.output = contextlib.redirect_stdout(io.StringIO())
        self.output.__enter__()
        self.addCleanup(self.output.__exit__, None, None, None)
        self.key = {"type": "service_account", "client_email": "stats@example.test",
                    "private_key": "test-key"}

    def test_first_setup_imports_key_with_spaces_and_preserves_secrets(self):
        source = self.base / "downloaded key.json"
        source.write_text(json.dumps(self.key))
        env = self.base / ".env"
        env.write_text('CT_COOKIE="existing=private"\n')
        stats = SimpleNamespace(SHEET_ID="", SERVICE_ACCOUNT_FILE="service_account.json")
        with patch("builtins.input", side_effect=[
            "https://docs.google.com/spreadsheets/d/sheet-123/edit", f'"{source}"', ""
        ]):
            run_local.configure(stats)
        self.assertEqual(stats.SHEET_ID, "sheet-123")
        self.assertEqual(json.loads((self.base / "service_account.json").read_text()), self.key)
        self.assertIn('CT_COOKIE="existing=private"', env.read_text())
        self.assertIn('SHEET_ID="sheet-123"', env.read_text())
        self.assertNotIn("test-key", env.read_text())

    def test_existing_setup_needs_no_configuration_prompts(self):
        (self.base / "service_account.json").write_text(json.dumps(self.key))
        stats = SimpleNamespace(SHEET_ID="sheet-123", SERVICE_ACCOUNT_FILE="service_account.json")
        with patch("builtins.input", side_effect=AssertionError("Unexpected setup prompt")):
            run_local.configure(stats)
        self.assertFalse((self.base / ".env").exists())

    def test_invalid_key_does_not_replace_existing_file(self):
        destination = self.base / "service_account.json"
        destination.write_text("invalid existing key")
        invalid = self.base / "wrong.json"
        invalid.write_text('{"type":"unrelated"}')
        valid = self.base / "right.json"
        valid.write_text(json.dumps(self.key))
        stats = SimpleNamespace(SHEET_ID="sheet-123", SERVICE_ACCOUNT_FILE="service_account.json")
        with patch("builtins.input", side_effect=[str(invalid), str(valid), ""]):
            run_local.configure(stats)
        self.assertEqual(json.loads(destination.read_text()), self.key)
        self.assertEqual(invalid.read_text(), '{"type":"unrelated"}')

    def test_browser_install_failure_stops_before_setup_or_sync(self):
        with (
            patch("builtins.input", return_value=""),
            patch.object(run_local.os, "chdir"),
            patch.object(run_local.subprocess, "run",
                         side_effect=subprocess.CalledProcessError(1, "playwright")),
            patch.dict("sys.modules", {"clevertap_stats": SimpleNamespace(CT_AUTH_MODE="browser")}),
            patch.object(run_local, "configure",
                         side_effect=AssertionError("Must not configure after installation failure")),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            run_local.main()
        self.assertFalse((self.base / ".env").exists())

    def test_quit_does_not_install_or_change_settings(self):
        with (
            patch("builtins.input", return_value="q"),
            patch.object(run_local.os, "chdir"),
            patch.object(run_local.subprocess, "run",
                         side_effect=AssertionError("Quit must not install a browser")),
        ):
            self.assertEqual(run_local.main(), 0)
        self.assertFalse((self.base / ".env").exists())

    def test_settings_update_does_not_remove_other_configuration(self):
        env = self.base / ".env"
        env.write_text('# Keep this\nSHEET_ID="old"\nCT_CSRF_TOKEN="private"\n')
        run_local.save_settings({"SHEET_ID": "new"})
        self.assertEqual(env.read_text(), '# Keep this\nSHEET_ID="new"\nCT_CSRF_TOKEN="private"\n')


if __name__ == "__main__":
    unittest.main()
