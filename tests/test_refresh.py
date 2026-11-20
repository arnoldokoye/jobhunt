from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json

import httpx
import pytest

from jobhunt.cli import main
from jobhunt.service import JobHunt
from jobhunt.sources import BoardRefresh, Job, board_key, refresh_boards
from jobhunt.store import Store


BOARD = {"ats": "greenhouse", "slug": "acme", "company": "Acme Robotics"}
POSTING = {
    "title": "Robotics Intern",
    "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1",
    "updated_at": "2026-01-01T00:00:00Z",
}


def refresh(payload, *, status_code=200, search="", day=1, board=BOARD):
    def handler(_request):
        return httpx.Response(status_code, json=payload)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        [result] = refresh_boards(client, [board], search=search)
    return replace(result, started_at=f"2026-01-{day:02}T00:00:00+00:00")


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path / "jobs.db")
    db.initialize()
    return db


def test_complete_empty_refresh_hides_missing_job_and_preserves_last_seen(store):
    first = refresh({"jobs": [POSTING]})
    [job] = first.jobs
    store.save_refreshes([first])
    store.save_score(store.get_job(job.id), {
        "score": 30, "reasons": ["Title match"], "vetoes": [], "title_match": True, "level_match": True,
    })
    assert [item["id"] for item in store.queue()] == [job.id]

    store.save_refreshes([refresh({"jobs": []}, day=2)])
    assert store.queue() == store.queue(recent=True) == []
    assert store.get_job(job.id)["url"] == POSTING["absolute_url"]
    with store.connect() as conn:
        last_seen, active = conn.execute("SELECT last_seen, active FROM board_jobs").fetchone()
        started_at, status, reason = conn.execute("SELECT started_at, status, reason FROM board_refreshes").fetchone()
    assert (last_seen, active) == (first.started_at, 0)
    assert (started_at, status, reason) == ("2026-01-02T00:00:00+00:00", "complete", None)

    again = refresh({"jobs": [POSTING]}, day=3)
    store.save_refreshes([again])
    assert [item["id"] for item in store.queue()] == [job.id]
    with store.connect() as conn:
        assert tuple(conn.execute("SELECT last_seen, active FROM board_jobs").fetchone()) == (again.started_at, 1)


@pytest.mark.parametrize(("payload", "status_code", "search", "expected"), [
    ({}, 503, "", "failed"),
    ({"jobs": [{"title": "Malformed record"}]}, 200, "", "partial"),
    ({"jobs": [], "meta": {"total": 3}}, 200, "", "partial"),
    ({"jobs": []}, 200, "engineer", "filtered"),
])
def test_incomplete_refresh_never_deactivates_previous_jobs(store, payload, status_code, search, expected):
    first = refresh({"jobs": [POSTING]})
    store.save_refreshes([first])
    [job] = first.jobs
    result = refresh(payload, status_code=status_code, search=search, day=2)
    assert result.status == expected
    store.save_refreshes([result])
    assert [item["id"] for item in store.queue(recent=True)] == [job.id]
    with store.connect() as conn:
        assert tuple(conn.execute("SELECT last_seen, active FROM board_jobs").fetchone()) == (first.started_at, 1)
        assert conn.execute("SELECT status FROM board_refreshes").fetchone()[0] == expected


def test_board_memberships_and_stale_refreshes_preserve_newer_sightings(store):
    other = {**BOARD, "slug": "other"}
    first = refresh({"jobs": [POSTING]})
    [job] = first.jobs
    store.save_refreshes([first, refresh({"jobs": [POSTING]}, board=other)])
    store.save_refreshes([refresh({"jobs": []}, day=3)])
    assert [item["id"] for item in store.queue(recent=True)] == [job.id]
    store.save_refreshes([refresh({"jobs": []}, day=3, board=other)])
    assert store.queue(recent=True) == []

    store.save_refreshes([refresh({"jobs": [POSTING]}, day=2)])
    assert store.queue(recent=True) == []
    store.save_refreshes([refresh({"jobs": [POSTING]}, day=4)])
    assert [item["id"] for item in store.queue(recent=True)] == [job.id]


def test_upgrade_tracks_legacy_jobs_only_on_identifiable_board(store):
    known = Job("known", "greenhouse", "Acme Robotics", "Robotics Intern", "", POSTING["absolute_url"], "")
    custom = replace(known, id="custom", url="https://example.com/jobs/1")
    store.save_jobs([known, custom])
    with store.connect() as conn:
        conn.execute("DROP TABLE board_jobs")
        conn.execute("DROP TABLE board_refreshes")
    store.initialize()
    store.save_refreshes([refresh({"jobs": []})])
    assert [item["id"] for item in store.queue(recent=True)] == ["custom"]
    assert {item["id"] for item in store.jobs()} == {"known", "custom"}


