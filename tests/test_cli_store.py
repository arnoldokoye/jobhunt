import json
import sqlite3
import subprocess
import sys

import httpx
import pytest

from jobhunt.cli import main
from jobhunt.service import JobHunt
from jobhunt.sources import Job


def test_cli_end_to_end(tmp_path, monkeypatch, capsys):
    home = tmp_path / "jobhunt"

    def run(*args):
        assert main(["--home", str(home), *args]) == 0
        return json.loads(capsys.readouterr().out)

    result = run("init")
    assert (home / "jobs.db").exists()
    assert (home / "profile.yaml").exists()
    assert run("stats")["applications"] == 0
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

    def mock_client(**kwargs):
        return real_client(transport=httpx.MockTransport(public_board), **kwargs)

    monkeypatch.setattr("jobhunt.service.httpx.Client", mock_client)
    jobs = run("find", "--boards", str(boards), "--search", "robotics")
    assert [job["company"] for job in jobs] == ["Acme Robotics"]
    job_id = jobs[0]["id"]
    assert run("rank")[0]["id"] == job_id
    assert run("queue")[0]["id"] == job_id
    fields = tmp_path / "fields.json"
    fields.write_text(json.dumps([{"label": "Full name", "type": "text", "options": []}]))
    assert run("answers", str(fields))[0]["answer"] == "Jordan Rivera"
    assert run("applied", job_id, "--confirmed", "--at", "2026-01-01")["job_id"] == job_id
    assert run("queue") == []
    assert run("outcome", job_id, "oa", "--at", "2026-01-02")["status"] == "oa"
    assert run("stats")["callbacks"] == 1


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
    store.save_score(original, {"score": 60, "vetoes": [], "reasons": []})
    store.save_jobs([job])
    assert len(store.queue()) == 1
    changed = Job(**{**original, "description": "PhD students only."})
    store.save_jobs([changed])
    with pytest.raises(ValueError, match="changed"):
        store.save_score(original, {"score": 60, "vetoes": [], "reasons": []})
    assert store.queue() == []
    app.profile_path.write_text("education: {degree: Bachelor of Science}\n")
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
