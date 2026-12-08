"""Guided desktop entry point; bootstrap uses only the Python standard library."""
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import venv
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def prepare_python():
    environment = BASE_DIR / ".venv"
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    requirements = BASE_DIR / "requirements.txt"
    fingerprint = hashlib.sha256(requirements.read_bytes()).hexdigest()
    stamp = environment / ".local-setup"
    if not python.exists():
        print("First-time setup: creating a private Python environment...", flush=True)
        venv.EnvBuilder(with_pip=True).create(environment)
    if not stamp.exists() or stamp.read_text() != fingerprint:
        print("Installing packages and Chromium. This can take a few minutes...", flush=True)
        subprocess.run([str(python), "-m", "pip", "install", "--disable-pip-version-check",
                        "-r", str(requirements)], check=True)
        subprocess.run([str(python), "-m", "playwright", "install", "chromium"], check=True)
        stamp.write_text(fingerprint)
    return python


def save_settings(values):
    path = BASE_DIR / ".env"
    lines = path.read_text().splitlines() if path.exists() else []
    remaining = dict(values)
    for index, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if key in values:
            lines[index] = f'{key}="{values[key]}"'
            remaining.pop(key, None)
    lines.extend(f'{key}="{value}"' for key, value in remaining.items())
    path.write_text("\n".join(lines) + "\n")
    path.chmod(0o600)


def configure(stats):
    updates = {}
    if not stats.SHEET_ID:
        while True:
            value = input("Paste the Google Sheet link (or spreadsheet ID): ").strip()
            match = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]+)", value)
            sheet_id = match.group(1) if match else value
            if re.fullmatch(r"[A-Za-z0-9_-]+", sheet_id):
                stats.SHEET_ID = sheet_id
                updates["SHEET_ID"] = sheet_id
                break
            print("Enter a Google Sheets link or spreadsheet ID, not the sheet name.")
    key_path = BASE_DIR / stats.SERVICE_ACCOUNT_FILE
    while True:
        try:
            credentials = json.loads(key_path.read_text())
            if (credentials.get("type") != "service_account"
                    or not credentials.get("client_email") or not credentials.get("private_key")):
                raise ValueError("Not a Google service-account key")
            break
        except (OSError, ValueError, AttributeError):
            print("A Google service-account JSON key is required to write the spreadsheet.")
            value = input("Drag the key file here, or paste its full path, then press Enter: ").strip()
            try:
                parts = [value.strip('"')] if os.name == "nt" else shlex.split(value)
                if len(parts) != 1:
                    raise ValueError("Choose one file")
                source = Path(parts[0]).expanduser()
                candidate = json.loads(source.read_text())
                if (candidate.get("type") != "service_account"
                        or not candidate.get("client_email") or not candidate.get("private_key")):
                    raise ValueError("Not a Google service-account key")
                destination = BASE_DIR / "service_account.json"
                if source.resolve() != destination.resolve():
                    shutil.copyfile(source, destination)
                destination.chmod(0o600)
                stats.SERVICE_ACCOUNT_FILE = "service_account.json"
                updates["SERVICE_ACCOUNT_FILE"] = "service_account.json"
                key_path = destination
            except (OSError, ValueError, AttributeError) as error:
                print(f"Could not use that key: {error}")
    if updates:
        save_settings(updates)
        print(f"\nShare your Google Sheet with {credentials['client_email']} as Editor.")
        input("Press Enter when the sheet is shared: ")


def run_desktop():
    import clevertap_stats as stats

    configure(stats)
    while True:
        date_value = input("Date to fetch [Enter = today; or YYYY-MM-DD]: ").strip() or None
        try:
            stats.parse_run_dates(date_value)
            break
        except ValueError as error:
            print(error)
    print("Tabs: Day0, Day5, Day15, Concierge, WhatsApp, SMS")
    while True:
        tabs = input("Tabs [Enter = all; or comma-separated names]: ").strip() or None
        try:
            stats.parse_tabs_filter(tabs)
            break
        except ValueError as error:
            print(error)
    print("\nLog in only in the browser window. No password or cookie copying is needed.")
    try:
        stats.run(date_value=date_value, tabs_value=tabs, headed=True,
                  skip_logout=True, manual=True)
    finally:
        stats.close_browser_at_exit()


def main():
    os.chdir(BASE_DIR)
    print("\nCleverTap Local Runner\n")
    if sys.version_info < (3, 10):
        print("Install Python 3.10 or newer from https://www.python.org/downloads/ and reopen this launcher.")
        return 1
    if "--ready" not in sys.argv:
        if input("Press Enter to start, or type Q to quit: ").strip().lower() == "q":
            return 0
        python = prepare_python()
        return subprocess.run(
            [str(python), str(Path(__file__).resolve()), "--ready"], check=False
        ).returncode
    run_desktop()
    return 0


if __name__ == "__main__":
    try:
        exit_code = main()
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled. No further work will run.")
        exit_code = 1
    except (Exception, SystemExit) as error:
        print(f"\nRun stopped: {error}")
        print("Review the error above. Reopen the launcher to try again.")
        exit_code = error.code if isinstance(error, SystemExit) and isinstance(error.code, int) else 1
    if "--ready" not in sys.argv:
        try:
            input("\nPress Enter to close this window...")
        except (EOFError, KeyboardInterrupt):
            pass
    sys.exit(exit_code)
