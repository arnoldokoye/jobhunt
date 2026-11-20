import json
import os
import subprocess
import sys
from contextlib import contextmanager
from queue import Queue
from threading import Thread
from time import monotonic, sleep

import httpx
import pytest
import yaml

from jobhunt import service
from jobhunt.search_runs import foreground_search, search_status, start_search
from jobhunt.sources import Job


def _wait_for(check, timeout=10):
    deadline = monotonic() + timeout
    while not (result := check()):
        if monotonic() >= deadline:
            pytest.fail("Timed out waiting for local discovery progress")
        sleep(0.025)
    return result


@contextmanager
def _stdio_server(home, env):
    with subprocess.Popen(
        [sys.executable, "-m", "jobhunt", "--home", str(home), "mcp"],
        env=env, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as process:
        replies = Queue()

        def read():
            for line in process.stdout:
                replies.put(json.loads(line))
            replies.put({})

        reader = Thread(target=read, daemon=True)
        reader.start()

        def send(record):
            process.stdin.write(json.dumps({"jsonrpc": "2.0", **record}) + "\n")
            process.stdin.flush()

        def request(identifier, method, params, timeout=10):
            send({"id": identifier, "method": method, "params": params})
            end = monotonic() + timeout
            while monotonic() < end:
                reply = replies.get(timeout=max(0.01, end - monotonic()))
                assert reply, "MCP server exited"
                if reply.get("id") == identifier:
                    assert "error" not in reply, reply
                    return reply["result"]
            pytest.fail(f"MCP request {method} timed out")

        def call(identifier, tool, arguments=None, timeout=10):
            result = request(identifier, "tools/call", {"name": tool, "arguments": arguments or {}}, timeout)
            assert not result.get("isError"), result.get("content")
            return result["structuredContent"]

        try:
            request(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "offline test", "version": "1"}})
            send({"method": "notifications/initialized"})
            yield process, call
        finally:
            process.kill()
            process.wait(timeout=5)
            reader.join(timeout=5)


