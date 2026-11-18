"""Explicit installation and local checks for Playwright's browser."""

import subprocess
import sys
from pathlib import Path

from playwright.sync_api import Error, sync_playwright


INSTALL_COMMAND = (sys.executable, "-m", "playwright", "install", "chromium")
INSTALL_FIX = "Ask jobhunt to set up Chromium, or run jobhunt setup-browser in a terminal."


def chromium_installed():
    try:
        with sync_playwright() as playwright:
            return Path(playwright.chromium.executable_path).is_file()
    except (Error, OSError):
        return False


def setup_browser():
    print("Setting up Chromium for jobhunt. The first download can take a few minutes.",
          file=sys.stderr, flush=True)
    result = subprocess.run(INSTALL_COMMAND, stdin=subprocess.DEVNULL, stdout=sys.stderr, check=False)
    if result.returncode:
        raise ValueError("Chromium setup failed. Check your internet connection and try again.")
    print("Chromium setup finished.", file=sys.stderr, flush=True)
    return {"ok": True, "message": "Chromium is ready for jobhunt fill."}
