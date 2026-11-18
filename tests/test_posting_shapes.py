import json
from pathlib import Path

import httpx
import pytest

from jobhunt.sources import UNKNOWN_TITLE, load_workday_detail, refresh_boards

_FIXTURES = Path(__file__).parent / "fixtures" / "ats"


def fixture(name):
    return json.loads((_FIXTURES / f"{name}.json").read_text())


@pytest.mark.parametrize(
    ("ats", "location", "description", "url_suffix", "expected_issues"),
    [
        ("greenhouse", "New York", "", "/jobs/2001",
         ("absolute_url: missing URL", "content: expected text", "absolute_url: expected URL text",
          "id: missing posting ID", "jobs[]: expected a posting object")),
        ("ashby", "Brooklyn, NY, Boston, Chicago, Remote", "Build test rigs.",
         "/8a9b90d3-4cc3-4598-b850-cd66202a80e2",
         ("secondaryLocations[1].location: expected a location label", "descriptionHtml: expected text",
          "title: missing text", "jobUrl: missing URL")),
        ("lever", "Pittsburgh", "Build test rigs.\nRequirements\nTest embedded systems.",
         "/0dfa3452-f1d3-4790-9f44-b507061b6446",
         ("hostedUrl: missing URL", "categories.allLocations[1]: expected a location label",
          "description: expected text", "lists[1].text: expected text", "lists[2]: expected an object",
          "createdAt: expected a timestamp")),
    ],
)
def test_inline_postings_keep_usable_fields(
    ats, location, description, url_suffix, expected_issues, caplog,
):
    def respond(request):
        return httpx.Response(200, json=fixture(f"{ats}_malformed"))

    board = {"ats": ats, "slug": "acme-robotics", "company": "Acme Robotics"}
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        [result] = refresh_boards(client, [board], search="intern")

    assert result.status == "partial"
    repaired, optional = result.jobs
    assert repaired.location == location
    assert repaired.description == description
    assert repaired.url.endswith(url_suffix)
    assert optional.location == optional.description == ""
    assert optional.posted_at is None
    if ats == "ashby":
        assert optional.title == "Untitled posting"
        assert optional.url == "https://jobs.ashbyhq.com/acme-robotics/1287"
    for issue in expected_issues:
        assert issue in result.reason
        assert f"{ats}:acme-robotics posting field {issue}" in caplog.text
    assert not any(field in caplog.text for field in ("department", "compensation", "salaryRange"))


def test_workday_posting_uses_detail_title_and_nested_locations(caplog):
    def respond(request):
        if request.method == "POST":
            return httpx.Response(200, json=fixture("workday_malformed"))
        assert request.url.path.endswith("/job/Austin/Robotics-Intern_R2001")
        return httpx.Response(200, json=fixture("workday_detail_malformed"))

    board = {"ats": "workday", "slug": "acme-robotics/wd1/Careers", "company": "Acme Robotics"}
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        [result] = refresh_boards(client, [board], search="robotics")
        [job] = result.jobs
        assert job.title == UNKNOWN_TITLE
        assert job.location == "Austin"
        loaded = load_workday_detail(client, job)

    assert result.status == "partial"
    assert loaded.title == "Robotics Intern"
    assert loaded.location == "Austin, Dallas"
    assert job.url.endswith("/Careers/job/Austin/Robotics-Intern_R2001")
    assert loaded.description == ""
    assert loaded.posted_at is None
    for issue in ("postedOn: expected text", "externalPath: missing Workday job path", "title: missing text"):
        assert issue in result.reason
        assert f"workday:acme-robotics/wd1/Careers posting field {issue}" in caplog.text
    for issue in (
        "jobPostingInfo.jobDescription: expected text",
        "jobPostingInfo.additionalLocations[1].descriptor: expected a location label",
    ):
        assert f"workday:acme-robotics/wd1/Careers posting field {issue}" in caplog.text
