"""
CleverTap Daily Stats -> Google Sheets
Uses the official CleverTap reporting APIs, with optional local browser authentication.

Writes daily resort tabs for Day0, Day3, Day5, Day10, and Day15 and also writes selected
prospect campaign counts into separate WhatsApp and SMS tabs.
"""

from __future__ import annotations

print(
    "Loading CleverTap Stats script, please wait (this can take 30-60s on macOS)...",
    flush=True,
)

import argparse
import atexit
import concurrent.futures
import json
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import gspread
import requests

from clevertap_api import CleverTapAPI

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(line_buffering=True)

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"


def _load_groups(filename: str) -> dict[str, list[tuple[str, int]]]:
    path = BASE_DIR / filename
    if not path.exists():
        # Case-insensitive fallback for strictly case-sensitive filesystems like Linux/GitHub Actions
        found = False
        if BASE_DIR.exists():
            for p in BASE_DIR.iterdir():
                if p.name.lower() == filename.lower():
                    path = p
                    found = True
                    break
        if not found:
            raise FileNotFoundError(f"Data file not found: {path}")
    with open(path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    return {group: [tuple(pair) for pair in entries] for group, entries in raw.items()}


JOURNEYS = _load_groups("journeys.json")

DAY_GROUPS = ("Day0", "Day3", "Day5", "Day10", "Day15")


PROSPECT_GROUPS = {
    "WhatsApp": [
        ("Prospect01_WA_PRO_Consent_AUTO", 1770366987),
        ("Prospect02_WA_HFRP_Consent_AUTO", 1770359003),
        ("Prospect03_WA_HFRP_Member_AUTO", 1770359258),
        ("Prospect04_WA_Welcome_AUTO", 1770361107),
        ("Prospect05_WA_MissedYou_AUTO", 1770361924),
        ("Prospect06_WA_Confirmation_AUTO", 1770362059),
        ("Prospect07_WA_MeetingReminder_AUTO", 1782130745),
        ("Prospect08_WA_SaleConfirmation_AUTO", 1770362424),
        ("Prospect09_WA_Rescheduled_AUTO", 1782133303),
        ("Prospect10_WA_FollowUp_AUTO", 1770363126),
        ("Prospect11_WA_NotIntrested_AUTO", 1771825803),
        ("Prospect12_WA_NotQualified_AUTO", 1770363503),
        ("Prospect13_WA_Welcome_consenttrue_AUTO", 1778758056),
    ],
    "SMS": [
        ("Prospect02_SMS_HFRP_Consent_FB_AUTO", 1782297003),
        ("Prospect03_SMS_HFRP_Member_FB_AUTO", 1782297172),
        ("Prospect04_SMS_Welcome_AUTO", 1779860939),
        ("Prospect05_SMS_MissedYou_FB_AUTO", 1782297422),
        ("Prospect06_SMS_Confirmation_FB_AUTO", 1782297552),
        ("Prospect07_SMS_MeetingReminder_FB_AUTO", 1783498729),
        ("Prospect08_SMS_SaleConfirmation_FB_AUTO", 1782297976),
        ("Prospect09_SMS_Rescheduled_FB_AUTO", 1782298110),
        ("Prospect10_SMS_FollowUp_FB_AUTO", 1782298313),
        ("Prospect11_SMS_NotIntrested_FB_AUTO", 1782298443),
        ("Prospect13_SMS_Welcome_consenttrue_FB_AUTO", 1782298649),
    ],
}

CONCIERGE_GROUPS: dict[str, list[tuple[str, int]]] = {
    "Concierge": [
        # Day02 (new campaign IDs)
        ("WA_Day02_SameState", 20961),
        ("WA_Day02_DifferentState", 20974),
        ("WA_Day02_SameState", 20994),
        ("WA_Day02_DifferentState", 21007),
        # Day05 (new IDs + previous IDs)
        ("WA_Day05_SameState", 20802),
        ("WA_Day05_DifferentState", 20815),
        ("WA_Day05_International", 20828),
        ("WA_Day05_SameState", 4140),
        ("WA_Day05_DifferentState", 4153),
        ("WA_Day05_International", 4166),
        # Day20 (new IDs + previous IDs)
        ("WA_Day20_SameState", 20847),
        ("WA_Day20_DifferentState", 20860),
        ("WA_Day20_SameState", 4105),
        ("WA_Day20_DifferentState", 4118),
        # Day30 (new IDs + previous IDs)
        ("WA_Day30_SameState", 20880),
        ("WA_Day30_DifferentState", 20893),
        ("WA_Day30_SameState", 3980),
        ("WA_Day30_DifferentState", 3993),
        # Day60
        ("WA_Day60_SameState", 3934),
        ("WA_Day60_DifferentState", 3947),
        ("WA_Day60_International", 3960),
    ]
}

SHEET_HEADER = [
    "Date",
    "Node Name",
    "Campaign ID",
    "Sent",
    "Delivered",
    "Viewed",
    "Clicked",
]
TAB_COLORS = {
    "Day0": "#2563EB",
    "Day3": "#0891B2",
    "Day5": "#0F766E",
    "Day10": "#CA8A04",
    "Day15": "#7C3AED",
    "WhatsApp": "#B91C1C",
    "SMS": "#0F766E",
    "Concierge": "#D97706",
}


def load_env_file(path: Path) -> None:
    if not path.exists():
        return

    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()

        if value[:1] == value[-1:] and value[:1] in {'"', "'"}:
            value = value[1:-1]

        os.environ[key] = value


load_env_file(ENV_FILE)

SHEET_ID = os.getenv("SHEET_ID", "")
SERVICE_ACCOUNT_FILE = os.getenv("SERVICE_ACCOUNT_FILE", "service_account.json")
CT_COOKIE = os.getenv("CT_COOKIE", "")
CT_CSRF_TOKEN = os.getenv("CT_CSRF_TOKEN", "")
CT_USER_AGENT = os.getenv("CT_USER_AGENT") or (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/148.0.0.0 Safari/537.36"
)
CT_BASE_URL = os.getenv(
    "CT_BASE_URL", "https://in1.dashboard.clevertap.com/W8W-6R9-885Z"
)
CT_REFERER_URL = os.getenv(
    "CT_REFERER_URL",
    "https://in1.dashboard.clevertap.com/W8W-6R9-885Z/journeys/journey/239/report/node-stats",
)
CT_FROM_DATE = os.getenv("CT_FROM_DATE", "20260419")
CT_ACCOUNT_ID = os.getenv("CT_ACCOUNT_ID", "")
CT_PASSCODE = os.getenv("CT_PASSCODE", "")
CT_API_BASE_URL = os.getenv("CT_API_BASE_URL") or "https://in1.api.clevertap.com"
CT_AUTH_MODE = (
    os.getenv("CT_AUTH_MODE") or ("api" if CT_PASSCODE else "browser")
).strip().lower()
USE_OFFICIAL_API = CT_AUTH_MODE == "api"
SKIP_LOGOUT_MODE = False
MANUAL_MODE = False

GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

API_MAX_RETRIES = 3
SHEETS_MAX_RETRIES = 3
RETRY_BASE_DELAY_SECONDS = 2
SHEETS_CONNECT_TIMEOUT_SECONDS = float(
    os.getenv("SHEETS_CONNECT_TIMEOUT_SECONDS", "10")
)
SHEETS_READ_TIMEOUT_SECONDS = float(os.getenv("SHEETS_READ_TIMEOUT_SECONDS", "20"))


HEADED_MODE = False
session_client = requests.Session()
playwright_instance = None
context_instance = None
page_instance = None
_official_client: CleverTapAPI | None = None


def _get_api_client() -> CleverTapAPI:
    global _official_client
    if _official_client is None:
        _official_client = CleverTapAPI(CT_ACCOUNT_ID, CT_PASSCODE, CT_API_BASE_URL)
    return _official_client


def close_browser_at_exit() -> None:
    global playwright_instance, context_instance
    try:
        if context_instance:
            context_instance.close()
        if playwright_instance:
            playwright_instance.stop()
    except Exception:
        pass


atexit.register(close_browser_at_exit)


def init_requests_session() -> None:
    global CT_COOKIE, CT_CSRF_TOKEN, session_client

    jar = requests.cookies.RequestsCookieJar()
    if CT_COOKIE:
        for cookie_part in CT_COOKIE.split(";"):
            cookie_part = cookie_part.strip()
            if not cookie_part or "=" not in cookie_part:
                continue
            name, val = cookie_part.split("=", 1)
            if val.startswith('"') and val.endswith('"'):
                val = val[1:-1]
            jar.set(name, val, domain="in1.dashboard.clevertap.com")

    session_client.cookies = jar
    print("Initialized requests session with current cookies.")


def _dashboard_headers(csrf_token: str, user_agent: str | None = None) -> dict[str, str]:
    origin = urlparse(CT_BASE_URL)
    return {
        "accept": "application/json, text/plain, */*",
        "content-type": "application/x-www-form-urlencoded",
        "origin": f"{origin.scheme}://{origin.netloc}",
        "referer": CT_REFERER_URL,
        "x-clevertap-csrf-token": csrf_token,
        "user-agent": user_agent or CT_USER_AGENT,
    }


def _has_daily_data(payload: object) -> bool:
    return (
        isinstance(payload, dict)
        and payload.get("success") is not False
        and isinstance(payload.get("All"), dict)
    )


class CleverTapAuthError(Exception):
    """Raised when CleverTap authentication fails critically (e.g. session expired, MFA required, timeout)."""



def get_totp_token(secret: str) -> str:
    import base64
    import hashlib
    import hmac
    import struct
    import time

    secret = secret.replace(" ", "").upper()
    missing_padding = len(secret) % 8
    if missing_padding:
        secret += "=" * (8 - missing_padding)

    key = base64.b32decode(secret)
    intervals_no = int(time.time()) // 30
    msg = struct.pack(">Q", intervals_no)
    h = hmac.new(key, msg, hashlib.sha1).digest()
    o = h[19] & 15
    token = (struct.unpack(">I", h[o : o + 4])[0] & 0x7FFFFFFF) % 1000000
    return f"{token:06d}"


def is_interactive_session() -> bool:
    if os.getenv("CI") or os.getenv("GITHUB_ACTIONS"):
        return False
    return bool(
        sys.stdin is not None
        and hasattr(sys.stdin, "isatty")
        and sys.stdin.isatty()
    )


def refresh_clevertap_session(
    headed: bool = False, skip_logout: bool = False, manual: bool = False
) -> None:
    global \
        CT_COOKIE, \
        CT_CSRF_TOKEN, \
        CT_USER_AGENT, \
        playwright_instance, \
        context_instance, \
        page_instance

    print("Starting CleverTap session refresh...", flush=True)
    print(f"Headed mode: {headed}", flush=True)

    try:
        print("Loading Playwright libraries...", flush=True)
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise CleverTapAuthError(
            "Playwright is not installed. Please run: pip install playwright && playwright install chromium"
        ) from e

    try:
        if not playwright_instance:
            print("Initializing Playwright driver...", flush=True)
            playwright_instance = sync_playwright().start()

        user_data_dir = BASE_DIR / ".playwright_user_data"
        args = ["--disable-blink-features=AutomationControlled"]
        if not headed:
            args.extend([
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
            ])
        elif os.getenv("CI") or os.getenv("GITHUB_ACTIONS"):
            args.append("--disable-dev-shm-usage")
        launch_args = {
            "user_data_dir": str(user_data_dir),
            "headless": not headed,
            "args": args,
        }
        # Do not use system Chrome channel on macOS to avoid AppleEvents automation permission prompt hangs
        # if headed:
        #     launch_args["channel"] = "chrome"

        if context_instance:
            try:
                context_instance.close()
            except Exception:
                pass

        print("Launching Chromium browser...", flush=True)
        context_instance = playwright_instance.chromium.launch_persistent_context(
            **launch_args
        )
        context = context_instance
        context.set_default_timeout(3000)
        context.set_default_navigation_timeout(30000)

        # Clear only CleverTap cookies to preserve Google's device trust footprint
        if not skip_logout:
            try:
                all_cookies = context.cookies()
                google_cookies = [
                    c
                    for c in all_cookies
                    if "clevertap" not in c.get("domain", "").lower()
                ]
                context.clear_cookies()
                if google_cookies:
                    context.add_cookies(google_cookies)
            except Exception:
                pass

        page_instance = context.pages[0] if context.pages else context.new_page()
        page = page_instance
        page.set_viewport_size({"width": 1280, "height": 720})
        browser_user_agent = page.evaluate("navigator.userAgent")
        last_probe_key = None
        last_probe_valid = False
        probe_failure = "no candidate session"

        captured_csrf = None

        def handle_request(request):
            nonlocal captured_csrf
            csrf = request.headers.get("x-clevertap-csrf-token")
            if csrf:
                captured_csrf = csrf

        page.on("request", handle_request)

        url = CT_REFERER_URL
        dashboard_host = urlparse(url).hostname

        def login_required() -> bool:
            host = urlparse(page.url).hostname or ""
            return (
                host == "sso.clevertap.com"
                or host == "google.com"
                or host.endswith(".google.com")
                or (
                    host == dashboard_host
                    and page.locator('text="Continue with Google"').is_visible()
                )
            )

        def dashboard_session_ready() -> bool:
            nonlocal last_probe_key, last_probe_valid, probe_failure
            if urlparse(page.url).hostname != dashboard_host:
                return False
            if page.title().lower() in {"just a moment...", "attention required! | cloudflare"}:
                return False
            if login_required():
                return False
            dashboard_cookies = context.cookies([url])
            csrf = next(
                (c["value"] for c in dashboard_cookies if c["name"] == "csrf"),
                None,
            ) or captured_csrf
            if not dashboard_cookies or not csrf:
                return False
            cookie_header = "; ".join(c["name"] + "=" + c["value"] for c in dashboard_cookies)
            key = (cookie_header, csrf, page.url, page.title())
            if key == last_probe_key:
                return last_probe_valid
            last_probe_key = key
            last_probe_valid = False
            headers = _dashboard_headers(csrf, browser_user_agent)
            headers["cookie"] = cookie_header
            probe_id = JOURNEYS["Day0"][0][1] if JOURNEYS.get("Day0") else 5243
            today = datetime.now().strftime("%Y%m%d")
            try:
                response = requests.post(
                    f"{CT_BASE_URL}/json/notification/calculateTrend.html",
                    params={"uc": "1"},
                    headers=headers,
                    data={"id": probe_id, "from": today, "to": today},
                    timeout=15,
                    allow_redirects=False,
                )
            except requests.exceptions.RequestException as exc:
                raise CleverTapAuthError(
                    "Could not verify the refreshed CleverTap session: network request failed."
                ) from exc
            probe_failure = f"HTTP {response.status_code}"
            if response.status_code != 200:
                return False
            try:
                payload = response.json()
            except ValueError:
                probe_failure = "campaign endpoint returned a login page or non-JSON response"
                return False
            last_probe_valid = _has_daily_data(payload)
            if not last_probe_valid:
                probe_failure = "campaign endpoint did not return daily report data"
            return last_probe_valid

        if not skip_logout:
            print(
                "Force-signing out of Google account to show the complete login flow to the manager..."
            )
            page.goto("https://accounts.google.com/Logout")
            page.wait_for_timeout(3000)

        print(f"Navigating to dashboard: {url}")
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        interactive = is_interactive_session()
        if manual:
            if not interactive:
                raise CleverTapAuthError(
                    "Manual login mode (--manual) requires an interactive terminal."
                )
            print("\nComplete login or browser verification in the opened browser.")
            print("Wait until the CleverTap dashboard is fully visible.")
            try:
                input("Then return here and press Enter to fetch your stats: ")
            except EOFError as exc:
                raise CleverTapAuthError(
                    "Manual login failed: stdin is not interactive (EOF)."
                ) from exc
        # The dashboard shell can remain visible while SSO redirects load.
        # A dashboard URL alone does not prove that authentication succeeded.
        for _ in range(30):
            if login_required() or dashboard_session_ready():
                break
            page.wait_for_timeout(1000)
        else:
            title = page.title()
            if title.lower() in {"just a moment...", "attention required! | cloudflare"}:
                raise CleverTapAuthError(
                    "Cloudflare blocked access to the CleverTap dashboard before login. "
                    "Renew CT_COOKIE and CT_CSRF_TOKEN in a local interactive browser, "
                    "or run from a network approved by CleverTap. "
                    "Google credentials cannot complete this browser challenge in CI."
                )
            raise CleverTapAuthError(
                f"Dashboard authentication did not become ready at URL: {page.url}. "
                f"Page title: {title!r}. "
                f"Session probe: {probe_failure}. "
                "No authenticated session or SSO redirect was detected within 30 seconds."
            )

        current_url = page.url
        print(f"Current browser URL: {current_url}")


        if not manual and login_required():
            print(
                "CleverTap login or Google SSO required. Starting automated login..."
            )
            email = os.getenv("CLEVERTAP_EMAIL") or "dev@attributics.com"
            password = os.getenv("CLEVERTAP_PASSWORD")
            totp_secret = os.getenv("CLEVERTAP_TOTP_SECRET")
            if not password or password == "PASTE_YOUR_PASSWORD_HERE":
                if not headed or not interactive:
                    context.close()
                    raise CleverTapAuthError(
                        "CLEVERTAP_PASSWORD is not configured in .env. Please fill in your password to enable automated login."
                    )
                print(
                    "CLEVERTAP_PASSWORD is not configured in .env. Proceeding with manual login in headed browser window..."
                )
            logged_in = False

            selection_clicked_try_another = False
            clicked_try_another_urls: set[str] = set()
            wrong_password_seen = False
            captcha_seen = False
            email_submit_count = 0
            password_submit_count = 0
            password_stall_logged = False
            last_logged_url = ""
            idle_attempts = 0

            def prompt_manual_fallback(blocked: bool) -> bool:
                print("\n" + "=" * 80)
                print("[MANUAL FALLBACK DETECTED]")
                if blocked:
                    print(
                        "Google blocked automated login ('This browser or app may not be secure')."
                    )
                else:
                    print(
                        "Automated login is taking longer than expected / requires verification."
                    )
                print(
                    "Please complete the login/verification manually in the headed browser window."
                )
                print(
                    "Once you successfully land on the CleverTap dashboard page,"
                )
                print("return to this terminal and press ENTER to continue...")
                print("=" * 80 + "\n")
                try:
                    input("Press ENTER when you have successfully logged in: ")
                except EOFError as e:
                    context.close()
                    raise CleverTapAuthError(
                        "Manual login fallback failed: stdin is not interactive (EOF)."
                    ) from e
                except (KeyboardInterrupt, SystemExit):
                    context.close()
                    raise
                return dashboard_session_ready()

            for attempt in range(120):  # Up to 2 minutes timeout
                progress_made = False
                page.wait_for_timeout(1000)
                curr_url = page.url
                if curr_url != last_logged_url:
                    print(f"Current browser URL: {curr_url}")
                    last_logged_url = curr_url
                    progress_made = True

                if dashboard_session_ready():
                    print("Redirect to CleverTap dashboard detected! Login successful.")
                    logged_in = True
                    break

                try:
                    body_text = page.locator("body").inner_text(timeout=1000)
                except Exception:
                    body_text = ""

                # Check for wrong password or CAPTCHA on Google page
                body_lower = body_text.lower()
                if (
                    "Wrong password" in body_text
                    or "Contraseña incorrecta" in body_text
                ):
                    if not wrong_password_seen:
                        print(
                            "\n[WARNING] Google reported: Wrong password. Please check CLEVERTAP_PASSWORD in your .env file.\n"
                        )
                        wrong_password_seen = True
                    if not interactive:
                        context.close()
                        raise CleverTapAuthError(
                            "Google rejected login: Wrong password. Please verify CLEVERTAP_PASSWORD."
                        )

                if (
                    "type the text you hear or see" in body_lower
                    or "enter the characters" in body_lower
                ):
                    if not captcha_seen:
                        print(
                            "\n[WARNING] Google is presenting a CAPTCHA challenge.\n"
                        )
                        captcha_seen = True
                    if not interactive:
                        context.close()
                        raise CleverTapAuthError(
                            f"Google presented a CAPTCHA challenge at URL: {curr_url}"
                        )

                # Check if Google explicitly blocked the browser
                is_blocked = (
                    "not be secure" in body_lower
                    or "browser or app may not be secure" in body_lower
                )
                if is_blocked:
                    if headed and interactive:
                        if prompt_manual_fallback(blocked=True):
                            print(
                                "Redirect to CleverTap dashboard detected! Login successful."
                            )
                            logged_in = True
                            break
                        idle_attempts = 0
                        continue
                    else:
                        context.close()
                        raise CleverTapAuthError(
                            "Google blocked automated login ('This browser or app may not be secure')."
                        )

                # 1. Click "Continue with Google" on SSO page
                if "clevertap.com" in (urlparse(curr_url).hostname or ""):
                    try:
                        google_btn = page.locator('text="Continue with Google"')
                        if google_btn.is_visible(timeout=1000):
                            google_btn.click()
                            last_probe_key = None
                            print("Auto-clicked 'Continue with Google' button.")
                            progress_made = True
                            page.wait_for_timeout(2000)
                    except Exception:
                        pass

                # 1.5 Click Google Account Chooser if visible
                if "accountchooser" in curr_url:
                    try:
                        account_item = page.locator(f'text="{email}"')
                        if account_item.is_visible(timeout=1000):
                            account_item.click()
                            print(f"Auto-clicked Google account chooser item: {email}")
                            progress_made = True
                            page.wait_for_timeout(2000)
                            continue
                    except Exception:
                        pass

                # 2. Fill Google Email screen
                try:
                    email_input = page.locator(
                        'input[type="email"], input[name="identifier"]'
                    ).first
                    if email_input.is_visible(timeout=1000) and email_submit_count < 3:
                        if email_input.input_value() != email:
                            email_input.click()
                            email_input.fill("")
                            email_input.press_sequentially(email, delay=100)
                            page.locator(
                                '#identifierNext button:visible, #identifierNext:visible, button:has-text("Next"):visible, button:has-text("Siguiente"):visible'
                            ).first.click()
                            email_submit_count += 1
                            print("Filled email and clicked next.")
                            progress_made = True
                            page.wait_for_timeout(2000)
                        elif idle_attempts >= 4:
                            page.locator(
                                '#identifierNext button:visible, #identifierNext:visible, button:has-text("Next"):visible, button:has-text("Siguiente"):visible'
                            ).first.click()
                            email_submit_count += 1
                            print("Clicked next on email screen.")
                            progress_made = True
                            page.wait_for_timeout(2000)
                except Exception:
                    pass

                # 3. Fill Google Password screen
                try:
                    pwd_input = page.locator('input[type="password"]').first
                    if (
                        not wrong_password_seen
                        and not captcha_seen
                        and pwd_input.is_visible(timeout=1000)
                        and password
                        and password != "PASTE_YOUR_PASSWORD_HERE"
                    ):
                        if password_submit_count < 3:
                            if pwd_input.input_value() != password:
                                pwd_input.click()
                                pwd_input.fill("")
                                pwd_input.press_sequentially(password, delay=100)
                                page.locator(
                                    '#passwordNext button:visible, #passwordNext:visible, button:has-text("Next"):visible, button:has-text("Siguiente"):visible'
                                ).first.click()
                                password_submit_count += 1
                                print("Filled password and clicked next.")
                                progress_made = True
                                page.wait_for_timeout(2000)
                            elif idle_attempts >= 4:
                                page.locator(
                                    '#passwordNext button:visible, #passwordNext:visible, button:has-text("Next"):visible, button:has-text("Siguiente"):visible'
                                ).first.click()
                                password_submit_count += 1
                                print("Clicked next on password screen.")
                                progress_made = True
                                page.wait_for_timeout(2000)
                        elif not password_stall_logged:
                            snippet = " | ".join(
                                line.strip()
                                for line in body_text.splitlines()
                                if line.strip()
                            )[:300]
                            print(
                                f"Password screen did not advance after {password_submit_count} attempts. Page text: {snippet}"
                            )
                            password_stall_logged = True
                        elif not interactive and idle_attempts >= 15:
                            snippet = " | ".join(
                                line.strip()
                                for line in body_text.splitlines()
                                if line.strip()
                            )[:300]
                            context.close()
                            raise CleverTapAuthError(
                                f"Google password screen did not advance at {curr_url}. Page text: {snippet}"
                            )
                except CleverTapAuthError:
                    raise
                except Exception:
                    pass

                # 3.5 Handle Google Challenge Selection screen (e.g. Choose how you want to sign in)
                if "challenge/selection" in curr_url:
                    try:
                        # Check for authenticator option
                        authenticator_option = page.locator(
                            'div[role="link"]:has-text("Authenticator"), div[role="button"]:has-text("Authenticator"), span:has-text("Authenticator"), li:has-text("Authenticator")'
                        ).first
                        if authenticator_option.is_visible(timeout=1000):
                            authenticator_option.click()
                            print("Clicked Authenticator app option.")
                            progress_made = True
                            page.wait_for_timeout(2000)
                            continue

                        # Prioritize phone option ending in 91 to send SMS (since 61 is locked out)
                        phone_option_91 = page.locator(
                            'div[role="link"]:has-text("91"), div[role="button"]:has-text("91"), span:has-text("91"), li:has-text("91")'
                        ).first
                        if phone_option_91.is_visible(timeout=1000):
                            phone_option_91.click()
                            print(
                                "Clicked phone option ending in 91 to bypass rate-limited option..."
                            )
                            progress_made = True
                            page.wait_for_timeout(2000)
                            continue

                        # If we haven't clicked Try another way yet, try it once
                        if not selection_clicked_try_another:
                            try_another = page.locator(
                                'button:has-text("Try another way"), a:has-text("Try another way"), div[role="button"]:has-text("Try another way"), span:has-text("Try another way")'
                            ).first
                            if try_another.is_visible(timeout=1000):
                                try_another.click()
                                print(
                                    "Clicked 'Try another way' to show other verification methods."
                                )
                                selection_clicked_try_another = True
                                progress_made = True
                                page.wait_for_timeout(2000)
                                continue

                        # Fallback if only 61 is available (e.g. if we need to let the user manually deal with Google locks)
                        phone_option_61 = page.locator(
                            'div[role="link"]:has-text("61"), div[role="button"]:has-text("61"), span:has-text("61"), li:has-text("61")'
                        ).first
                        if phone_option_61.is_visible(timeout=1000):
                            phone_option_61.click()
                            print(
                                "Only phone option ending in 61 available. Clicked it to proceed..."
                            )
                            progress_made = True
                            page.wait_for_timeout(2000)
                            continue
                    except Exception as e:
                        print(f"Debug exception in selection block: {e}")

                # 3.8 Handle Google Phone Number Confirmation screen (challenge/ipp/collect)
                if "challenge/ipp/collect" in curr_url:
                    try:
                        # If Google is asking to confirm the blocked 61 number or we have TOTP, click 'Try another way'
                        if (
                            "61" in body_text
                            or "ending in 61" in body_text
                            or totp_secret
                        ) and curr_url not in clicked_try_another_urls:
                            try_another = page.locator(
                                'button:has-text("Try another way"), a:has-text("Try another way"), div[role="button"]:has-text("Try another way"), span:has-text("Try another way")'
                            ).first
                            if try_another.is_visible(timeout=1000):
                                try_another.click()
                                clicked_try_another_urls.add(curr_url)
                                print(
                                    "Detected phone confirmation page. Clicked 'Try another way' to return to selection..."
                                )
                                progress_made = True
                                page.wait_for_timeout(2000)
                                continue
                    except Exception as e:
                        print(f"Debug exception in collect block: {e}")

                    if not interactive:
                        context.close()
                        raise CleverTapAuthError(
                            "Google is requesting phone number confirmation, which cannot be completed in non-interactive/CI mode."
                        )

                    print(
                        "\n[ACTION REQUIRED] Google is asking to confirm your registered phone number."
                    )
                    print(
                        "Please type the registered phone number in the headed browser window to continue."
                    )
                    page.wait_for_timeout(3000)
                    continue

                # 4. Fill Google TOTP MFA screen (Authenticator app only)
                try:
                    totp_input = page.locator(
                        'input[type="tel"], input#totpPin, input[name="totpPin"], input[autocomplete="one-time-code"]'
                    ).first
                    if totp_input.is_visible(timeout=1000):
                        page_text = body_text or page.locator("body").inner_text(timeout=1000)
                        is_sms_page = "challenge/ipp/verify" in curr_url or (
                            "text message" in page_text.lower()
                            and (
                                "sent" in page_text.lower()
                                or "code" in page_text.lower()
                            )
                        )
                        if is_sms_page:
                            if totp_secret and curr_url not in clicked_try_another_urls:
                                try_another = page.locator(
                                    'button:has-text("Try another way"), a:has-text("Try another way"), div[role="button"]:has-text("Try another way"), span:has-text("Try another way")'
                                ).first
                                if try_another.is_visible(timeout=1000):
                                    try_another.click()
                                    clicked_try_another_urls.add(curr_url)
                                    print(
                                        "Detected SMS verification page. Clicked 'Try another way' to switch to Authenticator..."
                                    )
                                    progress_made = True
                                    page.wait_for_timeout(2000)
                                    continue

                            print(
                                "\n[ACTION REQUIRED] Google is forcing SMS verification to your manager's number."
                            )
                            if not interactive:
                                context.close()
                                raise CleverTapAuthError(
                                    "Google is requiring SMS verification, which cannot be completed in non-interactive/CI mode."
                                )
                            try:
                                sms_code = input(
                                    "Please type the 6-digit SMS verification code here: "
                                ).strip()
                            except EOFError as e:
                                context.close()
                                raise CleverTapAuthError(
                                    "Cannot read SMS verification code: stdin is not interactive (EOF)."
                                ) from e
                            except (KeyboardInterrupt, SystemExit):
                                raise
                            except Exception:
                                sms_code = ""

                            if sms_code:
                                totp_input.click()
                                totp_input.fill("")
                                totp_input.press_sequentially(sms_code, delay=100)
                                page.locator(
                                    '#totpNext button:visible, #totpNext:visible, button:has-text("Next"):visible, button:has-text("Siguiente"):visible'
                                ).first.click()
                                print("Submitted manually entered SMS code.")
                                progress_made = True
                                page.wait_for_timeout(3000)
                            continue

                        if totp_secret:
                            code = get_totp_token(totp_secret)
                            current_val = totp_input.input_value()
                            if current_val != code:
                                totp_input.click()
                                totp_input.fill("")
                                totp_input.press_sequentially(code, delay=100)
                                page.locator(
                                    '#totpNext button:visible, #totpNext:visible, button:has-text("Next"):visible, button:has-text("Siguiente"):visible'
                                ).first.click()
                                print("Filled TOTP MFA code and clicked next.")
                                progress_made = True
                                page.wait_for_timeout(2000)
                        elif not interactive:
                            context.close()
                            raise CleverTapAuthError(
                                "Google is requesting TOTP MFA, but CLEVERTAP_TOTP_SECRET is not configured."
                            )
                except CleverTapAuthError:
                    raise
                except Exception:
                    pass

                # 4.5 If Google landed on another challenge (e.g. phone prompt/passkey) and TOTP is configured, try another way
                if (
                    totp_secret
                    and "accounts.google.com" in curr_url
                    and "challenge/" in curr_url
                    and "challenge/pwd" not in curr_url
                    and "challenge/totp" not in curr_url
                    and "challenge/selection" not in curr_url
                    and "challenge/ipp/" not in curr_url
                    and curr_url not in clicked_try_another_urls
                ):
                    try:
                        try_another = page.locator(
                            'button:has-text("Try another way"), a:has-text("Try another way"), div[role="button"]:has-text("Try another way"), span:has-text("Try another way")'
                        ).first
                        if try_another.is_visible(timeout=1000):
                            try_another.click()
                            clicked_try_another_urls.add(curr_url)
                            print(
                                "Clicked 'Try another way' on Google challenge page to reach Authenticator."
                            )
                            progress_made = True
                            page.wait_for_timeout(2000)
                            continue
                    except Exception:
                        pass

                if progress_made:
                    idle_attempts = 0
                else:
                    idle_attempts += 1

                if headed and interactive and idle_attempts >= 20:
                    if prompt_manual_fallback(blocked=False):
                        print(
                            "Redirect to CleverTap dashboard detected! Login successful."
                        )
                        logged_in = True
                        break
                    idle_attempts = 0
                elif not interactive and idle_attempts >= 30:
                    snippet = " | ".join(
                        line.strip()
                        for line in body_text.splitlines()
                        if line.strip()
                    )[:300]
                    context.close()
                    raise CleverTapAuthError(
                        f"SSO login automation stalled after {idle_attempts} idle attempts at URL: {curr_url}. Page text: {snippet}"
                    )

            if not logged_in:
                final_url = page.url
                try:
                    final_snippet = " | ".join(
                        line.strip()
                        for line in page.locator("body").inner_text(timeout=1000).splitlines()
                        if line.strip()
                    )[:300]
                except Exception:
                    final_snippet = ""
                context.close()
                raise CleverTapAuthError(
                    f"SSO login automation timed out at URL: {final_url}. Page text: {final_snippet}"
                )
        for _ in range(30):
            if dashboard_session_ready():
                break
            page.wait_for_timeout(1000)
        else:
            raise CleverTapAuthError(
                f"Login did not establish a CleverTap session at URL: {page.url}. "
                f"No verified campaign API session was available within 30 seconds ({probe_failure})."
            )
        cookies = context.cookies([url])

    except Exception as e:
        if isinstance(e, CleverTapAuthError):
            raise
        raise CleverTapAuthError(f"Playwright automation failed: {e}") from e

    cookie_parts = []
    csrf_cookie_val = None

    # Only keep cookies belonging to clevertap.com or subdomains
    clevertap_cookies = [c for c in cookies if "clevertap.com" in c.get("domain", "")]
    cookie_names = [c["name"] for c in clevertap_cookies]
    print(f"Debug: Found CleverTap cookies in browser context: {cookie_names}")

    for c in clevertap_cookies:
        cookie_parts.append(f"{c['name']}={c['value']}")
        if c["name"] == "csrf":
            csrf_cookie_val = c["value"]

    if not csrf_cookie_val:
        csrf_cookie_val = captured_csrf
        print(
            f"Debug: csrf cookie not found. Captured CSRF header: {bool(captured_csrf)}"
        )

    if not csrf_cookie_val:
        raise CleverTapAuthError(
            "Failed to extract CSRF token (csrf cookie/header not found). "
            f"Available CleverTap cookies: {cookie_names}"
        )

    cookie_str = "; ".join(cookie_parts)

    CT_COOKIE = cookie_str
    CT_CSRF_TOKEN = csrf_cookie_val
    CT_USER_AGENT = browser_user_agent

    # Save refreshed session cookies and CSRF token back to .env
    try:
        if ENV_FILE.exists():
            env_content = ENV_FILE.read_text()
            lines = env_content.splitlines()
            cookie_replaced = False
            csrf_replaced = False
            agent_replaced = False
            for i, line in enumerate(lines):
                if line.strip().startswith("CT_COOKIE="):
                    lines[i] = f'CT_COOKIE="{cookie_str}"'
                    cookie_replaced = True
                elif line.strip().startswith("CT_CSRF_TOKEN="):
                    lines[i] = f'CT_CSRF_TOKEN="{csrf_cookie_val}"'
                    csrf_replaced = True
                elif line.strip().startswith("CT_USER_AGENT="):
                    lines[i] = f'CT_USER_AGENT="{browser_user_agent}"'
                    agent_replaced = True
            if not cookie_replaced:
                lines.append(f'CT_COOKIE="{cookie_str}"')
            if not csrf_replaced:
                lines.append(f'CT_CSRF_TOKEN="{csrf_cookie_val}"')
            if not agent_replaced:
                lines.append(f'CT_USER_AGENT="{browser_user_agent}"')
            ENV_FILE.write_text("\n".join(lines) + "\n")
            print("Saved refreshed CleverTap session cookies to .env file.")
        else:
            ENV_FILE.write_text(
                f'CT_COOKIE="{cookie_str}"\nCT_CSRF_TOKEN="{csrf_cookie_val}"\n'
                f'CT_USER_AGENT="{browser_user_agent}"\n'
            )
            print("Created new .env file with refreshed CleverTap session cookies.")
    except Exception as e:
        print(f"Warning: Could not save refreshed cookies to .env: {e}")

    init_requests_session()
    print("CleverTap session refreshed successfully!")


session_lock = threading.Lock()


def safe_refresh_session(old_csrf: str) -> None:
    with session_lock:
        current_csrf = session_client.cookies.get("csrf", default="")
        if current_csrf and current_csrf != old_csrf:
            return
        # Playwright is NOT thread-safe — it can only be called from the main
        # thread. If a worker thread hits a 403, it cannot refresh the session;
        # raise so the worker reports an error cleanly instead of crashing.
        if threading.current_thread() is not threading.main_thread():
            raise CleverTapAuthError(
                "Session expired (403) and cannot be refreshed from a worker thread. "
                "The pre-flight check should have caught this. "
                "Please update CT_COOKIE and CT_CSRF_TOKEN."
            )
        refresh_clevertap_session(
            headed=HEADED_MODE, skip_logout=SKIP_LOGOUT_MODE, manual=MANUAL_MODE
        )


def validate_config() -> None:
    missing = []

    if not SHEET_ID:
        missing.append("SHEET_ID")
    if CT_AUTH_MODE not in {"api", "browser"}:
        raise ValueError("CT_AUTH_MODE must be api or browser.")
    if USE_OFFICIAL_API:
        if not CT_ACCOUNT_ID:
            missing.append("CT_ACCOUNT_ID")
        if not CT_PASSCODE:
            missing.append("CT_PASSCODE")

    if missing:
        raise ValueError(
            "Missing required config: "
            f"{', '.join(missing)}. Add them to environment variables or {ENV_FILE.name}."
        )

    service_account_path = BASE_DIR / SERVICE_ACCOUNT_FILE
    if not service_account_path.exists():
        raise FileNotFoundError(f"'{SERVICE_ACCOUNT_FILE}' not found in {BASE_DIR}.")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Pull CleverTap daily stats into Google Sheets."
    )
    parser.add_argument(
        "--date",
        help="Date to pull in YYYY-MM-DD or YYYYMMDD format. Defaults to today.",
    )
    parser.add_argument(
        "--tabs",
        help=(
            "Comma-separated tabs to run: Day0, Day3, Day5, Day10, Day15, Concierge, WhatsApp, SMS. "
            "If omitted, all tabs run."
        ),
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Show the browser when session refresh is needed. Use --manual to force login.",
    )
    parser.add_argument(
        "--skip-logout",
        action="store_true",
        help="Skip Google sign-out and use the active, authenticated session directly.",
    )
    parser.add_argument(
        "--manual",
        action="store_true",
        help="Launch headed browser and pause to let user log in manually in the browser window.",
    )
    parser.add_argument(
        "--cumulative",
        action="store_true",
        help="Sum the stats across the specified date range and write a single aggregated row.",
    )
    return parser.parse_args()


