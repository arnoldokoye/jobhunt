import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys

import httpx
import pytest

from jobhunt.cli import main
from jobhunt.service import JobHunt
from jobhunt.sources import Job

ATS_FIXTURES = Path(__file__).parent / "fixtures" / "ats"


def test_cli_end_to_end(tmp_path, monkeypatch, capsys):
    home = tmp_path / "jobhunt"

    def run(*args):
        assert main(["--home", str(home), *args]) == 0
        return json.loads(capsys.readouterr().out)

    result = run("init", "--non-interactive")
    assert (home / "jobs.db").exists()
    assert (home / "profile.yaml").exists()
    assert run("stats")["applications"] == 0
    (home / "profile.yaml").write_text(
        "identity: {name: Jordan Rivera}\n"
        "preferences: {title_keywords: [robotics], levels: [intern]}\n"
    )
    assert result["database"] == str(home / "jobs.db")

    boards = tmp_path / "boards.yaml"
    boards.write_text("boards: [{ats: greenhouse, company: Acme Robotics, slug: acme}]")
    real_client = httpx.Client

    def public_board(request):
        assert request.method == "GET"
        assert str(request.url) == "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true"
        return httpx.Response(
            200,
            json={"jobs": [{
                "id": 1,
                "title": "Robotics Intern",
                "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1",
                "location": {"name": "Springfield"},
                "content": "<p>Robotics experience preferred.</p>",
            }]},
        )

    client_calls = []

    def mock_client(**kwargs):
        client_calls.append(kwargs["limits"])
        return real_client(transport=httpx.MockTransport(public_board), **kwargs)

    monkeypatch.setattr("jobhunt.service.httpx.Client", mock_client)
    jobs = run("find", "--boards", str(boards), "--search", "robotics")["jobs"]
    assert client_calls == [httpx.Limits(max_connections=8, max_keepalive_connections=8)]
    assert [job["company"] for job in jobs] == ["Acme Robotics"]
    job_id = jobs[0]["id"]
    assert run("rank")[0]["id"] == job_id
    assert run("queue")["jobs"][0]["id"] == job_id
    fields = tmp_path / "fields.json"
    fields.write_text(json.dumps([{"label": "Full name", "type": "text", "options": []}]))
    assert run("answers", str(fields))[0]["answer"] == "Jordan Rivera"
    assert run("applied", job_id, "--confirmed", "--at", "2026-01-01")["job_id"] == job_id
    queue = run("queue")
    assert queue["jobs"] == []
    assert queue["total"] == 0
    assert run("outcome", job_id, "oa", "--at", "2026-01-02")["status"] == "oa"
    assert run("stats")["callbacks"] == 1


