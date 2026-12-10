"""Offline regressions for asynchronous dashboard authentication."""
import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import clevertap_stats as stats


class SessionRefreshTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env_file = Path(self.temp.name) / ".env"
        self.base_url = "https://in1.dashboard.clevertap.com/test-account"
        self.dashboard = self.base_url + "/"
        self.sso = "https://sso.clevertap.com/login"
        self.cookies = [
            {"name": "session", "value": "test-session", "domain": ".clevertap.com"},
            {"name": "csrf", "value": "test-csrf", "domain": ".clevertap.com"},
        ]
        self.page = MagicMock()
        self.page.url = self.dashboard
        self.page.title.return_value = "CleverTap"
        self.page.evaluate.return_value = "test-browser-agent"
        self.context = MagicMock()
        self.context.pages = [self.page]
        self.current_cookies = []
        self.context.cookies.side_effect = lambda *args: self.current_cookies
        self.playwright = MagicMock()
        self.playwright.chromium.launch_persistent_context.return_value = self.context
        locator = MagicMock()
        locator.first = locator
        locator.is_visible.return_value = False
        locator.inner_text.return_value = ""
        self.page.locator.return_value = locator
        self.events = []
        self.page.wait_for_timeout.side_effect = self.advance
        self.log = io.StringIO()
        patches = [
            patch.dict(os.environ, {"CI": "true", "CLEVERTAP_PASSWORD": "test-password"}, clear=True),
            patch.dict("sys.modules", {"playwright.sync_api": MagicMock()}),
            patch.multiple(stats, BASE_DIR=Path(self.temp.name), ENV_FILE=self.env_file,
                           CT_BASE_URL=self.base_url, CT_COOKIE="", CT_CSRF_TOKEN="",
                           CT_USER_AGENT="previous-browser-agent",
                           CT_AUTH_MODE="browser", USE_OFFICIAL_API=False,
                           playwright_instance=self.playwright, context_instance=None,
                           page_instance=None, HEADED_MODE=True, SKIP_LOGOUT_MODE=True,
                           MANUAL_MODE=False),
            patch.object(stats, "init_requests_session"),
            patch.object(stats.requests, "post"),
            contextlib.redirect_stdout(self.log),
        ]
        for item in patches:
            item.__enter__()
            self.addCleanup(item.__exit__, None, None, None)
        self.probe = stats.requests.post
        self.probe.return_value.status_code = 200
        self.probe.return_value.json.return_value = {"All": {}}

    def advance(self, milliseconds):
        if not self.events:
            return
        url, cookies, header = self.events.pop(0)
        self.page.url = url
        self.current_cookies = cookies
        if header:
            handler = self.page.on.call_args.args[1]
            handler(MagicMock(headers={"x-clevertap-csrf-token": header}))

    def refresh(self):
        stats.refresh_clevertap_session(headed=True, skip_logout=True)

    def assert_saved(self):
        self.assertEqual(stats.CT_CSRF_TOKEN, "test-csrf")
        self.assertIn("session=test-session", stats.CT_COOKIE)
        self.assertIn('CT_CSRF_TOKEN="test-csrf"', self.env_file.read_text())
        self.assertEqual(stats.CT_USER_AGENT, "test-browser-agent")
        self.assertIn('CT_USER_AGENT="test-browser-agent"', self.env_file.read_text())
        stats.init_requests_session.assert_called_once()

    def test_delayed_sso_then_dashboard_shell_then_cookies(self):
        self.events = [(self.dashboard, [], None)] * 4 + [
            (self.sso, [], None),
            (self.dashboard, [], None),
            (self.dashboard, self.cookies, None),
        ]
        self.refresh()
        self.assert_saved()
        self.assertIn("Starting automated login", self.log.getvalue())
        self.assertEqual(self.events, [])

    def test_existing_session_waits_for_csrf(self):
        self.events = [(self.dashboard, self.cookies[:1], None)] * 4 + [
            (self.dashboard, self.cookies, None)
        ]
        self.refresh()
        self.assert_saved()
        self.assertNotIn("Starting automated login", self.log.getvalue())

    def test_request_header_fallback_with_session_cookie(self):
        self.events = [(self.dashboard, self.cookies[:1], "test-csrf")]
        self.refresh()
        self.assert_saved()
        self.assertNotIn("test-csrf", self.log.getvalue())

    def test_header_without_session_cookies_is_not_authenticated(self):
        self.events = [(self.dashboard, [], "test-csrf")]
        with self.assertRaisesRegex(stats.CleverTapAuthError, "No authenticated session"):
            self.refresh()
        self.assertFalse(self.env_file.exists())
        stats.init_requests_session.assert_not_called()

    def test_dashboard_shell_without_redirect_times_out(self):
        with self.assertRaisesRegex(stats.CleverTapAuthError, "within 30 seconds"):
            self.refresh()
        self.assertEqual(self.page.wait_for_timeout.call_count, 30)
        self.assertFalse(self.env_file.exists())

    def test_delayed_sso_reports_missing_password(self):
        self.events = [(self.dashboard, [], None)] * 4 + [(self.sso, [], None)]
        with (
            patch.dict(os.environ, {"CLEVERTAP_PASSWORD": ""}),
            self.assertRaisesRegex(stats.CleverTapAuthError, "PASSWORD is not configured"),
        ):
            self.refresh()

    def test_preflight_refreshes_expired_session(self):
        self.events = [(self.dashboard, [], None)] * 4 + [
            (self.sso, [], None), (self.dashboard, self.cookies, None)
        ]
        with patch.object(stats, "session_client") as client:
            client.post.return_value.status_code = 403
            stats.preflight_session_check("20261208")
        self.assert_saved()

    def test_preflight_failure_reports_manual_recovery(self):
        with patch.object(stats, "session_client") as client:
            client.post.return_value.status_code = 403
            with self.assertRaises(SystemExit) as error:
                stats.preflight_session_check("20261208")
        self.assertEqual(error.exception.code, 1)
        self.assertIn("--headed --manual --skip-logout", self.log.getvalue())
        self.assertFalse(self.env_file.exists())

    def test_cloudflare_challenge_reports_actionable_error(self):
        self.page.title.return_value = "Just a moment..."
        with self.assertRaisesRegex(stats.CleverTapAuthError, "Cloudflare blocked"):
            self.refresh()
        self.assertFalse(self.env_file.exists())
        stats.init_requests_session.assert_not_called()

    def test_headed_run_reuses_valid_saved_session(self):
        with (
            patch.object(stats, "CT_COOKIE", "session=test-session; csrf=test-csrf"),
            patch.object(stats, "CT_CSRF_TOKEN", "test-csrf"),
            patch.object(stats, "validate_config"),
            patch.object(stats, "open_google_sheet"),
            patch.object(stats, "write_daily_tab", return_value=True),
            patch.object(stats, "session_client") as client,
        ):
            client.post.return_value.status_code = 200
            client.post.return_value.json.return_value = {"success": True, "All": {}}
            self.playwright.chromium.launch_persistent_context.side_effect = RuntimeError(
                "Browser login is unavailable"
            )
            stats.run(date_value="2026-12-08", tabs_value="Day0",
                      headed=True, skip_logout=True)
        self.assertIn("Pre-flight: session is valid.", self.log.getvalue())
        self.assertIn("All done!", self.log.getvalue())
        self.assertFalse(self.env_file.exists())

    def test_manual_login_waits_for_user_before_checking_redirect(self):
        self.page.title.return_value = "Just a moment..."
        self.current_cookies = self.cookies

        def complete_login(prompt):
            self.page.title.return_value = "CleverTap"
            return ""

        with (
            patch.object(stats, "is_interactive_session", return_value=True),
            patch("builtins.input", side_effect=complete_login),
        ):
            stats.refresh_clevertap_session(headed=True, skip_logout=True, manual=True)
        self.assert_saved()
        self.assertNotIn("Starting automated login", self.log.getvalue())

    def test_cloudflare_cookies_are_not_accepted_as_login(self):
        self.current_cookies = self.cookies
        self.page.title.return_value = "Just a moment..."
        with self.assertRaisesRegex(stats.CleverTapAuthError, "Cloudflare blocked"):
            self.refresh()
        self.assertFalse(self.env_file.exists())

    def test_manual_login_requires_terminal(self):
        with self.assertRaisesRegex(stats.CleverTapAuthError, "interactive terminal"):
            stats.refresh_clevertap_session(headed=True, skip_logout=True, manual=True)
        self.assertFalse(self.env_file.exists())

    def test_manual_cancel_does_not_save_session(self):
        with (
            patch.object(stats, "is_interactive_session", return_value=True),
            patch("builtins.input", side_effect=EOFError),
            self.assertRaisesRegex(stats.CleverTapAuthError, "stdin is not interactive"),
        ):
            stats.refresh_clevertap_session(headed=True, skip_logout=True, manual=True)
        self.assertFalse(self.env_file.exists())

    def test_same_host_login_page_is_not_a_valid_session(self):
        self.current_cookies = self.cookies
        self.page.title.return_value = "Log in | CleverTap"
        self.page.locator.return_value.is_visible.return_value = True
        with (
            patch.dict(os.environ, {"CLEVERTAP_PASSWORD": ""}),
            self.assertRaisesRegex(stats.CleverTapAuthError, "PASSWORD is not configured"),
        ):
            self.refresh()
        self.assertFalse(self.env_file.exists())
        self.probe.assert_not_called()

    def test_html_session_response_does_not_replace_saved_credentials(self):
        original = 'CT_COOKIE="previous=session"\n'
        self.env_file.write_text(original)
        self.current_cookies = self.cookies
        self.probe.return_value.json.side_effect = ValueError("refreshPage();")
        with self.assertRaisesRegex(stats.CleverTapAuthError, "non-JSON response"):
            self.refresh()
        self.assertEqual(self.env_file.read_text(), original)
        stats.init_requests_session.assert_not_called()

    def test_error_document_is_accepted_only_with_real_campaign_data(self):
        self.current_cookies = self.cookies
        self.page.title.return_value = "Error | CleverTap"
        self.refresh()
        self.assert_saved()

    def test_preflight_rejects_json_without_report_data(self):
        self.events = [(self.dashboard, self.cookies, None)]
        with patch.object(stats, "session_client") as client:
            client.post.return_value.status_code = 200
            client.post.return_value.json.return_value = {"success": True}
            stats.preflight_session_check("20261208")
        self.assert_saved()

    def test_refreshed_session_fetches_counts_with_issuing_browser_identity(self):
        self.current_cookies = self.cookies
        day = "20261208"
        counts = {"sent": 12, "delivered": 10, "viewed": 8, "clicked": 3}

        def request(url, **kwargs):
            response = MagicMock()
            response.status_code = (
                200 if kwargs["headers"]["user-agent"] == "test-browser-agent" else 403
            )
            response.json.return_value = {"All": {day: counts}}
            return response

        self.probe.side_effect = request
        self.refresh()
        with patch.object(stats, "session_client") as client:
            client.cookies.get.return_value = "test-csrf"
            client.post.side_effect = request
            result = stats.get_todays_stats(123, day)
        self.assertEqual(result, {day: counts})
        self.assert_saved()


if __name__ == "__main__":
    unittest.main()