def _parse_single_date(d_str: str) -> datetime:
    d_str = d_str.strip()
    if d_str.isdigit() and len(d_str) == 8:
        return datetime.strptime(d_str, "%Y%m%d")
    for fmt in ("%Y-%m-%d", "%Y-%d-%m", "%d-%m-%Y", "%Y/%m/%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(d_str, fmt)
        except ValueError:
            pass
    raise ValueError(f"Unable to parse date: {d_str}. Expected format: YYYY-MM-DD")


def parse_run_dates(date_value: str | None) -> list[tuple[str, str]]:
    """
    Parses a single date or a range of dates.
    Supported range formats: YYYY-MM-DD:YYYY-MM-DD, YYYY-MM-DD to YYYY-MM-DD, YYYYMMDD:YYYYMMDD
    Returns a list of (sheet_date, api_date) tuples.
    """
    from datetime import datetime, timedelta

    if not date_value:
        run_date = datetime.now()
        return [(run_date.strftime("%Y-%m-%d"), run_date.strftime("%Y%m%d"))]

    date_value = date_value.strip()

    # Check for date range separators
    sep_used = None
    for sep in [":", " to ", "_"]:
        if sep in date_value:
            sep_used = sep
            break

    if sep_used:
        parts = date_value.split(sep_used)
        if len(parts) != 2:
            raise ValueError(f"Invalid date range format: {date_value}. Expected e.g. YYYY-MM-DD:YYYY-MM-DD")

        start_date = _parse_single_date(parts[0])
        end_date = _parse_single_date(parts[1])

        if start_date > end_date:
            raise ValueError(f"Start date ({parts[0]}) cannot be after end date ({parts[1]})")

        dates = []
        curr = start_date
        while curr <= end_date:
            dates.append((curr.strftime("%Y-%m-%d"), curr.strftime("%Y%m%d")))
            curr += timedelta(days=1)
        return dates
    else:
        run_date = _parse_single_date(date_value)
        return [(run_date.strftime("%Y-%m-%d"), run_date.strftime("%Y%m%d"))]

def retry_delay(attempt: int) -> float:
    return RETRY_BASE_DELAY_SECONDS * (2**attempt)


def append_rows_with_retry(
    worksheet: gspread.Worksheet, rows: list[list[object]], tab_name: str
) -> bool:
    for attempt in range(SHEETS_MAX_RETRIES):
        try:
            worksheet.append_rows(rows, value_input_option="USER_ENTERED")
            return True
        except requests.exceptions.RequestException as exc:
            if attempt == SHEETS_MAX_RETRIES - 1:
                print(
                    f"  Error: Failed writing to '{tab_name}' after {SHEETS_MAX_RETRIES} attempts: {exc}"
                )
                return False

            delay = retry_delay(attempt)
            print(
                f"  Warning: Failed writing to '{tab_name}' (attempt {attempt + 1}/{SHEETS_MAX_RETRIES}): {exc}. "
                f"Retrying in {delay:.0f}s..."
            )
            time.sleep(delay)

    return False


def preflight_session_check(api_date: str) -> None:
    """Validate CleverTap session on the main thread before spawning workers.

    Makes a single lightweight API call. If the session is expired (403),
    refreshes it via Playwright *on the main thread* so that worker threads
    never need to touch Playwright (which is not thread-safe).
    """
    url = f"{CT_BASE_URL}/json/notification/calculateTrend.html"
    # Use the first Day0 campaign as a cheap probe
    probe_id = JOURNEYS.get("Day0", [[("probe", 0)]])[0][1] if JOURNEYS.get("Day0") else 5243
    data = {"id": probe_id, "from": api_date, "to": api_date}

    current_csrf = session_client.cookies.get("csrf", default=CT_CSRF_TOKEN)
    headers = _dashboard_headers(current_csrf)

    needs_refresh = False
    refresh_reason = ""

    try:
        resp = session_client.post(
            url, headers=headers, data=data, params={"uc": "1"}, timeout=15
        )
        if resp.status_code in [401, 403]:
            needs_refresh = True
            refresh_reason = f"session expired (HTTP {resp.status_code})"
        else:
            try:
                payload = resp.json()
            except (ValueError, requests.exceptions.JSONDecodeError):
                needs_refresh = True
                refresh_reason = "response not valid JSON"

            if not needs_refresh and not _has_daily_data(payload):
                needs_refresh = True
                refresh_reason = "campaign endpoint did not return valid daily report data"

    except requests.exceptions.RequestException as exc:
        needs_refresh = True
        refresh_reason = f"network error ({exc})"

    if not needs_refresh:
        print("Pre-flight: session is valid.")
        return

    print(
        f"Pre-flight: {refresh_reason}. "
        "Refreshing session on main thread before starting workers..."
    )

    try:
        refresh_clevertap_session(headed=HEADED_MODE, skip_logout=SKIP_LOGOUT_MODE, manual=MANUAL_MODE)
    except CleverTapAuthError as exc:
        print(
            f"\nFATAL: Pre-flight session refresh failed: {exc}\n"
            "\nThe CleverTap session cookies are expired and automatic login failed.\n"
            "To fix this:\n"
            "  1. Run locally: python clevertap_stats.py --headed --manual --skip-logout\n"
            "  2. Log in manually in the browser window\n"
            "  3. Copy CT_COOKIE, CT_CSRF_TOKEN, and CT_USER_AGENT from your .env file\n"
            "  4. Update the matching GitHub repository secrets together\n"
        )
        sys.exit(1)


def get_todays_stats(campaign_id: int, today_str: str | list[str]) -> dict[str, dict[str, int | str]]:
    global page_instance
    if isinstance(today_str, str):
        api_dates = [today_str]
    else:
        api_dates = today_str

    if USE_OFFICIAL_API:
        return _get_api_client().get_daily_stats(campaign_id, api_dates)

    if HEADED_MODE and page_instance and threading.current_thread() is threading.main_thread():
        try:
            report_url = f"{CT_BASE_URL}/notification/reports.html?id={campaign_id}"
            page_instance.goto(report_url)
            page_instance.wait_for_timeout(2000)

            # If the page got redirected to login, log back in automatically!
            curr_url = page_instance.url
            if "sso.clevertap.com" in curr_url or "google.com" in curr_url:
                print(
                    "Browser session expired/logged out in headed window. Re-authenticating automatically..."
                )
                refresh_clevertap_session(headed=HEADED_MODE, skip_logout=True)
                page_instance.goto(report_url)
                page_instance.wait_for_timeout(2000)
        except Exception:
            pass

    url = f"{CT_BASE_URL}/json/notification/calculateTrend.html"
    data = {"id": campaign_id, "from": min(api_dates), "to": max(api_dates)}
    session_refreshed = False

    for attempt in range(API_MAX_RETRIES):
        try:
            current_csrf = session_client.cookies.get("csrf", default=CT_CSRF_TOKEN)
            headers = _dashboard_headers(current_csrf)
            resp = session_client.post(
                url, headers=headers, data=data, params={"uc": "1"}, timeout=30
            )
            if resp.status_code in [401, 403]:
                if not session_refreshed:
                    print(
                        f"    Warning: CleverTap session expired (HTTP {resp.status_code}). Attempting to refresh session..."
                    )
                    safe_refresh_session(current_csrf)
                    session_refreshed = True
                    continue
                else:
                    raise CleverTapAuthError(
                        f"Session expired (HTTP {resp.status_code}) even after session refresh."
                    )
            resp.raise_for_status()

            try:
                payload = resp.json()
            except (ValueError, requests.exceptions.JSONDecodeError) as exc:
                if not session_refreshed:
                    print(
                        f"    Warning: CleverTap response is not valid JSON. Attempting to refresh session... (Error: {exc})"
                    )
                    safe_refresh_session(current_csrf)
                    session_refreshed = True
                    continue
                else:
                    raise CleverTapAuthError(
                        "CleverTap response is not valid JSON even after session refresh. "
                        f"Status: {resp.status_code}, Content: {resp.text[:500]}"
                    )

            if payload.get("success") is False:
                if not session_refreshed:
                    print(
                        f"    Warning: CleverTap API returned success=false ({payload.get('error')}). Attempting to refresh session..."
                    )
                    safe_refresh_session(current_csrf)
                    session_refreshed = True
                    continue
                else:
                    raise CleverTapAuthError(
                        f"CleverTap API returned success=false ({payload.get('error')}) even after session refresh."
                    )

            daily_data = payload.get("All")
            if not isinstance(daily_data, dict):
                raise Exception(
                    "CleverTap response did not include the expected 'All' date data."
                )

            res = {}
            for api_date in api_dates:
                entry = daily_data.get(api_date)
                if not isinstance(entry, dict):
                    res[api_date] = {
                        "sent": 0,
                        "delivered": 0,
                        "viewed": 0,
                        "clicked": 0,
                    }
                else:
                    res[api_date] = {
                        "sent": entry.get("sent", 0),
                        "delivered": entry.get("delivered", 0),
                        "viewed": entry.get("viewed", 0),
                        "clicked": entry.get("clicked", 0),
                    }
            return res
        except CleverTapAuthError:
            # Propagate critical authentication errors to terminate the script
            raise
        except requests.exceptions.RequestException as exc:
            if attempt == API_MAX_RETRIES - 1:
                print(f"    Warning: Error fetching campaign {campaign_id}: {exc}")
                return {
                    api_date: {
                        "sent": "ERROR",
                        "delivered": "ERROR",
                        "viewed": "ERROR",
                        "clicked": "ERROR",
                    }
                    for api_date in api_dates
                }

            delay = retry_delay(attempt)
            print(
                f"    Warning: Network error for campaign {campaign_id} "
                f"(attempt {attempt + 1}/{API_MAX_RETRIES}): {exc}. Retrying in {delay:.0f}s..."
            )
            time.sleep(delay)
        except Exception as exc:
            print(f"    Warning: Error fetching campaign {campaign_id}: {exc}")
            return {
                api_date: {
                    "sent": "ERROR",
                    "delivered": "ERROR",
                    "viewed": "ERROR",
                    "clicked": "ERROR",
                }
                for api_date in api_dates
            }

    return {
        api_date: {
            "sent": "ERROR",
            "delivered": "ERROR",
            "viewed": "ERROR",
            "clicked": "ERROR",
        }
        for api_date in api_dates
    }


def get_or_create_tab(sheet: gspread.Spreadsheet, tab_name: str) -> gspread.Worksheet:
    try:
        ws = sheet.worksheet(tab_name)
    except gspread.WorksheetNotFound:
        ws = sheet.add_worksheet(title=tab_name, rows=2000, cols=20)
        ws.append_row(SHEET_HEADER)
        print(f"  Created new tab: '{tab_name}'")
        return ws

    first_row = ws.row_values(1)
    if first_row[: len(SHEET_HEADER)] != SHEET_HEADER:
        ws.update("A1:G1", [SHEET_HEADER])

    return ws


def hex_to_rgb(color: str) -> dict[str, float]:
    color = color.lstrip("#")
    return {
        "red": int(color[0:2], 16) / 255,
        "green": int(color[2:4], 16) / 255,
        "blue": int(color[4:6], 16) / 255,
    }


def format_tab(sheet: gspread.Spreadsheet, worksheet: gspread.Worksheet) -> None:
    sheet_id = worksheet.id
    tab_color = hex_to_rgb(TAB_COLORS.get(worksheet.title, "#334155"))
    requests_body = {
        "requests": [
            {
                "updateSheetProperties": {
                    "properties": {
                        "sheetId": sheet_id,
                        "tabColor": tab_color,
                        "gridProperties": {"frozenRowCount": 1},
                    },
                    "fields": "tabColor,gridProperties.frozenRowCount",
                }
            },
            {
                "repeatCell": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": 0,
                        "endRowIndex": 1,
                        "startColumnIndex": 0,
                        "endColumnIndex": len(SHEET_HEADER),
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "backgroundColor": {
                                "red": 0.08,
                                "green": 0.11,
                                "blue": 0.17,
                            },
                            "horizontalAlignment": "CENTER",
                            "textFormat": {
                                "foregroundColor": {"red": 1, "green": 1, "blue": 1},
                                "bold": True,
                            },
                        }
                    },
                    "fields": "userEnteredFormat(backgroundColor,textFormat,horizontalAlignment)",
                }
            },
            {
                "repeatCell": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": 1,
                        "startColumnIndex": 2,
                        "endColumnIndex": len(SHEET_HEADER),
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "horizontalAlignment": "CENTER",
                            "numberFormat": {"type": "NUMBER", "pattern": "0"},
                        }
                    },
                    "fields": "userEnteredFormat(horizontalAlignment,numberFormat)",
                }
            },
            {
                "updateDimensionProperties": {
                    "range": {
                        "sheetId": sheet_id,
                        "dimension": "COLUMNS",
                        "startIndex": 0,
                        "endIndex": len(SHEET_HEADER),
                    },
                    "properties": {"pixelSize": 120},
                    "fields": "pixelSize",
                }
            },
            {
                "updateDimensionProperties": {
                    "range": {
                        "sheetId": sheet_id,
                        "dimension": "COLUMNS",
                        "startIndex": 1,
                        "endIndex": 2,
                    },
                    "properties": {"pixelSize": 240},
                    "fields": "pixelSize",
                }
            },
            {
                "setBasicFilter": {
                    "filter": {
                        "range": {
                            "sheetId": sheet_id,
                            "startRowIndex": 0,
                            "startColumnIndex": 0,
                            "endColumnIndex": len(SHEET_HEADER),
                        }
                    }
                }
            },
        ]
    }

    try:
        sheet.batch_update(requests_body)
    except Exception as exc:
        print(f"  Warning: Could not format '{worksheet.title}': {exc}")