def test_detached_search_persists_each_board_and_survives_mcp_restart(tmp_path, monkeypatch):
    app = service.JobHunt(tmp_path / "home")
    app.init({
        "preferences": {"levels": ["intern"], "title_keywords": ["software engineer intern", "data science intern"],
                        "locations": ["Remote"]},
        "education": {"degree_in_progress": "Bachelor's", "end": "2027-12"},
    })
    app.store.save_jobs([Job(
        "stored-payroll", "greenhouse", "Invented Toolworks", "Payroll Intern", "Remote",
        "https://example.com/jobs/payroll", "",
    )])
    catalog = tmp_path / "boards.yaml"
    catalog.write_text(yaml.safe_dump({"boards": [
        {"ats": "greenhouse", "company": company, "slug": slug}
        for slug, company in (("orbit", "Orbit Robotics"), ("fern", "Fern Systems"))
    ]}))
    # Deny outbound sockets even if installing the transport mock fails.
    (tmp_path / "sitecustomize.py").write_text('''
import os
import sys

def no_network(event, args):
    if event in {"socket.getaddrinfo", "socket.connect"}:
        raise AssertionError("Outbound sockets are disabled in this fixture")

sys.addaudithook(no_network)
try:
    import mock_discovery_http
except BaseException:
    os._exit(77)
''')
    (tmp_path / "mock_discovery_http.py").write_text('''
import os
from pathlib import Path
import time
import httpx
from jobhunt import service
from jobhunt.sources import load_boards

original = httpx.Client
fixture = Path(os.environ["JOBHUNT_TEST_FIXTURE"])
service.load_boards = lambda path: load_boards(fixture / "boards.yaml")

def respond(request):
    assert request.url.host == "boards-api.greenhouse.io"
    board = request.url.path.split("/")[-2]
    assert board in {"orbit", "fern"}
    if board == "fern":
        (fixture / "fern_started").touch()
        deadline = time.monotonic() + 20
        while not (fixture / "release").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (fixture / "release").exists()
    identifier = 12 if board == "orbit" else 13
    title = "Robotics Intern" if board == "orbit" else "Software Engineering Intern"
    jobs = [{
        "id": identifier, "title": title, "location": {"name": "Remote"},
        "absolute_url": f"https://job-boards.greenhouse.io/{board}/jobs/{identifier}",
        "updated_at": "2026-11-18T00:00:00Z", "content": "Build test rigs."
    }]
    if board == "fern":
        jobs.append({**jobs[0], "id": 14, "title": "Data Analyst Intern",
                     "absolute_url": "https://job-boards.greenhouse.io/fern/jobs/14"})
    return httpx.Response(200, json={"jobs": jobs})

httpx.Client = lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs)

refresh_scores = service.JobHunt.refresh_scores
find_jobs = service.JobHunt.find_jobs

def offline_rescore(self):
    if (fixture / "expect_rescore").exists():
        (fixture / "rescore_started").touch()
        deadline = time.monotonic() + 10
        while not (fixture / "release_rescore").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (fixture / "release_rescore").exists()
    return refresh_scores(self)

def discovery_only(self, *args, **kwargs):
    assert not (fixture / "expect_rescore").exists(), "Profile save tried to discover postings"
    return find_jobs(self, *args, **kwargs)

service.JobHunt.find_jobs = discovery_only
service.JobHunt.refresh_scores = offline_rescore
''')
    env = {**os.environ, "PYTHONPATH": str(tmp_path), "JOBHUNT_TEST_FIXTURE": str(tmp_path)}
    subprocess.run(
        [sys.executable, "-c", "import sys; assert 'mock_discovery_http' in sys.modules"],
        env=env, check=True, timeout=5,
    )
    try:
        with _stdio_server(app.home, env) as (server, call):
            before = monotonic()
            started = call(2, "find_jobs", {
                "workers": 1, "time_budget": 25,
            }, timeout=5)
            assert monotonic() - before < 5
            assert "jobs" not in started
            run_id = started["run_id"]
            _wait_for(lambda: (tmp_path / "fern_started").exists())
            _wait_for(lambda: len(app.store.jobs()) == 2)
            running = call(3, "search_status", {"run_id": run_id})
            assert running["jobs_found"] == running["boards_done"] == 1
            assert running["per_ats"]["greenhouse"]["boards_planned"] == 2
            assert not running["finished"]
            assert running["jobs"] == []
            assert call(4, "find_jobs")["run_id"] == run_id
            worker_pid = json.loads((app.home / "search.lock").read_text())["pid"]
            assert worker_pid != server.pid
            server.kill()
            server.wait(timeout=5)

        with _stdio_server(app.home, env) as (_, call):
            still_running = call(2, "search_status")
            assert still_running["run_id"] == run_id
            assert not still_running["finished"]
            (tmp_path / "release").touch()
            sequence = iter(range(3, 1000))

            def completed():
                status = call(next(sequence), "search_status", {"run_id": run_id, "limit": 1})
                return status if status["finished"] else None

            final = _wait_for(completed)
            assert final["state"] == "completed", final
            assert final["last_error"] is None
            assert final["jobs_found"] == 3
            assert final["boards_done"] == 2
            assert final["total"] == 2
            assert final["hidden_below_bar"] == 1
            assert final["next"] == 1
            [first] = final["jobs"]
            assert first["title"]["untrusted"]["text"] == "Software Engineering Intern"
            assert first["first_seen"] is not None
            next_page = call(next(sequence), "search_status", {"offset": final["next"], "limit": 1})
            assert next_page["next"] is None
            assert next_page["jobs"][0]["title"]["untrusted"]["text"] == "Data Analyst Intern"
            assert next_page["total"] == 2 and next_page["hidden_below_bar"] == 1
            queue = call(next(sequence), "get_queue", {"limit": 1})
            assert queue["total"] == 2 and queue["hidden_below_bar"] == 2
            assert queue["next"] == 1
            assert queue["jobs"][0]["id"] == first["id"]
            ranking = call(next(sequence), "rank_jobs")
            assert ranking["total"] == 4 and ranking["unscored"] == 0
            assert not ranking["scores_stale"]
            _wait_for(lambda: json.loads((app.home / "search.lock").read_text())["pid"] is None)

            profile = app.profile()
            profile["preferences"]["title_keywords"] = ["payroll"]
            (tmp_path / "expect_rescore").touch()
            for key in ("PYTHONPATH", "JOBHUNT_TEST_FIXTURE"):
                monkeypatch.setenv(key, env[key])
            # The active lock defers the save's worker until its holder releases it.
            with foreground_search(app):
                saved = app.save_profile(profile, original=app.profile_path.read_bytes())
                assert saved["rescore"]["state"] == "queued"
                assert not (tmp_path / "rescore_started").exists()
            _wait_for(lambda: (tmp_path / "rescore_started").exists())
            stale = call(next(sequence), "rank_jobs")
            assert stale["scores_stale"] and stale["unscored"] == 4 and stale["total"] == 0
            queue = call(next(sequence), "get_queue")
            assert queue["jobs"] == [] and queue["total"] == queue["hidden_below_bar"] == 0
            assert queue["scores_stale"] and queue["unscored"] == 4
            assert "Scores are out of date for 4 postings" in queue["banner"] == stale["banner"]
            updated = call(next(sequence), "search_status")
            assert updated["kind"] == "rescore" and updated["state"] == "ranking"
            (tmp_path / "release_rescore").touch()

            def rescored():
                status = call(next(sequence), "search_status", {"run_id": updated["run_id"]})
                return status if status["finished"] else None

            second_run = _wait_for(rescored)
            assert second_run["state"] == "completed" and second_run["jobs_found"] == 0
            assert second_run["postings_rescored"] == 4 and second_run["boards_done"] == 0
            queue = call(next(sequence), "get_queue")
            assert [job["id"] for job in queue["jobs"]] == ["stored-payroll"]
            assert queue["hidden_below_bar"] == 3
            refreshed = call(next(sequence), "rank_jobs")
            assert not refreshed["scores_stale"] and refreshed["unscored"] == 0
    finally:
        # Unblock the mock even if an assertion fails so the detached test worker can exit.
        (tmp_path / "release").touch()
        (tmp_path / "release_rescore").touch()