def test_cli_tailor_and_outreach(tmp_path, monkeypatch, capsys):
    def run(*args, exit_code=0):
        assert main(["--home", str(tmp_path), *args]) == exit_code
        captured = capsys.readouterr()
        return json.loads(captured.out) if exit_code == 0 else captured.err

    run("init", "--non-interactive")
    job = Job(
        "job-1", "greenhouse", "Acme Robotics", "Robotics Intern", "Remote",
        "https://job-boards.greenhouse.io/acme/jobs/1", "Required skills\n- Python",
    )
    JobHunt(tmp_path).store.save_jobs([job])
    source = Path(__file__).resolve().parents[1] / "examples/resume.example.md"
    shutil.copyfile(source, tmp_path / "resume.md")
    monkeypatch.setenv("PATH", str(tmp_path))
    result = run("tailor", job.id)
    assert Path(result["markdown"]).parent == tmp_path / "tailored" / job.id
    assert "Jordan Rivera" in Path(result["markdown"]).read_text()
    assert next(row for row in result["keywords"] if row["keyword"] == "Python")["status"] == "covered"
    assert Path(result["html"]).exists()
    assert Path(result["report"]).exists()
    (tmp_path / "profile.yaml").write_text("resume: {source: alternate.md}\n")
    (tmp_path / "resume.md").rename(tmp_path / "alternate.md")
    result = run("tailor", job.id, "--out", str(tmp_path / "custom"))
    assert Path(result["markdown"]).parent == tmp_path / "custom"

    contact = run("contacts", "add", "--name", "Jordan Rivera", "--company", "Acme Robotics",
                  "--kind", "connection", "--job", job.id, "--school", "Example State University",
                  "--profile-url", "https://example.com/jordan", "--mutuals", "Robotics club",
                  "--source", "referral", "--source-url", "https://example.com/referral",
                  "--title", "Engineer", "--note", "Ask about the project.")
    assert {key: contact[key] for key in (
        "school", "profile_url", "mutuals", "source", "source_url", "role", "note",
    )} == {
        "school": "Example State University", "profile_url": "https://example.com/jordan",
        "mutuals": "Robotics club", "source": "referral", "source_url": "https://example.com/referral",
        "role": "Engineer", "note": "Ask about the project.",
    }
    assert run("contacts", "list", "--company", "acme robotics") == [contact]
    contact_id = str(contact["id"])
    assert "confirm" in run("outreach", "log", contact_id, "message", exit_code=1).lower()
    run("outreach", "log", contact_id, "message", "--confirmed", "--at", "2026-01-01")
    assert run("outreach", "due", "--at", "2026-01-05")["due"] == []
    assert run("outreach", "due", "--at", "2026-01-06")["due"][0]["action"] == "follow_up"
    assert run("outreach", "due", "--at", "2026-01-15")["due"][0]["action"] == "close"


def test_module_cli_and_init_preserves_profile(tmp_path):
    command = [sys.executable, "-m", "jobhunt", "--home", str(tmp_path), "init"]
    subprocess.run(command, capture_output=True, check=True, timeout=10)
    profile = tmp_path / "profile.yaml"
    profile.write_text("identity: {}\n")
    subprocess.run(command, capture_output=True, check=True, timeout=10)
    assert profile.read_text() == "identity: {}\n"


def test_store_handles_updates_and_dated_outcomes(tmp_path):
    app = JobHunt(tmp_path)
    app.init()
    store = app.store
    job = Job(
        "job-1", "lever", "Globex", "Robotics Intern", "Springfield",
        "https://jobs.lever.co/globex/job-1", "A robotics internship.", "2026-01-01",
    )
    store.save_jobs([job])
    original = store.get_job(job.id)
    score = {"score": 60, "vetoes": [], "reasons": [], "title_match": True, "level_match": True}
    store.save_score(original, score)
    store.save_jobs([job])
    assert len(store.queue()) == 1
    changed = Job(**{**original, "description": "PhD students only."})
    store.save_jobs([changed])
    with pytest.raises(ValueError, match="changed"):
        store.save_score(original, score)
    assert store.queue() == []
    app.profile_path.write_text("education: {degree_in_progress: Bachelor of Science}\n")
    rank = app.rank_jobs(job.id)[0]
    assert rank["vetoes"]
    assert store.queue() == []
    with pytest.raises(ValueError, match="confirm"):
        store.log_applied(job.id, False)
    with pytest.raises(ValueError, match="before its outcome"):
        store.log_outcome(job.id, "oa")
    logged = store.log_applied(job.url + "/apply?utm_source=demo", True, "2026-01-05")
    assert store.log_applied(job.id, True, "2026-01-06") == logged
    with pytest.raises(ValueError, match="cannot precede"):
        store.log_outcome(job.id, "oa", "2026-01-04")
    store.log_outcome(job.id, "rejected", "2026-01-07")
    store.log_outcome(job.id, "oa", "2026-01-06")
    assert store.stats() == {
        "applications": 1,
        "callbacks": 1,
        "latest_status": {
            "applied": 0, "oa": 0, "phone_screen": 0, "interview": 0,
            "offer": 0, "rejected": 1, "ghosted": 0,
        },
    }
    with sqlite3.connect(tmp_path / "jobs.db") as conn:
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"contacts", "outreach_events"} <= names


