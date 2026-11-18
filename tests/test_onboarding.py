import asyncio
import os
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from jobhunt.cli import main
from jobhunt.profile import load_profile
from jobhunt.service import JobHunt


def test_profile_setup_and_doctor_over_stdio(tmp_path):
    home = tmp_path / "jobhunt"
    pdf = tmp_path / "chosen resume.pdf"
    pdf.write_bytes(b"%PDF-1.7\n")
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "jobhunt", "--home", str(home), "--resume", str(pdf), "mcp"],
        env={"PLAYWRIGHT_BROWSERS_PATH": str(tmp_path / "no-browsers")},
    )
    answers = {
        "identity.name": "Test Candidate",
        "identity.email": "candidate@example.test",
        "preferences.title_keywords": "robotics, developer",
        "preferences.levels": "intern",
        "preferences.locations": "Remote",
        "education.degree_in_progress": "Bachelor's",
        "education.end": "2028-05",
    }

    async def check():
        async with stdio_client(parameters) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()

                async def call(tool, **args):
                    response = await session.call_tool(tool, args)
                    assert not response.isError, response.content
                    return response.structuredContent

                before = await call("doctor")
                assert before["profile"]["fix"]
                assert before["database"]["fix"]
                assert before["resume_pdf"]["ok"]
                assert before["resume_source"]["fix"]
                assert not before["browser"]["ok"]
                assert "setup-browser" in before["browser"]["fix"]
                assert not home.exists()

                step = await call("setup_profile")
                assert step["field"] == "identity.name"
                assert "password" in step["instructions"]
                premature = await call("setup_profile", action="save")
                assert premature["status"] == "question"
                assert not home.exists()
                assert (await call("setup_profile", action="cancel"))["status"] == "cancelled"
                assert (await call("setup_profile", action="save"))["status"] == "start_required"
                step = await call("setup_profile", action="start")
                visited = []
                while step["status"] == "question":
                    field = step["field"]
                    visited.append(field)
                    assert step["can_skip"]
                    if field == "identity.email":
                        retry = await call("setup_profile", action="answer", field=field, answer="invalid")
                        assert retry["field"] == field
                        assert "email" in retry["fix"]
                    step = await call("setup_profile", action="answer", field=field,
                                      answer=answers.get(field, "skip"))
                assert {"education.gpa", "eeo.gender", "eeo.disability_status"} <= set(visited)
                assert "resume.pdf" not in visited
                assert step["status"] == "confirm_save"
                assert not home.exists()

                saved = await call("setup_profile", action="save")
                assert saved["status"] == "saved"
                profile = load_profile(home / "profile.yaml")
                assert profile["identity"] == {"name": "Test Candidate", "email": "candidate@example.test"}
                assert profile["preferences"]["title_keywords"] == ["robotics", "developer"]
                assert "gpa" not in profile["education"]
                assert profile["eeo"] == {}
                assert profile["resume"] == {}
                if os.name == "posix":
                    assert (home / "profile.yaml").stat().st_mode & 0o777 == 0o600
                after = await call("doctor")
                assert after["profile"]["ok"]
                assert after["database"]["ok"]
                assert after["resume_pdf"]["ok"]

    asyncio.run(asyncio.wait_for(check(), timeout=20))


def test_existing_profile_survives_cancel_and_concurrent_edit(tmp_path):
    from jobhunt.profile.setup import ProfileSetup

    app = JobHunt(tmp_path)
    app.init({"identity": {"name": "Existing Candidate"}})
    wizard = ProfileSetup(app)
    wizard.start()
    wizard.answer("identity.name", "Replacement Candidate")
    wizard.run("cancel", None, None)
    assert app.profile()["identity"]["name"] == "Existing Candidate"

    step = wizard.start()
    while step["status"] == "question":
        step = wizard.answer(step["field"], "skip")
    with app.profile_path.open("a", encoding="utf-8") as stream:
        stream.write("# Saved separately\n")
    import pytest
    with pytest.raises(ValueError, match="changed during setup"):
        wizard.run("save", None, None)
    assert app.profile_path.read_text().endswith("# Saved separately\n")


def test_browser_setup_cli_shows_progress_without_a_download(tmp_path, monkeypatch, capfd):
    monkeypatch.setattr("jobhunt.browser_setup.INSTALL_COMMAND", (
        sys.executable, "-c", "print('Simulated Chromium progress: 50%')",
    ))
    assert main(["--home", str(tmp_path), "setup-browser"]) == 0
    result = capfd.readouterr()
    assert "Simulated Chromium progress: 50%" in result.err
    assert "setup finished" in result.err
    assert '"ok": true' in result.out
