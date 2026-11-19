import sqlite3

import pytest

from jobhunt.sources import Job
from jobhunt.store import Store


def due_contact(contact):
    return {key: contact[key] for key in ("id", "company", "name", "kind", "job_id")}


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "jobs.db")
    store.initialize()
    return store


def test_outreach_migrates_existing_schema_and_rows(tmp_path):
    path = tmp_path / "jobs.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE contacts (id INTEGER PRIMARY KEY, company TEXT NOT NULL, name TEXT NOT NULL);
            CREATE TABLE outreach_events (
                id INTEGER PRIMARY KEY,
                contact_id INTEGER NOT NULL REFERENCES contacts(id),
                kind TEXT NOT NULL,
                occurred_at TEXT NOT NULL
            );
            INSERT INTO contacts VALUES (7, 'Demo Robotics', 'Jordan Rivera');
            INSERT INTO outreach_events VALUES (21, 7, 'message', '2026-11-01');
        """)
    store = Store(path)
    store.initialize()
    store.initialize()  # The migration is idempotent.
    [contact] = store.list_contacts()
    assert contact == {
        "id": 7, "company": "Demo Robotics", "name": "Jordan Rivera", "kind": "other", "job_id": None,
        "source": "manual", "school": None, "profile_url": None, "mutuals": None, "role": None,
        "note": None, "source_url": None, "email": None, "connected_on": None,
    }
    assert store.outreach_due("2026-11-06") == [
        {**due_contact(contact), "action": "follow_up", "due_at": "2026-11-06T00:00:00+00:00", "days_waited": 5},
    ]
    event = store.log_outreach(7, "reply", at="2026-11-07", text="Please reach the hiring team.")
    assert event["id"] > 21
    assert event["text"] == "Please reach the hiring team."
    [due] = store.outreach_due("2026-11-07")
    assert due["action"] == "answer"


def test_contact_listing_ranks_warm_candidates_and_links_posting(store):
    job = Job("demo-1", "greenhouse", "Demo Robotics", "Robotics Engineer", "Remote",
              "https://example.com/jobs/1", "Hiring manager: Jordan Rivera.")
    store.save_jobs([job])
    store.add_contact("Demo Robotics", "Jordan Rivera", "recruiter")
    store.add_contact("Demo Robotics", "Jordan Rivera", "engineer")
    store.add_contact("Elsewhere", "Jordan Rivera", "engineer")
    manager = store.add_contact("Demo Robotics", "Jordan Rivera", "manager", job_id=job.url)
    store.add_contact("Demo Robotics", "Jordan Rivera", "other")
    store.add_contact("Demo Robotics", "Jordan Rivera", "connection")
    store.add_contact("Demo Robotics", "Jordan Rivera", "alum")

    result = store.list_contacts("demo robotics")
    assert [item["kind"] for item in result] == [
        "connection", "alum", "manager", "engineer", "other", "recruiter",
    ]
    assert result[2] == manager
    assert manager["job_id"] == "demo-1"
    assert len(store.list_contacts()) == 7
    with pytest.raises(ValueError, match="Job ID or URL"):
        store.add_contact("Demo Robotics", "Jordan Rivera", job_id="unknown")
    with pytest.raises(ValueError, match="Contact kind"):
        store.add_contact("Demo Robotics", "Jordan Rivera", "unknown")
    with pytest.raises(ValueError, match="name"):
        store.add_contact("Demo Robotics", "")


def test_outbound_log_requires_persons_confirmation(store):
    contact = store.add_contact("Demo Robotics", "Jordan Rivera")["id"]
    for kind in ("invite", "invite_note", "email", "message", "follow_up"):
        with pytest.raises(ValueError, match="confirm"):
            store.log_outreach(contact, kind, at="2026-11-01", text="Draft.")
    with pytest.raises(ValueError, match="Outreach event"):
        store.log_outreach(contact, "unknown")
    with pytest.raises(ValueError, match="Contact ID"):
        store.log_outreach(contact + 1, "reply")
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM outreach_events").fetchone()[0] == 0


def test_follow_up_and_close_count_from_original_message(store):
    contact = store.add_contact("Demo Robotics", "Jordan Rivera")
    message = store.log_outreach(contact["id"], "message", confirmed=True, at="2026-11-01T02:00:00+02:00")
    assert message["occurred_at"] == "2026-11-01T00:00:00+00:00"
    assert store.outreach_due("2026-11-05T23:59:59Z") == []
    assert store.outreach_due("2026-11-06") == [
        {**due_contact(contact), "action": "follow_up", "due_at": "2026-11-06T00:00:00+00:00", "days_waited": 5},
    ]
    store.log_outreach(contact["id"], "follow_up", confirmed=True, at="2026-11-07")
    assert store.outreach_due("2026-11-14T23:59:59Z") == []
    assert store.outreach_due("2026-11-15") == [
        {**due_contact(contact), "action": "close", "due_at": "2026-11-15T00:00:00+00:00", "days_waited": 14},
    ]
    store.log_outreach(contact["id"], "closed", at="2026-11-15")
    assert store.outreach_due("2026-11-16") == []


def test_due_prioritizes_replies_and_replays_events_by_date(store):
    reply = store.add_contact("Demo Robotics", "Jordan Rivera")["id"]
    follow_up = store.add_contact("Demo Robotics", "Jordan Rivera")["id"]
    close = store.add_contact("Demo Robotics", "Jordan Rivera")["id"]
    for contact, kind, at, confirmed in (
        (reply, "reply", "2026-11-17", False),
        (reply, "message", "2026-11-01", True),  # Reported after the reply.
        (follow_up, "email", "2026-11-13", True),
        (close, "invite_note", "2026-11-01", True),
    ):
        store.log_outreach(contact, kind, at=at, confirmed=confirmed)
    assert [(row["id"], row["action"]) for row in store.outreach_due("2026-11-18")] == [
        (reply, "answer"), (follow_up, "follow_up"), (close, "close"),
    ]
    store.log_outreach(reply, "message", at="2026-11-18", confirmed=True)
    store.log_outreach(follow_up, "routed", at="2026-11-18")
    store.log_outreach(close, "referred", at="2026-11-18")
    assert store.outreach_due("2026-11-22") == []
    assert [(row["id"], row["action"]) for row in store.outreach_due("2026-11-23")] == [
        (reply, "follow_up"),
    ]


def test_future_replies_and_bare_invites_do_not_change_follow_up_state(store):
    contact = store.add_contact("Demo Robotics", "Jordan Rivera")["id"]
    store.log_outreach(contact, "invite", confirmed=True, at="2026-11-01")
    store.log_outreach(contact, "accepted", at="2026-11-02")
    assert store.outreach_due("2026-11-15") == []
    store.log_outreach(contact, "message", confirmed=True, at="2026-11-16")
    store.log_outreach(contact, "reply", at="2026-11-23")
    assert [row["action"] for row in store.outreach_due("2026-11-21")] == ["follow_up"]
    assert [row["action"] for row in store.outreach_due("2026-11-23")] == ["answer"]
