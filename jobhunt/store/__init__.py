"""Local postings, scores, applications and outreach events."""

import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from itertools import groupby
import re
from urllib.parse import unquote, urlsplit

from jobhunt.sources import UNKNOWN_TITLE, Job, canonical_url

STATUSES = ("oa", "phone_screen", "interview", "offer", "rejected", "ghosted")
CALLBACKS = {"oa", "phone_screen", "interview", "offer"}
CONTACT_KINDS = ("connection", "alum", "manager", "engineer", "other", "recruiter")
OUTREACH_KINDS = (
    "invite", "invite_note", "message", "email", "follow_up",
    "accepted", "reply", "routed", "referred", "closed",
)
_OUTBOUND_OUTREACH = {"invite", "invite_note", "message", "email", "follow_up"}
_ENDED_OUTREACH = {"routed", "referred", "closed"}
_OUTREACH_PRIORITY = {"answer": 0, "follow_up": 1, "close": 2}
DEFAULT_QUEUE_LIMIT = 50

_BOARD_REFRESHES_SCHEMA = """CREATE TABLE IF NOT EXISTS board_refreshes (
    ats TEXT NOT NULL,
    slug TEXT NOT NULL,
    started_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('complete','filtered','partial','failed','gone')),
    reason TEXT,
    PRIMARY KEY (ats, slug)
);"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    company TEXT NOT NULL,
    title TEXT NOT NULL,
    location TEXT NOT NULL,
    url TEXT NOT NULL,
    description TEXT NOT NULL,
    posted_at TEXT
);
CREATE INDEX IF NOT EXISTS jobs_url ON jobs(url);
{_BOARD_REFRESHES_SCHEMA}
CREATE TABLE IF NOT EXISTS workday_scans (
    slug TEXT NOT NULL,
    scope TEXT NOT NULL,
    last_success_at TEXT NOT NULL,
    newest_posted_at TEXT,
    job_ids TEXT NOT NULL,
    PRIMARY KEY (slug, scope)
);
CREATE TABLE IF NOT EXISTS discovery_summary (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    per_ats TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workday_rotation (
    slug TEXT PRIMARY KEY,
    run_started_at TEXT NOT NULL,
    deferred_at TEXT,
    position INTEGER
);
CREATE TABLE IF NOT EXISTS board_jobs (
    ats TEXT NOT NULL,
    slug TEXT NOT NULL,
    job_id TEXT NOT NULL REFERENCES jobs(id),
    last_seen TEXT,
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
    PRIMARY KEY (ats, slug, job_id)
);
CREATE INDEX IF NOT EXISTS board_jobs_active ON board_jobs(job_id, active);
CREATE TABLE IF NOT EXISTS scores (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id),
    score REAL NOT NULL,
    details TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY,
    job_id TEXT UNIQUE NOT NULL REFERENCES jobs(id),
    applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outcomes (
    id INTEGER PRIMARY KEY,
    application_id INTEGER NOT NULL REFERENCES applications(id),
    status TEXT NOT NULL CHECK(status IN
        ('oa','phone_screen','interview','offer','rejected','ghosted')),
    occurred_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS outcomes_application ON outcomes(application_id, occurred_at);
CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY,
    company TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'other',
    job_id TEXT REFERENCES jobs(id)
);
CREATE TABLE IF NOT EXISTS outreach_events (
    id INTEGER PRIMARY KEY,
    contact_id INTEGER NOT NULL REFERENCES contacts(id),
    kind TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    text TEXT
);
CREATE INDEX IF NOT EXISTS outreach_events_contact ON outreach_events(contact_id);
"""

_OUTREACH_COLUMNS = {
    "contacts": {
        "kind": "TEXT NOT NULL DEFAULT 'other'",
        "job_id": "TEXT REFERENCES jobs(id)",
    },
    "outreach_events": {"text": "TEXT"},
}


def timestamp(value=None):
    if value is None:
        return datetime.now(timezone.utc).isoformat()
    try:
        date = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("Use an ISO date or timestamp for --at") from exc
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return date.astimezone(timezone.utc).isoformat()


def _find_job(conn, identifier):
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (identifier,)).fetchone()
    if row is None and identifier.startswith("https://"):
        row = conn.execute("SELECT * FROM jobs WHERE url = ?", (canonical_url(identifier),)).fetchone()
    if row is None:
        raise ValueError("Job ID or URL was not found in the local database")
    return row


def _missing_outreach_columns(conn):
    for table, definitions in _OUTREACH_COLUMNS.items():
        columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        for name, definition in definitions.items():
            if name not in columns:
                yield table, name, definition


