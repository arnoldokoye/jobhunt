import asyncio
import json
from collections import Counter
from time import monotonic

import pytest
import yaml
from mcp.shared.memory import create_connected_server_and_client_session

from jobhunt.mcp_server import MAX_RESPONSE_BYTES, create_server
from jobhunt.profile import validate_profile
from jobhunt.rank import rank_job, ranking_profile_hash
from jobhunt.service import JobHunt
from jobhunt.sources import Job


MATCHES = (
    "Software Engineering Intern", "Data Analyst Intern", "Analytics Engineer Intern",
    "Machine Learning Intern", "Software Engineer Co-op",
)
OTHER_TITLES = (
    "US Payroll Manager", "Regional Manager, Sales Engineering", "Fleet Coordinator",
    "Account Executive", "Senior Software Engineer",
)
INTERN_PROFILE = {
    "identity": {"name": "Jordan Rivera"},
    "preferences": {
        "levels": ["intern"], "title_keywords": ["software engineer intern", "data science intern"],
        "locations": ["Remote"],
    },
    "education": {"degree_in_progress": "Bachelor's", "end": "2028-05"},
    "skills": ["Python"],
}


def posting(index, title, *, location="", description="", posted_at=None):
    return Job(f"job-{index:05}", "greenhouse", "Invented Toolworks", title, location,
               f"https://example.com/jobs/{index}", description, posted_at)


def test_match_floor_and_score_distribution_for_1000_postings(tmp_path):
    app = JobHunt(tmp_path)
    app.init(INTERN_PROFILE)
    postings = [
        posting(100 * group + index, title,
                location="Remote" if index % 4 in {0, 1} else "",
                description="Python" if index % 4 in {0, 2} else "",
                posted_at="2020-01-01" if index % 4 == 3 else None)
        for group, title in enumerate(MATCHES + OTHER_TITLES)
        for index in range(100)
    ]
    app.store.save_jobs(postings)
    rankings = app.rank_jobs()
    assert Counter((item["score"] // 10) * 10 for item in rankings) == {
        0: 225, 10: 75, 20: 200, 30: 75, 40: 75, 50: 50, 60: 200, 70: 50, 80: 50,
    }
    queue = app.get_queue(1000)
    assert queue["total"] == queue["hidden_below_bar"] == 500
    assert Counter(job["title"] for job in queue["jobs"]) == dict.fromkeys(MATCHES, 100)
    assert min(job["ranking"]["score"] for job in queue["jobs"]) == 18

    profile = app.profile()
    profile["preferences"]["min_score"] = 50
    app.profile_path.write_text(yaml.safe_dump(profile))
    assert app.rank_jobs(listing=True)["unscored"] == 1000
    app.refresh_scores()
    queue = app.get_queue(1000)
    assert queue["total"] == 300 and queue["hidden_below_bar"] == 700
    assert all(job["ranking"]["score"] >= 50 for job in queue["jobs"])


@pytest.mark.parametrize("value", [-1, 101, True, "42"])
def test_min_score_validates_whole_numbers_between_zero_and_100(value):
    with pytest.raises(ValueError, match=r"preferences\.min_score"):
        validate_profile({"preferences": {"min_score": value}})


def test_legacy_scores_are_stale_and_single_job_can_use_review(tmp_path, monkeypatch):
    app = JobHunt(tmp_path)
    app.init({**INTERN_PROFILE, "llm_review": "codex"})
    job = posting(1, MATCHES[0])
    app.store.save_jobs([job])
    with app.store.connect() as conn:
        conn.execute("DROP TABLE scores")
        conn.execute("CREATE TABLE scores (job_id TEXT PRIMARY KEY, score REAL NOT NULL, details TEXT NOT NULL)")
        conn.execute("INSERT INTO scores VALUES (?,99,'{}')", (job.id,))
    page = app.rank_jobs(listing=True)
    assert page["jobs"] == [] and page["total"] == 0
    assert page["scores_stale"] and page["unscored"] == 1
    assert page["banner"].startswith("Scores are out of date for 1 posting.")
    queue = app.get_queue()
    assert queue["jobs"] == [] and queue["scores_stale"] and queue["unscored"] == 1
    assert queue["banner"] == page["banner"]

    def review_job(job, profile, *, review):
        assert review == "codex"
        return rank_job(job, profile) | {"review": {"fixture": True}}

    monkeypatch.setattr("jobhunt.service.rank_job", review_job)
    [ranked] = app.rank_jobs(job.id, listing=True)
    assert ranked["review"] == {"fixture": True}
    page = app.rank_jobs(listing=True)
    assert not page["scores_stale"] and page["unscored"] == 0
    assert page["banner"] is None
    assert page["jobs"] == [ranked]


def test_rank_and_queue_mcp_pages_are_fast_for_50000_scored_postings(tmp_path, monkeypatch):
    app = JobHunt(tmp_path)
    app.init(INTERN_PROFILE)
    profile = app.profile()
    profile_hash = ranking_profile_hash(profile)
    fixtures = [
        rank_job(posting(0, MATCHES[0], location="Remote"), profile),
        rank_job(posting(0, OTHER_TITLES[0], location="Remote"), profile),
    ]
    saved_details = [json.dumps(result) for result in fixtures]
    with app.store.connect() as conn:
        conn.executemany(
            """INSERT INTO jobs(id,source,company,title,location,url,description)
            VALUES (?,'greenhouse','Invented Toolworks',?,'Remote',?,'Synthetic posting')""",
            ((f"job-{index:05}", (MATCHES[0], OTHER_TITLES[0])[index % 2],
              f"https://example.com/jobs/{index}") for index in range(50_000)),
        )
        conn.executemany(
            "INSERT INTO scores(job_id,score,details,profile_hash,match_eligible) VALUES (?,?,?,?,?)",
            ((f"job-{index:05}", fixtures[index % 2]["score"], saved_details[index % 2],
              profile_hash, int(index % 2 == 0)) for index in range(50_000)),
        )

    def fail_on_rank(*args, **kwargs):
        pytest.fail("Ranking a posting during a page read")

    monkeypatch.setattr("jobhunt.service.rank_job", fail_on_rank)

    async def check():
        async with create_connected_server_and_client_session(create_server(app)) as session:
            for tool, expected in (("rank_jobs", 50_000), ("get_queue", 25_000)):
                started = monotonic()
                result = await session.call_tool(tool)
                elapsed = monotonic() - started
                size = len(result.model_dump_json(exclude_none=True).encode())
                print(f"{tool}: {elapsed:.3f}s, {size:,} bytes")
                assert elapsed < 2
                assert not result.isError
                assert size < MAX_RESPONSE_BYTES
                page = result.structuredContent
                assert page["total"] == expected
                assert len(page["jobs"]) == page["next"] == 25
                assert [job["id"] for job in page["jobs"]] == [f"job-{index:05}" for index in range(0, 50, 2)]
                if tool == "rank_jobs":
                    assert not page["scores_stale"] and page["unscored"] == 0
                else:
                    assert page["hidden_below_bar"] == 25_000

    asyncio.run(check())