def test_init_noninteractive_and_doctor(tmp_path, capsys):
    home = tmp_path / ".jobhunt"

    def run(*args):
        assert main(["--home", str(home), *args]) == 0
        return json.loads(capsys.readouterr().out)

    before = run("doctor")
    assert before["python"]["ok"]
    assert not before["database"]["ok"]
    assert "created during profile setup" in before["database"]["fix"]
    assert not home.exists()
    run("init", "--non-interactive", "--role-family", "software engineering",
        "--role-family", "developer", "--level", "intern", "--level", "co-op", "--location", "NYC",
        "--remote", "--strict-locations", "--degree-in-progress", "Bachelor's", "--graduation-date", "2027-12")
    app = JobHunt(home)
    profile = app.profile()
    assert profile["identity"] == {}
    assert profile["resume"] == {}
    assert profile["preferences"] == {
        "title_keywords": ["software engineering", "developer"], "levels": ["intern", "co-op"],
        "locations": ["NYC", "Remote"], "locations_strict": True,
    }
    assert profile["education"] == {"degree_in_progress": "Bachelor's", "end": "2027-12"}

    report = run("doctor")
    assert report["database"]["ok"]
    assert report["profile"]["missing"] == ["identity.name"]
    assert not report["resume_pdf"]["ok"]
    assert isinstance(report["browser"]["ok"], bool)
    for engine in ("claude", "codex"):
        assert report["mcp"][engine]["registration_hint"] == f"{engine} mcp add jobhunt -- jobhunt mcp"

    app.profile_path.write_text(
        Path("examples/demo_profile.yaml").read_text().replace("resume: {}", "resume: {pdf: resume.pdf}")
    )
    (home / "resume.pdf").write_bytes(b"%PDF-1.7\n")
    report = run("doctor")
    assert report["profile"]["ok"]
    assert report["resume_pdf"]["ok"]


@pytest.mark.parametrize("client", ["claude-desktop", "codex-desktop"])
def test_doctor_reports_registered_client_and_installed_command(tmp_path, monkeypatch, client):
    home = tmp_path / "jobhunt home"
    home.mkdir()
    resume = str(tmp_path / "Jordan Rivera's resume.pdf")
    monkeypatch.setenv("JOBHUNT_CLIENT", client)
    doctor = JobHunt(home, resume).doctor()
    assert doctor["mcp"] == {"status": "connected in this app", "client": client}
    assert "mcp add" not in json.dumps(doctor)
    assert "created during profile setup" in doctor["database"]["fix"]
    if os.name != "nt":
        assert shlex.split(doctor["full_search_command"]) == [
            str(Path(sys.executable).absolute()), "-m", "jobhunt", "--home", str(home),
            "--resume", resume, "find", "--full", "--time-budget", "900",
        ]


def test_doctor_distinguishes_read_only_folder_from_corrupt_database(tmp_path, monkeypatch):
    app = JobHunt(tmp_path)
    access = os.access
    with monkeypatch.context() as mock:
        mock.setattr(os, "access", lambda path, flags: (
            False if path == tmp_path and flags & os.W_OK else access(path, flags)
        ))
        assert "not writable" in app.doctor()["database"]["fix"]

    app.store.path.write_text("invented corrupt database")
    result = app.doctor()["database"]
    assert not result["ok"]
    assert "not writable" not in result["fix"]