def _board_refresh_needs_upgrade(conn):
    schema = conn.execute("SELECT sql FROM sqlite_master WHERE name='board_refreshes'").fetchone()[0]
    return "'gone'" not in schema


def _outreach_state(events, now):
    """Derive the current thread state from dated events through the requested time."""
    state = None
    started = None
    followed_up = False
    for occurred, event in events:
        if occurred > now:
            break
        kind = event["event_kind"]
        if kind in {"message", "email", "invite_note"}:
            state, started, followed_up = "waiting", occurred, False
        elif kind == "follow_up":
            if state == "waiting":
                followed_up = True
            else:
                state, started, followed_up = "waiting", occurred, True
        elif kind == "reply":
            state, started = "answer", occurred
        elif kind in _ENDED_OUTREACH:
            state = None

    if state == "answer":
        return state, started, started
    if state == "waiting":
        days_waited = (now - started).days
        if days_waited >= 14:
            return "close", started, started + timedelta(days=14)
        if not followed_up and days_waited >= 5:
            return "follow_up", started, started + timedelta(days=5)
    return None


def _save_job(conn, job, *, preserve_unknown_fields=False):
    previous = conn.execute("SELECT * FROM jobs WHERE id = ?", (job.id,)).fetchone()
    values = asdict(job)
    if previous is not None:
        if job.source == "workday" and not values["description"]:
            values["description"] = previous["description"]
            if previous["description"] and (
                not values["location"] or re.fullmatch(r"\d+ locations?", values["location"], re.I)
            ):
                values["location"] = previous["location"] or values["location"]
        if preserve_unknown_fields:
            if values["title"] == UNKNOWN_TITLE:
                values["title"] = previous["title"]
            for field in ("description", "location", "posted_at"):
                if not values[field]:
                    values[field] = previous[field]
        if dict(previous) == values:
            return
        conn.execute("DELETE FROM scores WHERE job_id = ?", (job.id,))
    conn.execute(
        """INSERT INTO jobs (id,source,company,title,location,url,description,posted_at)
        VALUES (:id,:source,:company,:title,:location,:url,:description,:posted_at)
        ON CONFLICT(id) DO UPDATE SET source=excluded.source, company=excluded.company,
        title=excluded.title, location=excluded.location, url=excluded.url,
        description=excluded.description, posted_at=excluded.posted_at""",
        values,
    )


def _legacy_board(row):
    """Recover board membership for older rows with an identifiable hosted link."""
    parts = urlsplit(row["url"])
    path = parts.path.strip("/").split("/")
    ats = row["source"]
    if ats == "workday" and len(path) >= 3 and path[1] == "job":
        host = re.fullmatch(r"([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com", parts.hostname or "")
        if host:
            return ats, "/".join((*host.groups(), path[0]))
    ats_hosts = {
        "greenhouse": {"boards.greenhouse.io", "job-boards.greenhouse.io"},
        "lever": {"jobs.lever.co", "jobs.eu.lever.co"},
        "ashby": {"jobs.ashbyhq.com"},
    }
    if len(path) >= 2 and parts.hostname in ats_hosts.get(ats, ()):
        if ats != "greenhouse" or (len(path) >= 3 and path[1] == "jobs"):
            return ats, unquote(path[0])
    return None


