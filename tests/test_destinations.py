import pytest

from jobhunt.sources import Job
from jobhunt.sources.urls import verify_destination


@pytest.mark.parametrize(("ats", "posting", "destination"), [
    ("greenhouse", "https://job-boards.greenhouse.io/acme/jobs/12",
     "https://boards.greenhouse.io/embed/job_app?for=acme&token=12"),
    ("lever", "https://jobs.lever.co/acme/123", "https://jobs.lever.co/acme/123/apply?utm_medium=web"),
    ("lever", "https://jobs.eu.lever.co/acme/123", "https://jobs.eu.lever.co/acme/123/apply"),
    ("ashby", "https://jobs.ashbyhq.com/acme/123", "https://jobs.ashbyhq.com/acme/123/application"),
    ("workday", "https://acme.wd1.myworkdayjobs.com/Careers/job/NY/R123",
     "https://acme.wd1.myworkdayjobs.com/en-US/Careers/job/NY/R123/apply"),
])
def test_verify_destination_accepts_selected_ats_posting_alias(ats, posting, destination):
    job = Job("1", ats, "Acme Robotics", "Robotics Intern", "Remote", posting, "")
    assert verify_destination(job, destination)["status"] == "verified"


@pytest.mark.parametrize("destination", [
    "https://example.org/form",
    "https://boards.greenhouse.io.example.org/acme/jobs/12",
    "https://boards.greenhouse.io/embed/job_app?for=acme&token=12&token=13",
    "https://boards.greenhouse.io/embed/job_app?for=acme&token=12&redirect=https://example.org",
    "http://boards.greenhouse.io/acme/jobs/12",
    "https://boards.greenhouse.io@evil.example/acme/jobs/12",
    "https://boards.greenhouse.io:443/acme/jobs/12",
    "https://jobs.lever.co/acme/12",
    "https://job-boards.greenhouse.io/other/jobs/12",
    "https://job-boards.greenhouse.io/acme/jobs/13",
    "https://job-boards.greenhouse.io/acme/jobs/12?redirect=https://example.org",
    "https://job-boards.greenhouse.io/acme/jobs/12#form",
    "https://job-boards.greenhouse.io/acme/jobs/12/%2E%2E",
    "https://job-boards.greenhouse.io/acme/jobs/12%2F",
    "https://job-boards.greenhouse.io/acme/jobs/12%252F",
])
def test_verify_destination_rejects_unverified_destinations(destination):
    job = {
        "source": "greenhouse", "url": "https://job-boards.greenhouse.io/acme/jobs/12",
    }
    assert verify_destination(job, destination)["status"] == "needs_user_check"


def test_custom_posting_origin_requires_user_check():
    posting = "https://example.org/careers/form"
    assert verify_destination({"source": "greenhouse", "url": posting}, posting)["status"] == "needs_user_check"


def test_apply_skill_checks_destination_and_stops_at_review():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    skill = (root / "agent/claude/skills/apply/SKILL.md").read_text()
    assert skill.index("check_destination") < skill.index("before filling")
    assert "Repeat after redirects" in skill
    assert skill.index("prepare_application") < skill.index("Open the verified URL")
    assert "file-upload tool" in skill and "resume_pdf_path" in skill
    assert "get_profile_facts" not in skill
    for policy in (skill, (root / "AGENTS.md").read_text()):
        assert "submit, apply, send, confirm, finish or complete" in policy
        assert "Never press Enter in any form field" in policy
        assert "before the final review page action" in policy


def test_smartrecruiters_verifies_only_a_stored_publication():
    url = "https://jobs.smartrecruiters.com/oneclick-ui/company/Acme/publication/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    job = {"source": "smartrecruiters", "url": url}
    assert verify_destination(job, url + "?dcr_ci=Acme")["status"] == "verified"
    assert verify_destination(job, url + "?dcr_ci=Other")["status"] == "needs_user_check"
    assert verify_destination(job, url[:-1] + "f")["status"] == "needs_user_check"
    job["url"] = "https://jobs.smartrecruiters.com/Acme/123-example-role?oga=true"
    assert verify_destination(job, url)["status"] == "needs_user_check"