def test_init_interactive_prompts(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    replies = iter(["software engineering, developer", "student", "intern, co-op", "NYC, Remote",
                    "Bachelor's", "2027-12"])
    monkeypatch.setattr("builtins.input", lambda: next(replies))
    assert main(["--home", str(tmp_path), "init"]) == 0
    stderr = capsys.readouterr().err
    for prompt in ("Role families", "Level", "Locations", "Degree in progress", "Expected graduation"):
        assert prompt in stderr
    profile = JobHunt(tmp_path).profile()
    assert profile["preferences"]["title_keywords"] == ["software engineering", "developer"]
    assert profile["preferences"]["levels"] == ["intern", "co-op"]
    assert profile["preferences"]["locations"] == ["NYC", "Remote"]
    assert profile["education"]["end"] == "2027-12"


def test_queue_applies_match_floor_during_and_after_setup(tmp_path):
    app = JobHunt(tmp_path)
    app.init()
    app.store.save_jobs([
        Job("old", "lever", "Globex", "Software Engineering Intern", "Remote",
            "https://jobs.lever.co/globex/old", "Python", "2027-01-01"),
        Job("new", "lever", "Globex", "Marketing Lead", "Paris",
            "https://jobs.lever.co/globex/new", "", "2027-01-02"),
    ])
    queue = app.get_queue()
    assert queue["heading"] == "Ranked postings (setup incomplete)"
    assert "preferences.title_keywords" in queue["banner"]
    assert queue["jobs"] == []
    assert queue["hidden_below_bar"] == 0
    rankings = app.rank_jobs()
    assert all(item["score"] == 0 for item in rankings)
    assert all("unknown: set preferences.title_keywords in profile" in item["reasons"] for item in rankings)
    assert app.get_queue()["hidden_below_bar"] == 2
    app.profile_path.write_text(Path("examples/demo_profile.yaml").read_text())
    app.rank_jobs()
    queue = app.get_queue()
    assert queue["heading"] == "Ranked postings"
    assert queue["total"] == queue["hidden_below_bar"] == 1
    assert [row["id"] for row in queue["jobs"]] == ["old"]
    assert queue["jobs"][0]["ranking"]["reasons"]


def test_cli_find_filters_limits_and_reports_failures(tmp_path, monkeypatch, capsys):
    app = JobHunt(tmp_path)
    app.init()
    boards = tmp_path / "boards.yaml"
    boards.write_text("""boards:
- {ats: ashby, company: Globex, slug: ashby}
- {ats: greenhouse, company: Globex, slug: first}
- {ats: greenhouse, company: Globex, slug: second}
- {ats: greenhouse, company: Globex, slug: third}
""")
    real_client = httpx.Client
    calls = []

    def request(req):
        assert req.method == "GET"
        assert 0 < req.extensions["timeout"]["read"] <= 5
        slug = req.url.path.split("/")[-2]
        calls.append(slug)
        if slug == "first":
            return httpx.Response(500)
        return httpx.Response(200, json={"jobs": []})

    monkeypatch.setattr("jobhunt.service.httpx.Client", lambda **kwargs: real_client(
        transport=httpx.MockTransport(request), **kwargs
    ))
    assert main(["--home", str(tmp_path), "find", "--boards", str(boards), "--ats", "greenhouse",
                 "--limit-boards", "2", "--workers", "2", "--board-timeout", "6",
                 "--time-budget", "5"]) == 0
    output = capsys.readouterr()
    assert sorted(calls) == ["first", "second"]
    assert "Boards refreshed: 2/2" in output.err
    assert "1 failed" in output.err
    result = json.loads(output.out)
    assert result["summary"] in output.err
    assert result["boards"] == {
        "complete": 1, "filtered": 0, "partial": 0, "failed": 1, "gone": 0,
        "skipped_gone": 0, "skipped_recent": 0,
    }
    assert result["issues"][0]["slug"] == "first"


def test_cli_gone_boards_are_reported_and_skipped_before_the_limit(tmp_path, monkeypatch, capsys):
    JobHunt(tmp_path).init()
    catalog = tmp_path / "boards.yaml"
    original = """boards:
- {ats: ashby, company: Old Ashby, slug: closed}
- {ats: greenhouse, company: Old Greenhouse, slug: closed}
- {ats: lever, company: Old Lever, slug: closed}
- {ats: greenhouse, company: Acme Robotics, slug: acme-robotics}
"""
    catalog.write_text(original)
    dead = json.loads((ATS_FIXTURES / "gone_responses.json").read_text())
    active = json.loads((ATS_FIXTURES / "greenhouse.json").read_text())
    hosts = {"api.ashbyhq.com": "ashby", "boards-api.greenhouse.io": "greenhouse", "api.lever.co": "lever"}
    calls = []
    real_client = httpx.Client

    def respond(request):
        provider = hosts[request.url.host]
        slug = request.url.path.split("/")[-2 if provider == "greenhouse" else -1]
        calls.append((provider, slug))
        if slug == "closed":
            return httpx.Response(**dead[provider])
        assert (provider, slug) == ("greenhouse", "acme-robotics")
        return httpx.Response(200, json=active)

    monkeypatch.setattr("jobhunt.service.httpx.Client", lambda **kwargs: real_client(
        transport=httpx.MockTransport(respond), **kwargs,
    ))

    def run(*args):
        assert main(["--home", str(tmp_path), *args]) == 0
        return json.loads(capsys.readouterr().out)

    found = run("find", "--boards", str(catalog))
    assert found["boards"]["gone"] == 3
    assert found["boards"]["failed"] == 0
    assert [issue["reason"] for issue in found["issues"]] == ["HTTP 404"] * 3
    assert sorted(calls) == [("ashby", "closed"), ("greenhouse", "acme-robotics"),
                             ("greenhouse", "closed"), ("lever", "closed")]
    gone = run("boards", "--gone")
    assert [(row["ats"], row["slug"], row["status"]) for row in gone] == [
        (provider, "closed", "gone") for provider in sorted(dead)
    ]
    assert all(row["reason"] == "HTTP 404" for row in gone)

    calls.clear()
    found = run("find", "--boards", str(catalog), "--limit-boards", "1")
    assert found["boards"]["skipped_gone"] == 3
    assert found["boards"]["gone"] == 0
    assert found["boards"]["complete"] == 1
    assert calls == [("greenhouse", "acme-robotics")]
    calls.clear()
    assert run("find", "--boards", str(catalog), "--ats", "ashby")["boards"]["skipped_gone"] == 1
    assert calls == []
    assert catalog.read_text() == original


def test_cli_queue_reports_filtered_total_before_limiting_fixture_postings(tmp_path, monkeypatch, capsys):
    app = JobHunt(tmp_path)
    app.init({"preferences": {"title_keywords": ["robotics"], "levels": ["intern"]}})
    catalog = tmp_path / "boards.yaml"
    catalog.write_text("boards: [{ats: greenhouse, company: Acme Robotics, slug: acme-robotics}]")
    [posting] = json.loads((ATS_FIXTURES / "greenhouse.json").read_text())["jobs"]
    rows = [
        {**posting, "title": "Robotics Engineering Intern", "id": index,
         "absolute_url": f"https://boards.greenhouse.io/acme-robotics/jobs/{index}"}
        for index in range(1, 56)
    ]
    real_client = httpx.Client
    monkeypatch.setattr("jobhunt.service.httpx.Client", lambda **kwargs: real_client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"jobs": rows})), **kwargs,
    ))

    def run(*args):
        assert main(["--home", str(tmp_path), *args]) == 0
        return json.loads(capsys.readouterr().out)

    found = run("find", "--boards", str(catalog))["jobs"]
    run("rank")
    app.log_applied(found[0]["id"], True)
    page = run("queue")
    expanded = run("queue", "--limit", "60")
    assert page["total"] == expanded["total"] == 54
    assert len(page["jobs"]) == 50
    assert len(expanded["jobs"]) == 54
    assert page["jobs"] == expanded["jobs"][:50]