def open_google_sheet() -> gspread.Spreadsheet:
    from google.oauth2.service_account import Credentials

    creds = Credentials.from_service_account_file(
        BASE_DIR / SERVICE_ACCOUNT_FILE,
        scopes=GOOGLE_SCOPES,
    )

    for attempt in range(SHEETS_MAX_RETRIES):
        try:
            client = gspread.authorize(creds)
            client.set_timeout(
                (SHEETS_CONNECT_TIMEOUT_SECONDS, SHEETS_READ_TIMEOUT_SECONDS)
            )
            return client.open_by_key(SHEET_ID)
        except (
            requests.exceptions.RequestException,
            gspread.exceptions.GSpreadException,
        ) as exc:
            if attempt == SHEETS_MAX_RETRIES - 1:
                raise RuntimeError(
                    "Failed connecting to Google Sheets after "
                    f"{SHEETS_MAX_RETRIES} attempts: {exc}"
                ) from exc

            delay = retry_delay(attempt)
            print(
                "Warning: Google Sheets connection failed "
                f"(attempt {attempt + 1}/{SHEETS_MAX_RETRIES}): {exc}. "
                f"Retrying in {delay:.0f}s..."
            )
            time.sleep(delay)


def write_daily_tab(
    sheet: gspread.Spreadsheet,
    tab_name: str,
    campaigns: list[tuple[str, int]],
    dates: list[tuple[str, str]],
    cumulative: bool = False,
) -> bool:
    """Fetch stats and write to sheet. Returns True on success, False on failure."""
    print(f"Journey: {tab_name} ({len(campaigns)} nodes)")
    worksheet = get_or_create_tab(sheet, tab_name)
    rows: list[list[object]] = []
    api_dates = [d[1] for d in dates]

    def fetch_one(node_name: str, campaign_id: int):
        print(f"  Fetching {node_name} (Campaign ID: {campaign_id})...")
        stats = get_todays_stats(campaign_id, api_dates)
        return node_name, campaign_id, stats

    results_map = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
        futures = {
            executor.submit(fetch_one, name, cid): (name, cid)
            for name, cid in campaigns
        }
        for future in concurrent.futures.as_completed(futures):
            name, cid = futures[future]
            try:
                name, cid, stats = future.result()
                results_map[(name, cid)] = stats
            except Exception as exc:
                print(f"  Error fetching {name} ({cid}): {exc}")
                results_map[(name, cid)] = {
                    api_date: {
                        "sent": "ERROR",
                        "delivered": "ERROR",
                        "viewed": "ERROR",
                        "clicked": "ERROR",
                    }
                    for api_date in api_dates
                }

    if cumulative:
        start_sheet, _ = dates[0]
        end_sheet, _ = dates[-1]
        range_label = start_sheet if start_sheet == end_sheet else f"{start_sheet} to {end_sheet}"

        for node_name, campaign_id in campaigns:
            sent_sum = 0
            delivered_sum = 0
            viewed_sum = 0
            clicked_sum = 0
            has_error = False

            for _, api_date in dates:
                stats = (results_map.get((node_name, campaign_id)) or {}).get(api_date) or {
                    "sent": "ERROR",
                    "delivered": "ERROR",
                    "viewed": "ERROR",
                    "clicked": "ERROR",
                }
                if any(stats[k] == "ERROR" for k in ["sent", "delivered", "viewed", "clicked"]):
                    has_error = True
                    break
                try:
                    sent_sum += int(stats["sent"])
                    delivered_sum += int(stats["delivered"])
                    viewed_sum += int(stats["viewed"])
                    clicked_sum += int(stats["clicked"])
                except (ValueError, TypeError):
                    has_error = True
                    break

            if has_error:
                rows.append([range_label, node_name, campaign_id, "ERROR", "ERROR", "ERROR", "ERROR"])
            else:
                rows.append([range_label, node_name, campaign_id, sent_sum, delivered_sum, viewed_sum, clicked_sum])
    else:
        for sheet_date, api_date in dates:
            for node_name, campaign_id in campaigns:
                stats = (results_map.get((node_name, campaign_id)) or {}).get(api_date) or {
                    "sent": "ERROR",
                    "delivered": "ERROR",
                    "viewed": "ERROR",
                    "clicked": "ERROR",
                }
                rows.append(
                    [
                        sheet_date,
                        node_name,
                        campaign_id,
                        stats["sent"],
                        stats["delivered"],
                        stats["viewed"],
                        stats["clicked"],
                    ]
                )

    if any("ERROR" in row[3:] for row in rows):
        print(
            f"  Skipped writing to '{tab_name}' because one or more API calls failed\n"
        )
        return False

    if not append_rows_with_retry(worksheet, rows, tab_name):
        print(
            f"  Skipped writing to '{tab_name}' due to repeated Google Sheets write failures\n"
        )
        return False

    format_tab(sheet, worksheet)
    print(f"  Done: {len(rows)} rows written to '{tab_name}' tab\n")
    return True