class Store:
    def __init__(self, path):
        self.path = path

    @contextmanager
    def connect(self, *, budget=None):
        timeout = 5.0
        if budget is not None:
            budget.check_total()
            timeout = min(timeout, budget.time_left())
        with closing(sqlite3.connect(self.path, timeout=timeout)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            yield conn
            if budget is not None:
                budget.check_total()

    def initialize(self, *, budget=None):
        with self.connect(budget=budget) as conn:
            conn.executescript(SCHEMA)
            if _board_refresh_needs_upgrade(conn) or list(_missing_outreach_columns(conn)):
                conn.execute("BEGIN IMMEDIATE")
                if _board_refresh_needs_upgrade(conn):
                    conn.execute("ALTER TABLE board_refreshes RENAME TO board_refreshes_old")
                    conn.execute(_BOARD_REFRESHES_SCHEMA)
                    conn.execute("""INSERT INTO board_refreshes (ats,slug,started_at,status,reason)
                        SELECT ats,slug,started_at,
                            CASE WHEN status='failed' AND reason='HTTP 404' THEN 'gone' ELSE status END,
                            reason FROM board_refreshes_old""")
                    conn.execute("DROP TABLE board_refreshes_old")
                for table, name, definition in list(_missing_outreach_columns(conn)):
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

    def save_jobs(self, jobs):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for job in jobs:
                _save_job(conn, job)

    def save_refreshes(self, refreshes, *, workday_scopes=None, per_ats=None,
                       rotation=None, budget=None):
        """Record board results and deactivate only jobs missing from a complete read."""
        if not refreshes and per_ats is None and rotation is None:
            return
        with self.connect(budget=budget) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if per_ats is not None:
                conn.execute(
                    """INSERT INTO discovery_summary (id, per_ats) VALUES (1, ?)
                    ON CONFLICT(id) DO UPDATE SET per_ats=excluded.per_ats""",
                    (json.dumps(per_ats),),
                )
            if rotation is not None:
                started_at, planned, deferred = rotation
                conn.executemany(
                    """INSERT INTO workday_rotation (slug,run_started_at,deferred_at,position)
                    VALUES (?,?,?,?) ON CONFLICT(slug) DO UPDATE SET
                    run_started_at=excluded.run_started_at,
                    deferred_at=CASE WHEN excluded.position IS NOT NULL
                        THEN COALESCE(workday_rotation.deferred_at,excluded.deferred_at) END,
                    position=CASE WHEN excluded.position IS NOT NULL
                        THEN COALESCE(workday_rotation.position,excluded.position) END
                    WHERE excluded.run_started_at > workday_rotation.run_started_at""",
                    ((slug, started_at, started_at if slug in deferred else None,
                      position if slug in deferred else None)
                     for position, slug in enumerate(planned)),
                )
            if not refreshes:
                return
            targets = {(result.ats, result.slug) for result in refreshes}
            legacy_rows = conn.execute(
                """SELECT id, source, url FROM jobs j
                WHERE NOT EXISTS (SELECT 1 FROM board_jobs b WHERE b.job_id=j.id)"""
            ).fetchall()
            for row in legacy_rows:
                key = _legacy_board(row)
                if key in targets:
                    conn.execute(
                        "INSERT INTO board_jobs (ats,slug,job_id) VALUES (?,?,?)",
                        (*key, row["id"]),
                    )

            saved = set()
            for result in refreshes:
                key = (result.ats, result.slug)
                cursor = conn.execute(
                    """INSERT INTO board_refreshes (ats,slug,started_at,status,reason)
                    VALUES (?,?,?,?,?) ON CONFLICT(ats,slug) DO UPDATE SET
                    started_at=excluded.started_at, status=excluded.status, reason=excluded.reason
                    WHERE excluded.started_at > board_refreshes.started_at""",
                    (*key, result.started_at, result.status, result.reason),
                )
                if cursor.rowcount == 0:
                    continue
                for job in result.jobs:
                    if job.id not in saved:
                        _save_job(conn, job, preserve_unknown_fields=result.status == "partial")
                        saved.add(job.id)
                    conn.execute(
                        """INSERT INTO board_jobs (ats,slug,job_id,last_seen) VALUES (?,?,?,?)
                        ON CONFLICT(ats,slug,job_id) DO UPDATE SET
                        last_seen=excluded.last_seen, active=1""",
                        (*key, job.id, result.started_at),
                    )
                if result.status == "complete":
                    conn.execute(
                        """UPDATE board_jobs SET active=0 WHERE ats=? AND slug=?
                        AND active=1 AND (last_seen IS NULL OR last_seen < ?)""",
                        (*key, result.started_at),
                    )
                if result.status in {"complete", "filtered"} and result.ats == "workday" and workday_scopes:
                    conn.execute(
                        """INSERT INTO workday_scans (slug,scope,last_success_at,newest_posted_at,job_ids)
                        VALUES (?,?,?,?,?) ON CONFLICT(slug,scope) DO UPDATE SET
                        last_success_at=excluded.last_success_at,
                        newest_posted_at=excluded.newest_posted_at, job_ids=excluded.job_ids""",
                        (result.slug, workday_scopes[result.slug], result.started_at,
                         result.newest_posted_at, json.dumps([job.id for job in result.jobs])),
                    )

    def recent_workday_scans(self, since):
        """Load successful scoped listings, retaining empty results as cache hits."""
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT s.slug, s.scope, j.* FROM workday_scans s
                LEFT JOIN json_each(s.job_ids) ids
                LEFT JOIN board_jobs b ON b.ats='workday' AND b.slug=s.slug AND b.active=1 AND b.job_id=ids.value
                LEFT JOIN jobs j ON j.id=b.job_id
                WHERE s.last_success_at >= ? ORDER BY s.slug, s.scope, ids.key""",
                (since,),
            )
            scans = {}
            for row in rows:
                item = dict(row)
                jobs = scans.setdefault((item.pop("slug"), item.pop("scope")), [])
                if item["id"] is not None:
                    jobs.append(Job(**item))
            return scans

    def workday_history(self):
        """Return latest successes across search scopes and latest attempts by board."""
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT r.slug, r.started_at, MAX(s.last_success_at) AS scoped_success, r.status
                FROM board_refreshes r LEFT JOIN workday_scans s ON r.slug=s.slug
                WHERE r.ats='workday' GROUP BY r.slug"""
            )
            return {
                row["slug"]: (
                    max(row["scoped_success"] or "",
                        row["started_at"] if row["status"] in {"complete", "filtered"} else ""),
                    row["started_at"],
                )
                for row in rows
            }

    def pending_workday(self):
        with self.connect() as conn:
            return [row["slug"] for row in conn.execute(
                "SELECT slug FROM workday_rotation WHERE position IS NOT NULL ORDER BY deferred_at, position, slug",
            )]

    def last_discovery_summary(self):
        with self.connect() as conn:
            row = conn.execute("SELECT per_ats FROM discovery_summary WHERE id=1").fetchone()
            return json.loads(row["per_ats"]) if row else None

    def save_workday_detail(self, original, detail):
        """Merge lazy details without replacing a concurrent listing update."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = Job(**dict(_find_job(conn, original.id)))
            if current.url == original.url and not current.description:
                current = replace(
                    current, description=detail.description,
                    title=detail.title if current.title == UNKNOWN_TITLE else current.title,
                    location=detail.location if current.location == original.location else current.location,
                )
                _save_job(conn, current)
            return asdict(current)

    def gone_boards(self):
        with self.connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM board_refreshes WHERE status='gone' ORDER BY ats, slug"
            )]

    def jobs(self):
        with self.connect() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM jobs ORDER BY id")]

    def get_job(self, job_id):
        with self.connect() as conn:
            return dict(_find_job(conn, job_id))

    def save_score(self, job, result):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute("SELECT * FROM jobs WHERE id = ?", (job["id"],)).fetchone()
            if current is None or dict(current) != job:
                raise ValueError("Posting changed during ranking. Run rank again.")
            conn.execute(
                """INSERT INTO scores (job_id,score,details) VALUES (?,?,?)
                ON CONFLICT(job_id) DO UPDATE SET score=excluded.score,details=excluded.details""",
                (job["id"], result["score"], json.dumps(result)),
            )

    def queue(self, limit=DEFAULT_QUEUE_LIMIT, *, recent=False):
        return self.queue_page(limit, recent=recent)[0]

    def queue_page(self, limit=DEFAULT_QUEUE_LIMIT, *, recent=False):
        if limit < 1:
            raise ValueError("Queue limit must be positive")
        ranking_filter = "" if recent else "AND json_array_length(s.details, '$.vetoes') = 0"
        order = "" if recent else "s.score DESC,"
        with self.connect() as conn:
            rows = conn.execute(
                f"""SELECT j.id,j.source,j.company,j.title,j.location,j.url,j.posted_at,s.details,
                    COUNT(*) OVER () AS total
                FROM jobs j LEFT JOIN scores s ON j.id=s.job_id
                WHERE NOT EXISTS (SELECT 1 FROM applications a WHERE a.job_id=j.id)
                    AND (NOT EXISTS (SELECT 1 FROM board_jobs b WHERE b.job_id=j.id)
                        OR EXISTS (SELECT 1 FROM board_jobs b WHERE b.job_id=j.id AND b.active=1))
                    {ranking_filter}
                ORDER BY {order}julianday(j.posted_at) DESC,j.id LIMIT ?""",
                (limit,),
            ).fetchall()
        output = []
        for row in rows:
            item = dict(row)
            del item["total"]
            details = item.pop("details")
            if not recent and details is not None:
                item["ranking"] = json.loads(details)
            output.append(item)
        return output, rows[0]["total"] if rows else 0

    def log_applied(self, job_id, confirmed, at=None):
        if confirmed is not True:
            raise ValueError("Ask the person to confirm they applied before logging it")
        when = timestamp(at)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job_id = _find_job(conn, job_id)["id"]
            conn.execute(
                """INSERT INTO applications (job_id,applied_at) VALUES (?,?)
                ON CONFLICT(job_id) DO NOTHING""",
                (job_id, when),
            )
            row = conn.execute("SELECT * FROM applications WHERE job_id = ?", (job_id,)).fetchone()
            return dict(row)

    def log_outcome(self, job_id, status, at=None):
        if status not in STATUSES:
            raise ValueError("Outcome must be one of " + ", ".join(STATUSES))
        when = timestamp(at)
        with self.connect() as conn:
            job_id = _find_job(conn, job_id)["id"]
            app = conn.execute("SELECT * FROM applications WHERE job_id = ?", (job_id,)).fetchone()
            if app is None:
                raise ValueError("Log the confirmed application before its outcome")
            if datetime.fromisoformat(when) < datetime.fromisoformat(app["applied_at"]):
                raise ValueError("Outcome cannot precede application")
            cursor = conn.execute(
                "INSERT INTO outcomes (application_id,status,occurred_at) VALUES (?,?,?)",
                (app["id"], status, when),
            )
            return {"id": cursor.lastrowid, "job_id": job_id, "status": status, "occurred_at": when}

    def stats(self):
        counts = dict.fromkeys(("applied", *STATUSES), 0)
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT a.id, o.status FROM applications a
                LEFT JOIN outcomes o ON o.application_id=a.id
                ORDER BY a.id, julianday(o.occurred_at), o.id"""
            ).fetchall()
        latest = {}
        callbacks = set()
        for row in rows:
            status = row["status"] or "applied"
            latest[row["id"]] = status
            if status in CALLBACKS:
                callbacks.add(row["id"])
        for status in latest.values():
            counts[status] += 1
        return {"applications": len(latest), "callbacks": len(callbacks), "latest_status": counts}

    def add_contact(self, company, name, kind="other", *, job_id=None):
        if not isinstance(company, str) or not company.strip():
            raise ValueError("Contact company must be nonempty text")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Contact name must be nonempty text")
        if kind not in CONTACT_KINDS:
            raise ValueError("Contact kind must be one of " + ", ".join(CONTACT_KINDS))
        company, name = company.strip(), name.strip()
        with self.connect() as conn:
            if job_id is not None:
                job_id = _find_job(conn, job_id)["id"]
            cursor = conn.execute(
                "INSERT INTO contacts (company,name,kind,job_id) VALUES (?,?,?,?)",
                (company, name, kind, job_id),
            )
            return {"id": cursor.lastrowid, "company": company, "name": name, "kind": kind, "job_id": job_id}

    def list_contacts(self, company=None):
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT id,company,name,kind,job_id FROM contacts
                WHERE (? IS NULL OR company = ? COLLATE NOCASE)
                ORDER BY company COLLATE NOCASE,name COLLATE NOCASE,id""",
                (company, company),
            ).fetchall()
        priority = {kind: rank for rank, kind in enumerate(CONTACT_KINDS)}
        return sorted((dict(row) for row in rows), key=lambda row: priority.get(row["kind"], len(priority)))

    def log_outreach(self, contact_id, kind, *, confirmed=False, at=None, text=None):
        if kind not in OUTREACH_KINDS:
            raise ValueError("Outreach event must be one of " + ", ".join(OUTREACH_KINDS))
        if kind in _OUTBOUND_OUTREACH and confirmed is not True:
            raise ValueError("Ask the person to confirm they sent the outreach before logging it")
        if text is not None and not isinstance(text, str):
            raise ValueError("Outreach event text must be text")
        when = timestamp(at)
        with self.connect() as conn:
            contact = conn.execute("SELECT id FROM contacts WHERE id = ?", (contact_id,)).fetchone()
            if contact is None:
                raise ValueError("Contact ID was not found in the local database")
            cursor = conn.execute(
                "INSERT INTO outreach_events (contact_id,kind,occurred_at,text) VALUES (?,?,?,?)",
                (contact["id"], kind, when, text),
            )
            return {"id": cursor.lastrowid, "contact_id": contact["id"], "kind": kind,
                    "occurred_at": when, "text": text}

    def outreach_due(self, at=None):
        now = datetime.fromisoformat(timestamp(at))
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT c.id,c.company,c.name,c.kind,c.job_id,e.id AS event_id,
                          e.kind AS event_kind,e.occurred_at
                FROM contacts c JOIN outreach_events e ON e.contact_id=c.id ORDER BY c.id"""
            ).fetchall()
        due = []
        for _, group in groupby(rows, key=lambda row: row["id"]):
            events = [(datetime.fromisoformat(timestamp(row["occurred_at"])), row) for row in group]
            events.sort(key=lambda item: (item[0], item[1]["event_id"]))
            state = _outreach_state(events, now)
            if state is None:
                continue
            action, started, deadline = state
            first = events[0][1]
            contact = {key: first[key] for key in ("id", "company", "name", "kind", "job_id")}
            due.append({
                **contact, "action": action, "due_at": deadline.isoformat(), "days_waited": (now - started).days,
            })
        return sorted(due, key=lambda row: (_OUTREACH_PRIORITY[row["action"]], row["due_at"], row["id"]))