def test_partial_sighting_keeps_previously_observed_fields(store):
    first = refresh({"jobs": [{**POSTING, "content": "<p>Build test rigs.</p>",
                               "location": {"name": "Springfield"}, "updated_at": "2026-01-01"}]})
    [job] = first.jobs
    store.save_refreshes([first])
    store.save_score(store.get_job(job.id), {
        "score": 30, "reasons": ["Title match"], "vetoes": [], "title_match": True, "level_match": True,
    })
    partial = refresh({"jobs": [{"absolute_url": POSTING["absolute_url"]}]}, day=2)
    assert partial.status == "partial"
    store.save_refreshes([partial])
    saved = store.get_job(job.id)
    assert (saved["title"], saved["description"], saved["location"], saved["posted_at"]) == (
        job.title, "Build test rigs.", "Springfield", job.posted_at,
    )
    assert [item["id"] for item in store.queue()] == [job.id]


def test_upgrade_recovers_previously_seen_http_404s(store):
    started = "2026-01-01T00:00:00+00:00"
    with store.connect() as conn:
        conn.execute("DROP TABLE board_refreshes")
        conn.execute("""CREATE TABLE board_refreshes (
            ats TEXT NOT NULL, slug TEXT NOT NULL, started_at TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('complete','filtered','partial','failed')),
            reason TEXT, PRIMARY KEY (ats, slug)
        )""")
        conn.executemany("INSERT INTO board_refreshes VALUES (?,?,?,?,?)", [
            ("greenhouse", "closed", started, "failed", "HTTP 404"),
            ("ashby", "busy", started, "failed", "HTTP 503"),
            ("workday", "active/wd1/Jobs", started, "partial", "HTTP 404"),
        ])
    store.initialize()
    store.initialize()
    assert store.gone_boards() == [{
        "ats": "greenhouse", "slug": "closed", "started_at": started, "status": "gone", "reason": "HTTP 404",
    }]
    with store.connect() as conn:
        states = conn.execute("SELECT slug, status FROM board_refreshes ORDER BY slug").fetchall()
    assert [tuple(row) for row in states] == [("active/wd1/Jobs", "partial"), ("busy", "failed"), ("closed", "gone")]


WORKDAY = {"ats": "workday", "slug": "acme/wd1/Careers", "company": "Acme Robotics"}


@pytest.fixture
def workday_app(tmp_path, monkeypatch):
    app = JobHunt(tmp_path)
    app.init()
    requests = []
    route = {"status": 200, "detail_status": 200}

    def respond(request):
        assert request.url.host == "acme.wd1.myworkdayjobs.com"
        if request.method == "POST":
            term = json.loads(request.content)["searchText"]
            requests.append(term)
            if route["status"] != 200:
                return httpx.Response(route["status"])
            postings = [{
                "title": "Robotics Intern",
                "externalPath": "/job/Robotics-Intern_R1",
                "postedOn": "Posted Today",
                "locationsText": "2 Locations",
            }] if term == "intern" else []
            return httpx.Response(200, json={"jobPostings": postings, "total": len(postings)})
        assert request.method == "GET"
        assert request.url.path == "/wday/cxs/acme/Careers/job/Robotics-Intern_R1"
        requests.append("detail")
        return httpx.Response(route["detail_status"], json={"jobPostingInfo": {
            "jobDescription": "<p>Build test rigs.</p>", "location": "Springfield",
        }})

    client = httpx.Client
    monkeypatch.setattr("jobhunt.service.load_boards", lambda path: [WORKDAY])
    monkeypatch.setattr("jobhunt.service.httpx.Client",
                        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs))
    return app, requests, route


