import os
from pathlib import Path
import subprocess


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "privacy_gate.sh"
IDENTITY = ["-c", "user.name=jobhunt dev", "-c", "user.email=dev@example.com"]


def test_privacy_gate_catches_worktree_history_and_gitleaks_hits(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "scripts").mkdir()
    gate = repo / "scripts" / SCRIPT.name
    gate.write_bytes(SCRIPT.read_bytes())
    fixture = repo / "fixture.txt"

    def git(*args):
        subprocess.run(["git", *IDENTITY, *args], cwd=repo, check=True, capture_output=True)

    git("init")
    fixture.write_text("Synthetic history canary\n")
    git("add", "fixture.txt")
    git("commit", "-m", "Add synthetic fixture")
    fixture.write_text("Safe fixture\n")
    git("add", "fixture.txt")
    git("commit", "-m", "Remove synthetic canary")
    fixture.write_text("Synthetic worktree canary\n")

    deny = tmp_path / "deny-list.txt"
    bin_path = tmp_path / "bin"
    bin_path.mkdir()
    gitleaks = bin_path / "gitleaks"
    gitleaks.write_text('#!/bin/sh\nprintf "%s\\n" "$1" >> "$LEAKS_LOG"\nexit "$LEAKS_RESULT"\n')
    gitleaks.chmod(0o755)
    scan_log = tmp_path / "scans.log"

    def run(pattern, *, leaks=0):
        deny.write_text(pattern + "\n")
        return subprocess.run(
            ["bash", str(gate), str(deny)], cwd=tmp_path, capture_output=True, text=True,
            env={**os.environ, "PATH": f"{bin_path}:{os.environ['PATH']}",
                 "LEAKS_LOG": str(scan_log), "LEAKS_RESULT": str(leaks)},
        )

    history = run("synthetic history canary")
    assert history.returncode != 0
    assert "match in local history" in history.stderr
    worktree = run("synthetic worktree canary")
    assert worktree.returncode != 0
    assert "match in tracked working files" in worktree.stderr
    assert "synthetic worktree canary" not in worktree.stderr.lower()
    assert run("absent literal").returncode == 0
    assert set(scan_log.read_text().split()) == {"dir", "git"}
    assert run("absent literal", leaks=1).returncode != 0


def test_quickstart_and_ci_install_development_extra():
    repo = SCRIPT.parents[1]
    command = "pip install -e '.[dev]'"
    for filename in ("README.md", ".github/workflows/test.yml"):
        lines = (repo / filename).read_text().splitlines()
        commands = [line for line in lines if "pip install -e" in line]
        assert commands and all(command in line for line in commands)


def test_client_quickstarts_verify_registration_and_active_session():
    text = (SCRIPT.parents[1] / "README.md").read_text()
    for expected in (
        "claude mcp get jobhunt", "codex mcp get jobhunt", "/chrome", "/mcp",
        "get_stats", "https://example.com", "--home .jobhunt doctor",
    ):
        assert expected in text
    assert text.count('--home "$(pwd)/.jobhunt" mcp') == 2
    assert "If the session has no browser" in text
