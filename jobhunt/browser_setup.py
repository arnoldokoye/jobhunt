"""Read-only Chrome checks and explicit installation for the fallback browser."""

import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

from playwright.sync_api import Error, sync_playwright


INSTALL_COMMAND = (sys.executable, "-m", "playwright", "install", "chromium")
INSTALL_FIX = "Ask jobhunt to set up Chromium, or run jobhunt setup-browser in a terminal."
_INSTALL_STEP = "Click Add to Chrome, then sign in to the extension yourself."
_CHROME_EXTENSIONS = {
    "claude": {
        "hosts": ("com.anthropic.claude_browser_extension", "com.anthropic.claude_code_browser_extension"),
        "ids": ("fcoeoabgfenejglbffodgkkbkcdhcgfn",),
        "install_url": "https://chromewebstore.google.com/detail/claude/fcoeoabgfenejglbffodgkkbkcdhcgfn",
    },
    "codex": {
        "hosts": ("com.openai.codexextension",),
        "ids": ("hehggadaopoacecdllhhajmbjkdcmajg", "odlomjlbamekndcpllcnffbgeohgkmjh"),
        "install_url": "https://chromewebstore.google.com/detail/chatgpt/hehggadaopoacecdllhhajmbjkdcmajg",
    },
}


def _chrome_paths(system, home):
    if system == "Darwin":
        data = home / "Library/Application Support/Google/Chrome"
        binary = "Google Chrome.app/Contents/MacOS/Google Chrome"
        return data, (Path("/Applications") / binary, home / "Applications" / binary), (
            data / "NativeMessagingHosts", Path("/Library/Google/Chrome/NativeMessagingHosts"),
        )
    if system == "Windows":
        local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData/Local")
        programs = [Path(os.environ[key]) for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432")
                    if os.environ.get(key)]
        return local / "Google/Chrome/User Data", tuple(
            folder / "Google/Chrome/Application/chrome.exe" for folder in (local, *programs)
        ), ()
    if system == "Linux":
        config = Path(os.environ.get("CHROME_CONFIG_HOME") or os.environ.get("XDG_CONFIG_HOME") or home / ".config")
        data = config / "google-chrome"
        return data, (Path("/opt/google/chrome/chrome"),), (
            data / "NativeMessagingHosts", Path("/etc/opt/chrome/native-messaging-hosts"),
        )
    return None, (), ()


def _is_file(path):
    try:
        return path.is_file()
    except OSError:
        return False


def _extension_dirs(data):
    if data is not None:
        try:
            yield from data.glob("*/Extensions")
        except OSError:
            return


def _has_extension(folder):
    try:
        return folder.is_dir()
    except OSError:
        return False


def _windows_has_manifest(host):
    import winreg

    key_path = rf"SOFTWARE\Google\Chrome\NativeMessagingHosts\{host}"
    for key in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
            try:
                with winreg.OpenKey(key, key_path, access=winreg.KEY_READ | view) as entry:
                    manifest, kind = winreg.QueryValueEx(entry, "")
                    if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and _is_file(Path(os.path.expandvars(manifest))):
                        return True
            except OSError:
                continue
    return False


def _status(present):
    return "ok" if present else "missing"


def check_browser_setup():
    """Check standard locations without reading a profile or returning personal paths."""
    system = platform.system()
    data, binaries, native_dirs = _chrome_paths(system, Path.home())
    chrome = any(_is_file(path) for path in binaries)
    if system == "Linux":
        chrome = chrome or bool(shutil.which("google-chrome") or shutil.which("google-chrome-stable"))
    if system == "Windows":
        chrome = chrome or bool(shutil.which("chrome.exe"))
    extension_dirs = tuple(_extension_dirs(data))
    platform_name = "macOS" if system == "Darwin" else system
    report = {
        "platform": platform_name,
        "best_effort": system != "Darwin",
        "chrome": _status(chrome),
        "extensions": {},
        "scope": "Checks for files and folders in standard Chrome locations.",
    }
    if report["best_effort"]:
        report["scope"] = f"{platform_name} detection is best effort. " + report["scope"]
    if not chrome:
        report["chrome_install_url"] = "https://www.google.com/chrome/"
    for agent, info in _CHROME_EXTENSIONS.items():
        hosts = {
            host: _status(_windows_has_manifest(host) if system == "Windows" else
                          any(_is_file(folder / f"{host}.json") for folder in native_dirs))
            for host in info["hosts"]
        }
        installed = any(_has_extension(folder / extension) for folder in extension_dirs for extension in info["ids"])
        host_found = "ok" in hosts.values()
        entry = {"native_host": _status(host_found), "native_hosts": hosts, "extension": _status(installed)}
        if not installed or not host_found:
            entry.update(install_url=info["install_url"], install_step=_INSTALL_STEP)
        report["extensions"][agent] = entry
    report["ok"] = chrome and all(
        entry["native_host"] == entry["extension"] == "ok" for entry in report["extensions"].values()
    )
    return report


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
