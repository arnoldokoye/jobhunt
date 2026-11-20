import asyncio
import os
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from test_resume_import import _write_pdf

from jobhunt.cli import main
from jobhunt.profile import load_profile
from jobhunt.profile.setup import APPLICATION_QUESTIONS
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
        "identity.name": "Jordan Rivera",
        "identity.email": "jordan.rivera@example.test",
        "preferences.title_keywords": "robotics, developer, co-op",
        "preferences.levels": "intern, co-op, new grad",
        "preferences.locations": "Remote",
        "preferences.locations_strict": "yes",
        "education.degree_in_progress": "Bachelor's",
        "education.end": "2028-05",
        "skills": "Robotics, Python",
        "links.linkedin": "https://linkedin.com/in/jordan-rivera-example",
        "links.github": "https://github.com/jordan-rivera-example",
        "links.website": "https://jordan.example.test",
        "work_authorization.US.authorized": "yes",
        "work_authorization.US.needs_sponsorship": "no",
        "standing_answers.on_site_or_hybrid": "yes",
        "standing_answers.relocation": "no",
        "standing_answers.how_heard": "YES",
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
                assert before["forms_will_ask"]["missing"] == [field for field, _ in APPLICATION_QUESTIONS]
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
                    if field == "standing_answers.how_heard":
                        assert step["question"] == (
                            "For 'How did you hear about us?', answer from where jobhunt found the posting "
                            "(usually the company's careers page)? Say yes, or type a fixed answer."
                        )
                    step = await call("setup_profile", action="answer", field=field,
                                      answer=answers.get(field, "skip"))
                assert {"education.gpa", "eeo.gender", "eeo.disability_status"} <= set(visited)
                assert "resume.pdf" not in visited
                assert "resume.import" in visited
                assert {field for field, _ in APPLICATION_QUESTIONS} <= set(visited)
                assert step["status"] == "confirm_save"
                assert (home / "setup_draft.yaml").is_file()
                assert not (home / "profile.yaml").exists()
                assert not (home / "jobs.db").exists()
                if os.name == "posix":
                    assert (home / "setup_draft.yaml").stat().st_mode & 0o777 == 0o600

                saved = await call("setup_profile", action="save")
                assert saved["status"] == "saved"
                assert saved["moved_to_levels"] == ["co-op"]
                assert not (home / "setup_draft.yaml").exists()
                profile = load_profile(home / "profile.yaml")
                assert profile["identity"] == {"name": "Jordan Rivera", "email": "jordan.rivera@example.test"}
                assert profile["preferences"]["title_keywords"] == ["robotics", "developer"]
                assert profile["preferences"]["levels"] == ["intern", "co-op", "new grad"]
                assert profile["preferences"]["locations_strict"] is True
                assert profile["skills"] == ["Robotics", "Python"]
                assert profile["work_authorization"]["US"] == {"authorized": True, "needs_sponsorship": False}
                assert profile["standing_answers"] == {
                    "on_site_or_hybrid": True, "relocation": False, "how_heard_from_source": True,
                }
                assert profile["links"] == {key.split(".")[1]: value for key, value in answers.items()
                                            if key.startswith("links.")}
                assert "gpa" not in profile["education"]
                assert profile["eeo"] == {}
                assert profile["resume"] == {"pdf": str(pdf)}
                if os.name == "posix":
                    assert (home / "profile.yaml").stat().st_mode & 0o777 == 0o600
                after = await call("doctor")
                assert after["profile"]["ok"]
                assert after["database"]["ok"]
                assert after["resume_pdf"]["ok"]
                field = "standing_answers.sms_consent"
                assert after["forms_will_ask"]["missing"] == [field]
                assert field in (await call("setup_profile", action="missing"))["fields"]
                step = await call("setup_profile", action="edit", field=field)
                assert step["field"] == field and step["current_value"] is None
                step = await call("setup_profile", action="answer", field=field, answer="no")
                assert step["status"] == "confirm_save" and step["value"] is False
                assert field in (await call("setup_profile", action="missing"))["fields"]
                assert (await call("setup_profile", action="save"))["status"] == "saved"
                assert (await call("doctor"))["forms_will_ask"]["missing"] == []
                step = await call("setup_profile", action="edit", field=field)
                assert step["current_value"] is False
                await call("setup_profile", action="cancel")

    asyncio.run(asyncio.wait_for(check(), timeout=20))


