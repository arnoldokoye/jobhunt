from dataclasses import replace

import httpx
import pytest

from jobhunt.sources import Job, refresh_boards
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
    store.save_score(store.get_job(job.id), {"score": 30, "reasons": ["Title match"], "vetoes": []})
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
    store.save_score(store.get_job(job.id), {"score": 30, "reasons": ["Title match"], "vetoes": []})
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
