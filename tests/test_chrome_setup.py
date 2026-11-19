import json
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from jobhunt import browser_setup
from jobhunt.cli import main


@pytest.mark.parametrize("codex_id", [
    "hehggadaopoacecdllhhajmbjkdcmajg",
    "odlomjlbamekndcpllcnffbgeohgkmjh",
])
def test_cli_and_doctor_detect_chrome_from_disjoint_profiles(tmp_path, monkeypatch, capsys, codex_id):
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(browser_setup.platform, "system", lambda: "Darwin")
    # Use the actual macOS user paths with a synthetic home. Keep the system path
    # checks deterministic when Chrome or another host is installed on the runner.
    real_is_file = browser_setup._is_file
    monkeypatch.setattr(browser_setup, "_is_file", lambda path: home in path.parents and real_is_file(path))
    binary = home / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    binary.parent.mkdir(parents=True)
    binary.touch()
    data = home / "Library/Application Support/Google/Chrome"
    hosts = data / "NativeMessagingHosts"
    hosts.mkdir(parents=True)
    (hosts / "com.anthropic.claude_code_browser_extension.json").write_text("{}")
    (hosts / "com.openai.codexextension.json").write_text("{}")
    (data / "Default/Extensions/fcoeoabgfenejglbffodgkkbkcdhcgfn").mkdir(parents=True)
    (data / "Profile 4/Extensions" / codex_id).mkdir(parents=True)
    app_home = tmp_path / "jobhunt"

    assert main(["--home", str(app_home), "setup"]) == 0
    output = capsys.readouterr().out
    setup = json.loads(output)
    assert setup["platform"] == "macOS"
    assert not setup["best_effort"]
    assert setup["ok"]
    assert setup["chrome"] == "ok"
    assert setup["extensions"]["claude"] == {
        "native_host": "ok",
        "native_hosts": {
            "com.anthropic.claude_browser_extension": "missing",
            "com.anthropic.claude_code_browser_extension": "ok",
        },
        "extension": "ok",
    }
    assert setup["extensions"]["codex"] == {
        "native_host": "ok",
        "native_hosts": {"com.openai.codexextension": "ok"},
        "extension": "ok",
    }
    assert str(tmp_path) not in output
    assert main(["--home", str(app_home), "doctor"]) == 0
    assert json.loads(capsys.readouterr().out)["browser_setup"] == setup
    assert not app_home.exists()


def test_missing_browser_components_show_official_install_step(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_setup.platform, "system", lambda: "Linux")
    monkeypatch.setattr(browser_setup, "_chrome_paths", lambda system, home: (tmp_path, (), (tmp_path,)))
    monkeypatch.setattr(browser_setup.shutil, "which", lambda program: None)
    (tmp_path / "com.openai.codexextension.json").touch()
    (tmp_path / "Profile 1/Extensions/fcoeoabgfenejglbffodgkkbkcdhcgfn").mkdir(parents=True)

    report = browser_setup.check_browser_setup()
    assert report["platform"] == "Linux"
    assert report["best_effort"] and "best effort" in report["scope"]
    assert not report["ok"] and report["chrome"] == "missing"
    assert report["chrome_install_url"] == "https://www.google.com/chrome/"
    claude = report["extensions"]["claude"]
    codex = report["extensions"]["codex"]
    assert claude["native_host"] == "missing" and claude["extension"] == "ok"
    assert codex["native_host"] == "ok" and codex["extension"] == "missing"
    assert claude["install_url"] == "https://chromewebstore.google.com/detail/claude/fcoeoabgfenejglbffodgkkbkcdhcgfn"
    assert codex["install_url"] == "https://chromewebstore.google.com/detail/chatgpt/hehggadaopoacecdllhhajmbjkdcmajg"
    assert claude["install_step"] == codex["install_step"] == (
        "Click Add to Chrome, then sign in to the extension yourself."
    )


def test_windows_checks_the_manifest_registered_by_chrome(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_setup.platform, "system", lambda: "Windows")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(browser_setup.shutil, "which", lambda program: None)
    chrome = tmp_path / "Google/Chrome"
    binary = chrome / "Application/chrome.exe"
    binary.parent.mkdir(parents=True)
    binary.touch()
    (chrome / "User Data/Default/Extensions/hehggadaopoacecdllhhajmbjkdcmajg").mkdir(parents=True)
    manifest = tmp_path / "codex-host.json"
    manifest.touch()

    def open_key(hive, path, *, access):
        if hive == "local_machine" and access == 6 and path == (
            r"SOFTWARE\Google\Chrome\NativeMessagingHosts\com.openai.codexextension"
        ):
            return nullcontext(manifest)
        raise FileNotFoundError(path)

    monkeypatch.setitem(sys.modules, "winreg", SimpleNamespace(
        HKEY_CURRENT_USER="current_user", HKEY_LOCAL_MACHINE="local_machine",
        KEY_READ=4, KEY_WOW64_32KEY=1, KEY_WOW64_64KEY=2,
        REG_SZ=1, REG_EXPAND_SZ=2,
        OpenKey=open_key, QueryValueEx=lambda entry, key: (str(entry), 1),
    ))
    report = browser_setup.check_browser_setup()
    assert report["platform"] == "Windows"
    assert report["best_effort"]
    assert report["chrome"] == "ok"
    assert report["extensions"]["codex"]["native_host"] == "ok"
    assert report["extensions"]["codex"]["extension"] == "ok"
    assert report["extensions"]["claude"]["native_host"] == "missing"
