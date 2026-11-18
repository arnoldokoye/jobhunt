import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from jobhunt.sources import canonical_url, discover, fetch_board, load_boards

_FIXTURES = Path(__file__).parent / "fixtures" / "ats"


def fixture(name):
    return json.loads((_FIXTURES / f"{name}.json").read_text())


def board(ats, slug="acme-robotics"):
    return {"ats": ats, "slug": slug, "company": "Acme Robotics"}


@pytest.mark.parametrize(("ats", "endpoint", "url", "location"), [
    ("greenhouse", "https://boards-api.greenhouse.io/v1/boards/acme-robotics/jobs?content=true",
     "https://job-boards.greenhouse.io/acme-robotics/jobs/1001", "Springfield"),
    ("lever", "https://api.lever.co/v0/postings/acme-robotics?mode=json",
     "https://jobs.lever.co/acme-robotics/1010", "Springfield, Remote"),
    ("ashby", "https://api.ashbyhq.com/posting-api/job-board/acme-robotics",
     "https://jobs.ashbyhq.com/acme-robotics/1020", "Springfield, Remote"),
])
def test_public_board_fixtures(ats, endpoint, url, location):
    def handler(request):
        assert request.method == "GET"
        assert str(request.url) == endpoint
        return httpx.Response(200, json=fixture(ats))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        [job] = fetch_board(client, board(ats), search="robotics engineer")
    assert job.source == ats
    assert job.company == "Acme Robotics"
    assert job.title == "Robotics Engineer"
    assert job.location == location
    assert job.url == url
    assert job.description.splitlines()[0] == "Build test rigs."
    assert job.posted_at.endswith("+00:00")
    if ats == "lever":
        assert job.description.splitlines()[1:] == ["Requirements", "Test embedded systems."]
        assert job.posted_at == datetime.fromtimestamp(1794832200, tz=timezone.utc).isoformat()
    else:
        assert job.description == "Build test rigs."
        assert job.posted_at == "2026-11-16T12:30:00+00:00"


def test_workday_page_and_detail():
    requests = []
    base = "https://acme-robotics.wd1.myworkdayjobs.com/wday/cxs/acme-robotics/Careers"

    def handler(request):
        requests.append((request.method, str(request.url)))
        if request.method == "POST":
            assert json.loads(request.content) == {
                "appliedFacets": {}, "limit": 20, "offset": 0, "searchText": "robotics engineer",
            }
            return httpx.Response(200, json=fixture("workday"))
        return httpx.Response(200, json=fixture("workday_detail"))

    yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        [job] = fetch_board(client, board("workday", "acme-robotics/wd1/Careers"), search="robotics engineer")
    assert requests == [
        ("POST", f"{base}/jobs"),
        ("GET", f"{base}/job/Springfield/Robotics-Engineer_R1030"),
    ]
    assert job.url == "https://acme-robotics.wd1.myworkdayjobs.com/Careers/job/Springfield/Robotics-Engineer_R1030"
    assert job.location == "Springfield, Remote"
    assert job.description == "Build test rigs."
    assert datetime.fromisoformat(job.posted_at).date() == yesterday


def test_workday_paginates_and_skips_unsafe_detail_paths(caplog):
    offsets = []
    detail_paths = []

    def handler(request):
        if request.method == "GET":
            detail_paths.append(request.url.path)
            return httpx.Response(503)
        offset = json.loads(request.content)["offset"]
        offsets.append(offset)
        payload = fixture("workday")
        payload["total"] = 21
        if offset == 0:
            payload["jobPostings"].append({"title": "Example", "externalPath": "/job/%2e%2e/details"})
        return httpx.Response(200, json=payload)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        [job] = fetch_board(client, board("workday", "acme-robotics/wd1/Careers"))
    assert offsets == [0, 20]
    assert detail_paths == ["/wday/cxs/acme-robotics/Careers/job/Springfield/Robotics-Engineer_R1030"]
    assert job.description == ""
    assert "invalid Workday job path" in caplog.text
    assert "detail unavailable" in caplog.text


def test_discover_isolates_failed_board_and_refuses_redirects(caplog):
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        if request.url.host == "api.lever.co":
            return httpx.Response(302, headers={"Location": "https://example.com/other"})
        return httpx.Response(200, json=fixture("greenhouse"))

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        jobs = discover(client, [board("lever"), board("greenhouse"), board("greenhouse")])
    assert len(jobs) == 1
    assert sorted(hosts) == ["api.lever.co", "boards-api.greenhouse.io", "boards-api.greenhouse.io"]
    assert "Public board lever:acme-robotics unavailable" in caplog.text


def test_canonical_embedded_posting_url():
    expected = "https://job-boards.greenhouse.io/acme-robotics/jobs/1001"
    assert canonical_url("https://boards.greenhouse.io/embed/job_app?token=1001&for=acme-robotics") == expected
    assert canonical_url("https://boards.greenhouse.io/acme-robotics/jobs/1001?gh_src=example") == expected


def test_custom_career_page_fragment_is_part_of_the_link():
    assert canonical_url("https://example.com/careers?ref=example#/jobs/1001") == "https://example.com/careers#/jobs/1001"


def test_board_directory_contains_only_public_identifiers():
    boards = load_boards()
    assert len(boards) == 85
    assert all(set(entry) == {"company", "ats", "slug"} for entry in boards)
    assert [entry["company"].casefold() for entry in boards] == sorted(entry["company"].casefold() for entry in boards)