def write_prospect_tab(
    sheet: gspread.Spreadsheet,
    tab_name: str,
    campaigns: list[tuple[str, int]],
    dates: list[tuple[str, str]],
    cumulative: bool = False,
) -> bool:
    """Fetch stats and write to sheet. Returns True on success, False on failure."""
    print(f"Tab: {tab_name} ({len(campaigns)} selected campaigns)")
    worksheet = get_or_create_tab(sheet, tab_name)
    rows: list[list[object]] = []
    api_dates = [d[1] for d in dates]

    def fetch_one(campaign_name: str, campaign_id: int):
        print(f"  Fetching {campaign_name} (Campaign ID: {campaign_id})...")
        stats = get_todays_stats(campaign_id, api_dates)
        return campaign_name, campaign_id, stats

    results_map = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
        futures = {
            executor.submit(fetch_one, name, cid): (name, cid)
            for name, cid in campaigns
        }
        for future in concurrent.futures.as_completed(futures):
            name, cid = futures[future]
            try:
                name, cid, stats = future.result()
                results_map[(name, cid)] = stats
            except Exception as exc:
                print(f"  Error fetching {name} ({cid}): {exc}")
                results_map[(name, cid)] = {
                    api_date: {
                        "sent": "ERROR",
                        "delivered": "ERROR",
                        "viewed": "ERROR",
                        "clicked": "ERROR",
                    }
                    for api_date in api_dates
                }

    if cumulative:
        start_sheet, _ = dates[0]
        end_sheet, _ = dates[-1]
        range_label = start_sheet if start_sheet == end_sheet else f"{start_sheet} to {end_sheet}"

        for campaign_name, campaign_id in campaigns:
            sent_sum = 0
            delivered_sum = 0
            viewed_sum = 0
            clicked_sum = 0
            has_error = False

            for _, api_date in dates:
                stats = (results_map.get((campaign_name, campaign_id)) or {}).get(api_date) or {
                    "sent": "ERROR",
                    "delivered": "ERROR",
                    "viewed": "ERROR",
                    "clicked": "ERROR",
                }
                if any(stats[k] == "ERROR" for k in ["sent", "delivered", "viewed", "clicked"]):
                    has_error = True
                    break
                try:
                    sent_sum += int(stats["sent"])
                    delivered_sum += int(stats["delivered"])
                    viewed_sum += int(stats["viewed"])
                    clicked_sum += int(stats["clicked"])
                except (ValueError, TypeError):
                    has_error = True
                    break

            if has_error:
                rows.append([range_label, campaign_name, campaign_id, "ERROR", "ERROR", "ERROR", "ERROR"])
            else:
                rows.append([range_label, campaign_name, campaign_id, sent_sum, delivered_sum, viewed_sum, clicked_sum])
    else:
        for sheet_date, api_date in dates:
            for campaign_name, campaign_id in campaigns:
                stats = (results_map.get((campaign_name, campaign_id)) or {}).get(api_date) or {
                    "sent": "ERROR",
                    "delivered": "ERROR",
                    "viewed": "ERROR",
                    "clicked": "ERROR",
                }
                rows.append(
                    [
                        sheet_date,
                        campaign_name,
                        campaign_id,
                        stats["sent"],
                        stats["delivered"],
                        stats["viewed"],
                        stats["clicked"],
                    ]
                )

    if any("ERROR" in row[3:] for row in rows):
        print(
            f"  Skipped writing to '{tab_name}' because one or more API calls failed\n"
        )
        return False

    if not append_rows_with_retry(worksheet, rows, tab_name):
        print(
            f"  Skipped writing to '{tab_name}' due to repeated Google Sheets write failures\n"
        )
        return False

    format_tab(sheet, worksheet)
    print(f"  Done: {len(rows)} rows written to '{tab_name}' tab\n")
    return True


