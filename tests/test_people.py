import json

import pytest

from jobhunt.cli import main
from jobhunt.profile import validate_profile
from jobhunt.service import JobHunt
from jobhunt.sources import Job


def posting(job_id, company):
    return Job(job_id, "greenhouse", company, "Robotics Engineer", "Remote",
               f"https://example.com/jobs/{job_id}", "Hiring manager: Casey Testfield.")


def test_linkedin_csv_import_and_queue_matches_via_cli(tmp_path, capsys):
    app = JobHunt(tmp_path)
    app.init({"preferences": {"title_keywords": ["robotics engineer"], "levels": ["engineer"]}})
    app.store.save_jobs([
        posting("queue-1", "Orbit and Finch, LLC"),
        posting("queue-2", "Orbit and Finch, LLC"),
        posting("applied-1", "Tern Lab"),
    ])
    app.refresh_scores()
    app.store.log_applied("applied-1", confirmed=True)
    (tmp_path / "company_aliases.yaml").write_text("Orbit & Finch Inc.:\n  - Canyon Sensors\n")
    export = tmp_path / "Connections.csv"
    export.write_text(
        'Notes:\r\nLinkedIn export notes span multiple lines.\r\n\r\n'
        'First Name,Last Name,URL,Email Address,Company,Position,Connected On\r\n'
        'Jordan,Rivera,https://www.linkedin.com/in/jordan-example/,jordan.rivera@example.com,'
        'Canyon Sensors,"Engineer, Robotics",2026-10-01\r\n'
        'Mika,Testwell,,,Tern Lab,Engineer,\r\n'
        ',,,,Orbit and Finch,Engineer,\r\n',
        encoding="utf-8-sig",
    )

    argv = ["--home", str(tmp_path), "contacts", "import-linkedin", str(export)]
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out) == {"imported": 2, "queue_matches": 1, "skipped": 1}
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out)["imported"] == 0

    argv = ["--home", str(tmp_path), "contacts", "for", "queue-1"]
    assert main(argv) == 0
    [contact] = json.loads(capsys.readouterr().out)
    assert contact["name"] == "Jordan Rivera"
    assert contact["kind"] == "connection"
    assert contact["source"] == "connections_export"
    assert contact["role"] == "Engineer, Robotics"
    assert contact["profile_url"].rstrip("/").endswith("linkedin.com/in/jordan-example")
    assert contact["reason"]
    stored = app.store.list_contacts("Canyon Sensors")[0]
    assert stored["email"] == "jordan.rivera@example.com"
    assert stored["connected_on"] == "2026-10-01"


def test_linkedin_csv_missing_columns_preserves_available_values(tmp_path):
    app = JobHunt(tmp_path)
    app.init()
    export = tmp_path / "minimal.csv"
    export.write_text("Notes:\nA minimal export.\n\nFirst Name,Company\nJordan,Demo Robotics\n")

    assert app.import_linkedin_connections(str(export))["imported"] == 1
    [contact] = app.store.list_contacts()
    assert contact["name"] == "Jordan"
    assert contact["company"] == "Demo Robotics"
    assert contact["role"] is None
    assert contact["profile_url"] is None
    assert contact["email"] is None
    assert contact["connected_on"] is None


def test_contacts_for_job_ranks_verified_warm_paths_first(tmp_path):
    app = JobHunt(tmp_path)
    app.init({"education": {"school": "Example State University"}})
    app.store.save_jobs([posting("selected", "Orbit and Finch, LLC"), posting("other", "Orbit & Finch")])
    (tmp_path / "company_aliases.yaml").write_text("Orbit & Finch Inc.:\n  - Canyon Sensors\n")

    app.add_contact("Orbit and Finch", "Lee Testnorth", "recruiter")
    engineer = app.add_contact("Canyon Sensors LLC", "Mika Testwell", "engineer", role="Engineer")
    app.add_contact("Orbit and Finch", "Val Testsouth", "alum", school="Fiction College")
    app.add_contact("Orbit and Finch", "Sam Testwest", "manager", source="posting", job_id="other")
    manager = app.add_contact("Orbit & Finch, Inc.", "Casey Testfield", "manager", source="posting",
                              job_id="selected", source_url="https://example.com/jobs/selected")
    alum = app.add_contact("Orbit & Finch", "Quinn Testlake", "alum",
                           school="example state university", source="alumni_search",
                           mutuals="Two members of the robotics club", note="Ask about team scope.",
                           source_url="https://example.com/quinn")
    connection = app.add_contact("Canyon Sensors", "Jordan Rivera", "connection")
    unrelated = app.add_contact("Orbit and Finch Devices", "Ari Testbrook", "connection")

    result = app.contacts_for_job("selected")
    assert [row["id"] for row in result[:4]] == [connection["id"], alum["id"], manager["id"], engineer["id"]]
    assert result[-1]["kind"] == "recruiter"
    assert all(isinstance(row["rank"], int) and row["reason"] for row in result)
    assert len({row["reason"] for row in result[:4]}) == 4
    assert unrelated["id"] not in {row["id"] for row in result}
    assert result[1]["mutuals"] == "Two members of the robotics club"
    assert result[1]["note"] == "Ask about team scope."
    assert result[1]["source_url"] == "https://example.com/quinn"
    company_contacts = app.contacts_for_job("Canyon Sensors Inc.")
    assert {row["id"] for row in company_contacts} == {row["id"] for row in result}
    assert [row["kind"] for row in company_contacts[:5]] == ["connection", "alum", "manager", "manager", "engineer"]