@pytest.mark.parametrize("refresh_hours", [0, 24])
def test_small_batches_rotate_across_every_ats(tmp_path, monkeypatch, refresh_hours):
    targets = [
        {"ats": ats, "company": f"Invented {i}", "slug": f"board{i}" + ("/wd1/Careers" if ats == "workday" else "")}
        for ats in ("greenhouse", "lever", "ashby", "workday") for i in range(4)
    ]
    requested = []
    hosts = {"boards-api.greenhouse.io": "greenhouse", "api.lever.co": "lever", "api.ashbyhq.com": "ashby"}

    def respond(request):
        ats = hosts.get(request.url.host, "workday")
        slug = request.url.host.split(".")[0] + "/wd1/Careers" if ats == "workday" else next(
            segment for segment in request.url.path.split("/") if segment.startswith("board") and segment != "boards"
        )
        requested.append((ats, slug))
        payload = {"total": 0, "jobPostings": []} if ats == "workday" else [] if ats == "lever" else {"jobs": []}
        return httpx.Response(200, json=payload)

    client = httpx.Client
    monkeypatch.setattr(service.httpx, "Client", lambda **options: client(
        transport=httpx.MockTransport(respond), **options,
    ))
    monkeypatch.setattr(service, "load_boards", lambda _: targets)
    service.JobHunt(tmp_path).init()
    for idx in range(len(targets)):
        response = service.JobHunt(tmp_path).find_jobs(limit_boards=1, workers=1, refresh_hours=refresh_hours)
        assert response["boards"]["complete"] == 1, idx
    assert len(requested) == len(targets)
    assert set(requested) == {(item["ats"], item["slug"]) for item in targets}
    if refresh_hours:
        fresh = service.JobHunt(tmp_path).find_jobs(refresh_hours=refresh_hours)
        assert fresh["boards"]["skipped_recent"] == len(targets)
        assert len(requested) == len(targets)
        service.JobHunt(tmp_path).find_jobs(full=True, limit_boards=1, refresh_hours=refresh_hours)
        assert len(requested) == len(targets) + 1


def test_stale_search_lock_is_recoverable(tmp_path, monkeypatch):
    app = service.JobHunt(tmp_path)
    app.init()
    old_run_id = "a" * 32
    run_dir = tmp_path / "search_runs"
    run_dir.mkdir()
    (run_dir / f"{old_run_id}.json").write_text(json.dumps({
        "run_id": old_run_id, "state": "running", "finished": False, "jobs_found": 0,
    }))
    pid = 999_999_999
    (tmp_path / "search.lock").write_text(json.dumps({"pid": pid, "run_id": old_run_id, "latest_id": old_run_id}))
    invoked = []

    class Worker:
        pid = 123

        def wait(self):
            return 0

    def spawn(command, **options):
        invoked.append((command, options))
        return Worker()

    monkeypatch.setattr("jobhunt.search_runs.subprocess.Popen", spawn)
    result = start_search(app)
    assert result["run_id"] != old_run_id
    assert not result["already_running"]
    assert invoked[0][0][:3] == [sys.executable, "-m", "jobhunt"]
    status = search_status(app, old_run_id)
    assert status["finished"]
    assert status["state"] == "failed"
    assert "worker exited" in status["last_error"]