def test_setup_resumes_after_stdio_restart_with_pending_pdf_preview(tmp_path):
    home = tmp_path / "jobhunt"
    pdf = tmp_path / "chosen resume.pdf"
    _write_pdf(pdf, (
        "Jordan Rivera", "jordan.rivera@example.test",
        "linkedin.com/in/jordan-rivera-example | github.com/jordan-rivera-example",
        "https://jordan.example.test | https://jordan-legacy.example.test",
        "Education", "Example State University",
        "Technical Skills", "Languages: Python, SQL", "Tools: Git, python, C++",
    ))
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "jobhunt", "--home", str(home), "--resume", str(pdf), "mcp"],
    )

    async def setup(session, **args):
        response = await session.call_tool("setup_profile", args)
        assert not response.isError, response.content
        return response.structuredContent

    async def check():
        async with stdio_client(parameters) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                step = await setup(session)
                assert step["field"] == "identity.name"
                while step["field"] != "resume.import":
                    field = step["field"]
                    step = await setup(session, action="answer", field=field,
                                       answer="Jordan Rivera" if field == "identity.name" else "skip")
                assert step["pdf_path"] == str(pdf)
                step = await setup(session, action="answer", field=step["field"], answer="yes")
                assert step["field"] == "resume.confirm_import"
                assert "Python, SQL" in step["preview"]["preview"]["untrusted"]["text"]
                assert "confirm_token" not in step["preview"]
                assert not (home / "resume.md").exists()

        async with stdio_client(parameters) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                step = await setup(session)
                assert step["status"] == "resume_or_restart"
                assert step["options"] == ["resume", "restart"]
                step = await setup(session, action="resume")
                assert step["field"] == "resume.confirm_import"
                assert not (home / "resume.md").exists()
                step = await setup(session, action="answer", field=step["field"], answer="yes")
                assert step["field"] == "skills"
                assert [skill["untrusted"]["text"] for skill in step["suggested_skills"]] == [
                    "Python", "SQL", "Git", "C++",
                ]
                assert (home / "resume.md").exists()
                step = await setup(session, action="answer", field=step["field"], answer="Python, Git")
                assert step["field"] == "links.linkedin"
                assert step["current_value"] == "https://linkedin.com/in/jordan-rivera-example"
                while step["status"] == "question":
                    field = step["field"]
                    step = await setup(session, action="answer", field=field,
                                       answer="https://edited.example.test" if field == "links.website" else "skip")
                assert step["status"] == "confirm_save"
                assert (await setup(session, action="save"))["status"] == "saved"

    asyncio.run(asyncio.wait_for(check(), timeout=20))
    profile = load_profile(home / "profile.yaml")
    assert profile["identity"]["name"] == "Jordan Rivera"
    assert profile["resume"] == {"pdf": str(pdf), "source": "resume.md"}
    assert profile["links"] == {
        "linkedin": "https://linkedin.com/in/jordan-rivera-example",
        "github": "https://github.com/jordan-rivera-example",
        "website": "https://edited.example.test",
    }
    assert profile["skills"] == ["Python", "Git"]
    assert not (home / "setup_draft.yaml").exists()


def test_setup_can_restart_saved_draft(tmp_path):
    from jobhunt.profile.setup import ProfileSetup

    app = JobHunt(tmp_path)
    wizard = ProfileSetup(app)
    wizard.start()
    wizard.answer("identity.name", "Jordan Rivera")

    replacement = ProfileSetup(app)
    assert replacement.start()["status"] == "resume_or_restart"
    assert replacement.run("restart", None, None)["field"] == "identity.name"
    assert not replacement.draft_path.exists()
    assert replacement.draft["identity"] == {}


def test_setup_resumes_single_field_edit(tmp_path):
    from jobhunt.profile.setup import ProfileSetup

    field = "standing_answers.how_heard"
    app = JobHunt(tmp_path)
    app.init({"standing_answers": {"how_heard": "Company website", "relocation": False}})
    wizard = ProfileSetup(app)
    assert wizard.run("edit", field, None)["current_value"] == "Company website"
    wizard = ProfileSetup(app)
    assert wizard.run("resume", None, None)["field"] == field
    assert wizard.answer(field, "Job board")["status"] == "confirm_save"
    wizard = ProfileSetup(app)
    assert wizard.run("resume", None, None)["value"] == "Job board"
    assert app.profile()["standing_answers"]["how_heard"] == "Company website"
    assert wizard.run("save", None, None)["status"] == "saved"
    assert app.profile()["standing_answers"] == {"how_heard": "Job board", "relocation": False}
    assert wizard.run("edit", field, None)["current_value"] == "Job board"
    assert wizard.answer(field, "yes")["value"] is True
    assert wizard.run("save", None, None)["status"] == "saved"
    assert app.profile()["standing_answers"] == {"how_heard_from_source": True, "relocation": False}


def test_link_edit_suggests_only_the_requested_missing_imported_link(tmp_path):
    from jobhunt.profile.setup import ProfileSetup

    app = JobHunt(tmp_path)
    app.init()
    (tmp_path / "resume.md").write_text(
        "# Jordan Rivera\nhttps://jordan.example.test | github.com/jordan-rivera-example\n", encoding="utf-8",
    )
    wizard = ProfileSetup(app)
    field = "links.github"
    step = wizard.run("edit", field, None)
    assert step["current_value"] is None
    assert step["suggested_value"] == "https://github.com/jordan-rivera-example"
    assert wizard.answer(field, step["suggested_value"])["status"] == "confirm_save"
    assert app.profile()["links"] == {}
    assert wizard.run("save", None, None)["status"] == "saved"
    assert app.profile()["links"] == {"github": step["suggested_value"]}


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
    wizard = ProfileSetup(app)
    assert wizard.start()["status"] == "resume_or_restart"
    assert wizard.run("resume", None, None)["status"] == "confirm_save"
    with app.profile_path.open("a", encoding="utf-8") as stream:
        stream.write("# Saved separately\n")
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