def test_outreach_report_counts_distinct_contacts_and_withholds_small_rates(tmp_path, capsys):
    app = JobHunt(tmp_path)
    app.init()
    connections = [app.add_contact("Demo Robotics", name, "connection", source=source)["id"] for name, source in (
        ("Jordan Rivera", "connections_export"), ("Ari Testbrook", "connections_export"),
        ("Casey Testfield", "connections_export"), ("Lee Testnorth", "connections_export"),
        ("Mika Testwell", "manual"), ("Sam Testwest", "connections_export"),
    )]
    engineers = [app.add_contact("Demo Robotics", name, "engineer")["id"] for name in (
        "Kai Testwood", "Quinn Testlake", "Rey Testford", "Val Testsouth",
    )]
    for identifier in connections[:5] + engineers:
        app.log_outreach(identifier, "message", confirmed=True)
    app.log_outreach(connections[0], "follow_up", confirmed=True)
    app.log_outreach(connections[0], "reply")
    app.log_outreach(connections[0], "reply")
    app.log_outreach(connections[1], "reply")
    app.log_outreach(connections[1], "referred")
    app.log_outreach(connections[1], "referred")
    app.log_outreach(connections[5], "accepted")
    app.log_outreach(engineers[0], "reply")

    assert main(["--home", str(tmp_path), "outreach", "report"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["by_kind"]["connection"] == {
        "contacts": 6, "touched": 5, "replied": 2, "referred": 1, "reply_rate": .4,
    }
    assert result["by_kind"]["engineer"] == {
        "contacts": 4, "touched": 4, "replied": 1, "referred": 0, "reply_rate": None,
    }
    assert result["by_source"]["connections_export"] == {
        "contacts": 5, "touched": 4, "replied": 2, "referred": 1, "reply_rate": None,
    }
    assert result["by_source"]["manual"] == {
        "contacts": 5, "touched": 5, "replied": 1, "referred": 0, "reply_rate": .2,
    }


def test_weekly_invite_budget_uses_rolling_seven_day_window(tmp_path):
    app = JobHunt(tmp_path)
    app.init({"preferences": {"weekly_invite_cap": 2}})
    identifier = app.add_contact("Demo Robotics", "Jordan Rivera")["id"]
    app.log_outreach(identifier, "invite", confirmed=True, at="2026-11-01T12:00:00Z")
    app.log_outreach(identifier, "invite_note", confirmed=True, at="2026-11-01T07:00:01-05:00")
    app.log_outreach(identifier, "message", confirmed=True, at="2026-11-07T12:00:00Z")
    logged = app.log_outreach(identifier, "invite", confirmed=True, at="2026-11-08T12:00:00Z")
    app.log_outreach(identifier, "invite", confirmed=True, at="2026-11-08T12:00:01Z")

    budget = app.outreach_due("2026-11-08T12:00:00Z")["invite_budget"]
    assert budget == logged["invite_budget"]
    assert budget["cap"] == budget["used"] == 2
    assert budget["remaining"] == 0
    assert budget["warning"]
    assert app.outreach_due("2026-11-08T12:00:01Z")["invite_budget"]["used"] == 2
    assert app.outreach_due("2026-11-15T12:00:00Z")["invite_budget"] == {
        "cap": 2, "used": 1, "remaining": 1, "warning": None,
    }


@pytest.mark.parametrize("invalid", [-1, True, "80", 1.5])
def test_weekly_invite_cap_requires_nonnegative_integer(invalid):
    with pytest.raises(ValueError, match=r"preferences\.weekly_invite_cap"):
        validate_profile({"preferences": {"weekly_invite_cap": invalid}})