def test_workday_recent_scan_reuses_results_and_can_be_forced(workday_app):
    app, requests, route = workday_app
    original = app.find_jobs("intern", since_hours=48)
    assert len(original["jobs"]) == 1
    assert original["boards"]["filtered"] == 1
    app = JobHunt(app.home)
    cached = app.find_jobs("intern", since_hours=48, refresh_hours=6)
    assert cached["jobs"] == original["jobs"]
    assert cached["boards"]["skipped_recent"] == 1
    assert requests == ["intern"]
    assert app.find_jobs("robotics")["jobs"] == []
    assert app.find_jobs("robotics", refresh_hours=6)["boards"]["skipped_recent"] == 1
    route["status"] = 500
    assert app.find_jobs("intern", since_hours=48, full=True)["boards"]["failed"] == 1
    assert app.find_jobs("intern", since_hours=48, refresh_hours=6)["jobs"] == original["jobs"]
    route["status"] = 200
    assert app.find_jobs("intern", since_hours=48, refresh_hours=0)["boards"]["filtered"] == 1
    with app.store.connect() as conn:
        row = conn.execute(
            "SELECT last_success_at,newest_posted_at FROM workday_scans WHERE newest_posted_at IS NOT NULL"
        ).fetchone()
        newest = datetime.fromisoformat(row["newest_posted_at"]).date()
        assert datetime.fromisoformat(row["last_success_at"]).date() == newest
        expired = (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat()
        conn.execute("UPDATE workday_scans SET last_success_at=?", (expired,))
        conn.execute("UPDATE board_refreshes SET started_at=? WHERE ats='workday'", (expired,))
    assert app.find_jobs("intern", since_hours=48, refresh_hours=6)["boards"]["filtered"] == 1
    assert requests == ["intern", "robotics", "intern", "intern", "intern"]


def test_workday_details_are_lazy_and_survive_listing_refresh(workday_app):
    app, requests, route = workday_app
    [job] = app.find_jobs("intern")["jobs"]
    job_id = job["id"]
    assert app.store.get_job(job_id)["description"] == ""
    app.rank_jobs(job_id)
    assert app.check_destination(job_id, job["url"])["status"] == "verified"
    assert requests == ["intern"]
    route["detail_status"] = 404
    assert app.get_job(job_id)["description"] == ""
    route["detail_status"] = 200
    assert app.get_job(job_id)["description"] == "Build test rigs."
    assert app.get_job(job_id)["location"] == "Springfield"
    app.find_jobs("intern", full=True)
    assert app.get_job(job_id)["description"] == "Build test rigs."
    assert app.get_job(job_id)["location"] == "Springfield"
    assert requests == ["intern", "detail", "detail", "intern"]


def test_workday_new_grad_profile_changes_the_search_scope(workday_app, monkeypatch):
    app, requests, _ = workday_app
    app.find_jobs("intern")
    monkeypatch.setattr(app, "profile", lambda: {"preferences": {"levels": ["new grad"]}})
    assert app.find_jobs("intern")["boards"]["filtered"] == 1
    assert app.find_jobs("intern", refresh_hours=6)["boards"]["skipped_recent"] == 1
    assert requests == ["intern", "intern", "new grad"]


def test_workday_rotation_picks_unsearched_then_oldest_attempt_with_favorites(tmp_path, monkeypatch, capsys):
    app = JobHunt(tmp_path)
    app.init({"preferences": {"favorite_companies": ["  Favorite Company ", "FAVORITE-TENANT"]}})
    workday = [
        {"ats": "workday", "company": company, "tenant": tenant, "wd": "wd1", "site": site}
        for tenant, company, site in (
            ("newer", "Newer", "Careers"),
            ("oldest", "Oldest", "Careers"),
            ("never", "Never", "Careers"),
            ("partial", "Partial", "Careers"),
            ("favorite-name", "Favorite Company", "Careers"),
            ("favorite-tenant", "Another Company", "Careers"),
            ("favorite-tenant", "Another Company", "Other"),
        )
    ]
    other = [BOARD, {**BOARD, "ats": "lever"}, {**BOARD, "ats": "ashby"}]
    now = datetime.now(timezone.utc)
    for index, (target, status, hours) in enumerate((
        (workday[0], "complete", 20), (workday[1], "filtered", 30),
        (workday[3], "partial", 2), (workday[4], "complete", 1),
        (workday[5], "complete", 1), (workday[6], "gone", 1),
    )):
        ats, slug = board_key(target)
        app.store.save_refreshes(
            [BoardRefresh(ats, slug, status, [], None, (now - timedelta(hours=hours)).isoformat())],
            workday_scopes={slug: str(index)},
        )
    monkeypatch.setattr("jobhunt.service.load_boards", lambda _: workday + other)
    calls = []

    def respond(request):
        if request.method == "POST":
            calls.append("/".join(request.url.path.split("/")[3:5]))
            return httpx.Response(200, json={"jobPostings": [], "total": 0})
        calls.append(request.url.host)
        payload = [] if request.url.host == "api.lever.co" else {"jobs": []}
        return httpx.Response(200, json=payload)

    client = httpx.Client
    monkeypatch.setattr("jobhunt.service.httpx.Client",
                        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs))
    expected_other = ["boards-api.greenhouse.io", "api.lever.co", "api.ashbyhq.com"]
    first = app.find_jobs(workers=1)
    assert first["workday_rotation_slice_size"] == 2
    assert calls[:3] == expected_other
    assert calls[3:5] == ["never/Careers", "oldest/Careers"]
    favorites = {"favorite-name/Careers", "favorite-tenant/Careers", "favorite-tenant/Other"}
    assert set(calls[5:]) == favorites
    calls.clear()
    second = app.find_jobs(workers=1)
    assert second["per_ats"]["workday"] == {"ok": 5, "partial": 0, "failed": 0}
    assert calls[:3] == expected_other
    assert calls[3:5] == ["newer/Careers", "partial/Careers"]
    assert set(calls[5:]) == favorites
    calls.clear()
    assert main(["--home", str(tmp_path), "find", "--full", "--workers", "1"]) == 0
    output = capsys.readouterr()
    full = json.loads(output.out)
    assert "Warning: a full Workday pass may be rate-limited." in output.err
    assert "workday: 7 ok, 0 partial, 0 failed" in output.err
    assert "Workday coverage: 7 of 7 boards scanned successfully in the last 24 h" in output.err
    assert full["per_ats"]["workday"]["ok"] == 7
    assert len(calls) == 10