def parse_tabs_filter(tabs_value: str | None) -> list[str]:
    if not tabs_value:
        return []

    requested = [tab.strip() for tab in tabs_value.split(",") if tab.strip()]
    valid_tabs = list(DAY_GROUPS) + list(CONCIERGE_GROUPS) + list(PROSPECT_GROUPS)
    
    # Create mapping of lowercase name to actual name
    mapping = {tab.lower(): tab for tab in valid_tabs}
    
    matched = []
    unknown = []
    
    for r in requested:
        r_lower = r.lower()
        if r_lower in mapping:
            matched.append(mapping[r_lower])
        else:
            unknown.append(r)

    if unknown:
        available = ", ".join(sorted(valid_tabs))
        raise ValueError(
            f"Unknown tab(s): {', '.join(unknown)}. Available tabs: {available}"
        )

    return matched



def run(
    date_value: str | None = None,
    tabs_value: str | None = None,
    headed: bool = False,
    skip_logout: bool = False,
    manual: bool = False,
    cumulative: bool = False,
) -> None:
    global HEADED_MODE, SKIP_LOGOUT_MODE, MANUAL_MODE, USE_OFFICIAL_API, _official_client
    HEADED_MODE = headed or manual
    SKIP_LOGOUT_MODE = skip_logout
    MANUAL_MODE = manual
    # Interactive browser options select the optional local browser transport.
    USE_OFFICIAL_API = CT_AUTH_MODE == "api" and not (headed or manual)

    validate_config()
    dates_to_run = parse_run_dates(date_value)
    requested_tabs = parse_tabs_filter(tabs_value)
    all_groups = {
        **{name: JOURNEYS[name] for name in DAY_GROUPS},
        **CONCIERGE_GROUPS,
        **PROSPECT_GROUPS,
    }
    tabs_to_run = requested_tabs or list(all_groups)

    if not USE_OFFICIAL_API:
        if not CT_COOKIE or manual:
            refresh_clevertap_session(
                headed=HEADED_MODE, skip_logout=skip_logout, manual=manual
            )
        else:
            init_requests_session()

    start_sheet, start_api = dates_to_run[0]
    end_sheet, end_api = dates_to_run[-1]
    if start_api == end_api:
        print(f"\nCleverTap Daily Stats Pull - {start_sheet}\n")
    else:
        print(f"\nCleverTap Stats Pull - Range: {start_sheet} to {end_sheet}\n")

    print("Connecting to Google Sheets...")
    try:
        sheet = open_google_sheet()
    except RuntimeError as exc:
        print(f"Error: {exc}")
        raise SystemExit(1) from exc

    print("Connected to Google Sheets\n")

    if USE_OFFICIAL_API:
        print("Using official CleverTap APIs; no browser login or session cookies needed.")
        # A fresh client per run prevents reusing today's counts from an earlier run.
        _official_client = CleverTapAPI(CT_ACCOUNT_ID, CT_PASSCODE, CT_API_BASE_URL)
        _official_client.prefetch(
            (campaign_id for name in tabs_to_run for _, campaign_id in all_groups[name]),
            [api_date for _, api_date in dates_to_run],
        )
    else:
        # Browser refresh must run on the main thread before starting writer workers.
        print("Running pre-flight session check...")
        preflight_session_check(end_api)

    failed_tabs: list[str] = []

    for tab_name in tabs_to_run:
        success = False
        if tab_name in DAY_GROUPS:
            success = write_daily_tab(sheet, tab_name, JOURNEYS[tab_name], dates_to_run, cumulative)
        elif tab_name in CONCIERGE_GROUPS:
            success = write_daily_tab(sheet, tab_name, CONCIERGE_GROUPS[tab_name], dates_to_run, cumulative)
        elif tab_name in PROSPECT_GROUPS:
            success = write_prospect_tab(sheet, tab_name, PROSPECT_GROUPS[tab_name], dates_to_run, cumulative)

        if not success:
            failed_tabs.append(tab_name)

    if not requested_tabs and not CONCIERGE_GROUPS:
        print(
            "Concierge campaigns are not configured yet. Add their campaign IDs to CONCIERGE_GROUPS.\n"
        )

    if failed_tabs:
        print(
            f"\nFAILED: The following tabs had errors and were NOT written: "
            f"{', '.join(failed_tabs)}\n"
        )
        sys.exit(1)

    print("All done! Check your Google Sheet.")


if __name__ == "__main__":
    args = parse_args()
    run(
        args.date,
        args.tabs,
        args.headed,
        args.skip_logout,
        args.manual,
        args.cumulative,
    )