def test_workday_rate_limited_run_keeps_success_and_queue(workday_app, monkeypatch):
    app, requests, route = workday_app
    app.profile_path.write_text("preferences: {title_keywords: [robotics], levels: [intern]}\n")
    tick = 0

    def advance(delay):
        nonlocal tick
        tick += delay

    monkeypatch.setattr("jobhunt.sources.monotonic", lambda: tick)
    monkeypatch.setattr("jobhunt.sources.sleep", advance)
    [job] = app.find_jobs("intern")["jobs"]
    app.refresh_scores()
    before = app.store.workday_history()["acme/wd1/Careers"][0]
    route["status"] = 429
    failed = app.find_jobs("intern")
    assert failed["per_ats"]["workday"] == {"ok": 0, "partial": 0, "failed": 1}
    assert app.store.workday_history()["acme/wd1/Careers"][0] == before
    assert failed["workday_coverage"] == {"successful": 1, "total": 1}
    assert [item["id"] for item in app.get_queue()["jobs"]] == [job["id"]]
    assert requests == ["intern"] * 3


def test_workday_coverage_counts_recent_distinct_successful_catalog_boards(
    tmp_path, monkeypatch, capsys
):
    app = JobHunt(tmp_path)
    app.init()
    now = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)

    class FixedDate(datetime):
        @classmethod
        def now(cls, tz):
            return now.astimezone(tz)

    monkeypatch.setattr("jobhunt.service.datetime", FixedDate)
    names = ("recent", "edge", "old", "partial", "future", "never")
    boards = [{"ats": "workday", "company": name, "slug": f"{name}/wd1/Careers"} for name in names]
    monkeypatch.setattr("jobhunt.service.load_boards", lambda _: boards)
    expected = {"greenhouse": {"ok": 1, "partial": 1, "failed": 0}}
    for name, status, hours, scope in (
        ("recent", "complete", 4, "first"),
        ("recent", "filtered", 2, "second"),
        ("recent", "failed", 1, "second"),
        ("edge", "filtered", 24, "first"),
        ("old", "complete", 25, "first"),
        ("partial", "partial", 1, "first"),
        ("outside", "complete", 1, "first"),
        ("future", "complete", -1, "first"),
    ):
        slug = f"{name}/wd1/Careers"
        result = BoardRefresh("workday", slug, status, [], None, (now - timedelta(hours=hours)).isoformat())
        app.store.save_refreshes([result], workday_scopes={slug: scope}, per_ats=expected)

    assert main(["--home", str(tmp_path), "boards", "--coverage"]) == 0
    output = capsys.readouterr()
    assert "greenhouse: 1 ok, 1 partial, 0 failed" in output.err
    assert "Workday coverage: 2 of 6 boards scanned successfully in the last 24 h" in output.err
    assert json.loads(output.out) == {"per_ats": expected, "workday_coverage": {"successful": 2, "total": 6}}


def test_workday_llm_ranking_loads_description_before_review(workday_app, monkeypatch):
    app, requests, _ = workday_app
    [job] = app.find_jobs("intern")["jobs"]
    monkeypatch.setattr(app, "profile", lambda: {"llm_review": "codex"})

    def rank(posting, profile, *, review):
        assert review == profile["llm_review"] == "codex"
        assert posting.description == "Build test rigs."
        return {"score": 30, "vetoes": [], "reasons": []}

    monkeypatch.setattr("jobhunt.service.rank_job", rank)
    assert app.rank_jobs(job["id"])[0]["score"] == 30
    assert requests == ["intern", "detail"]
