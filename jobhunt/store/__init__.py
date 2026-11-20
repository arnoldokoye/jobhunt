"""Local postings, scores, applications and outreach events."""

import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from itertools import groupby
import re
from urllib.parse import unquote, urlsplit

from jobhunt.people import (
    CONTACT_FIELDS, CONTACT_SOURCES, DEFAULT_WEEKLY_INVITE_CAP, company_key, contact_priority,
    normalize_company, normalize_text, profile_key,
)
from jobhunt.rank import DEFAULT_MIN_SCORE
from jobhunt.sources import UNKNOWN_TITLE, Job, canonical_url

STATUSES = ("oa", "phone_screen", "interview", "offer", "rejected", "ghosted")
CALLBACKS = {"oa", "phone_screen", "interview", "offer"}
CONTACT_KINDS = ("connection", "alum", "manager", "engineer", "other", "recruiter")
OUTREACH_KINDS = (
    "invite", "invite_note", "message", "email", "follow_up",
    "accepted", "reply", "routed", "referred", "closed",
)
_OUTBOUND_OUTREACH = {"invite", "invite_note", "message", "email", "follow_up"}
_INVITES = {"invite", "invite_note"}
_ENDED_OUTREACH = {"routed", "referred", "closed"}
_OUTREACH_PRIORITY = {"answer": 0, "follow_up": 1, "close": 2}
DEFAULT_QUEUE_LIMIT = 50
_QUEUE_ELIGIBLE = """NOT EXISTS (SELECT 1 FROM applications a WHERE a.job_id=j.id)
    AND (NOT EXISTS (SELECT 1 FROM board_jobs b WHERE b.job_id=j.id)
        OR EXISTS (SELECT 1 FROM board_jobs b WHERE b.job_id=j.id AND b.active=1))"""
_RANKED_QUEUE = "s.match_eligible = 1 AND s.score >= ?"
_SCORE_COLUMNS = {
    "profile_hash": "TEXT",
    "match_eligible": "INTEGER NOT NULL DEFAULT 0",
    "location_veto": "INTEGER NOT NULL DEFAULT 0",
}
_CONTACT_COLUMNS = {
    field: "TEXT NOT NULL DEFAULT 'manual'" if field == "source" else "TEXT"
    for field in CONTACT_FIELDS
}
_CONTACT_DETAILS = ", ".join(f"{name} {definition}" for name, definition in _CONTACT_COLUMNS.items())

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
    posted_at TEXT,
    first_seen TEXT
);
CREATE INDEX IF NOT EXISTS jobs_url ON jobs(url);
CREATE TABLE IF NOT EXISTS search_sightings (
    run_id TEXT NOT NULL,
    job_id TEXT NOT NULL REFERENCES jobs(id),
    is_new INTEGER NOT NULL,
    PRIMARY KEY (run_id, job_id)
);
{_BOARD_REFRESHES_SCHEMA}
CREATE TABLE IF NOT EXISTS deferred_board_attempts (
    ats TEXT NOT NULL,
    slug TEXT NOT NULL,
    started_at TEXT NOT NULL,
    PRIMARY KEY (ats, slug)
);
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
    details TEXT NOT NULL,
    profile_hash TEXT,
    match_eligible INTEGER NOT NULL DEFAULT 0,
    location_veto INTEGER NOT NULL DEFAULT 0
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
    job_id TEXT REFERENCES jobs(id),
    {_CONTACT_DETAILS}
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
        **_CONTACT_COLUMNS,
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


def _find_job(conn, identifier, *, required=True):
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (identifier,)).fetchone()
    if row is None and identifier.startswith("https://"):
        row = conn.execute("SELECT * FROM jobs WHERE url = ?", (canonical_url(identifier),)).fetchone()
    if row is None and required:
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


def _connection_name(row):
    name = normalize_text(row["name"])
    return (name, normalize_company(row["company"])) if name else None


def _matching_identity(keys, url):
    return bool(keys and (not url or "" in keys or url in keys))


def _index_connection(row, by_url, by_name, by_email):
    url = profile_key(row["profile_url"])
    if url:
        by_url.add(url)
    if name := _connection_name(row):
        by_name.setdefault(name, set()).add(url)
    if email := normalize_text(row["email"]):
        by_email.setdefault(email, set()).add(url)


def _invite_budget(conn, now, cap):
    since = now - timedelta(days=7)
    used = sum(
        since < datetime.fromisoformat(timestamp(row["occurred_at"])) <= now
        for row in conn.execute("SELECT occurred_at FROM outreach_events WHERE kind IN ('invite','invite_note')")
    )
    return {
        "used": used, "cap": cap, "remaining": max(0, cap - used),
        "warning": f"Weekly invite cap reached ({used} logged in the last 7 days, cap {cap})."
        if used >= cap else None,
    }


def _save_job(conn, job, *, preserve_unknown_fields=False, seen_at=None):
    previous = conn.execute("SELECT * FROM jobs WHERE id = ?", (job.id,)).fetchone()
    values = asdict(job)
    values["first_seen"] = (previous["first_seen"] if previous is not None else None) or job.first_seen or seen_at
    if previous is not None:
        values["posted_at"] = values["posted_at"] or previous["posted_at"]
        if job.source == "workday" and not values["description"]:
            values["description"] = previous["description"]
            if previous["description"] and (
                not values["location"] or re.fullmatch(r"\d+ locations?", values["location"], re.I)
            ):
                values["location"] = previous["location"] or values["location"]
        if preserve_unknown_fields:
            if values["title"] == UNKNOWN_TITLE:
                values["title"] = previous["title"]
            for field in ("description", "location"):
                if not values[field]:
                    values[field] = previous[field]
        if dict(previous) == values:
            return values, False
        conn.execute("DELETE FROM scores WHERE job_id = ?", (job.id,))
    conn.execute(
        """INSERT INTO jobs (id,source,company,title,location,url,description,posted_at,first_seen)
        VALUES (:id,:source,:company,:title,:location,:url,:description,:posted_at,:first_seen)
        ON CONFLICT(id) DO UPDATE SET source=excluded.source, company=excluded.company,
        title=excluded.title, location=excluded.location, url=excluded.url,
        description=excluded.description, posted_at=excluded.posted_at, first_seen=excluded.first_seen""",
        values,
    )
    return values, previous is None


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
            job_columns = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}
            score_columns = {row["name"] for row in conn.execute("PRAGMA table_info(scores)")}
            if (_board_refresh_needs_upgrade(conn) or list(_missing_outreach_columns(conn))
                    or "first_seen" not in job_columns or _SCORE_COLUMNS.keys() - score_columns):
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
                if "first_seen" not in {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}:
                    conn.execute("ALTER TABLE jobs ADD COLUMN first_seen TEXT")
                score_columns = {row["name"] for row in conn.execute("PRAGMA table_info(scores)")}
                for name, definition in _SCORE_COLUMNS.items():
                    if name not in score_columns:
                        conn.execute(f"ALTER TABLE scores ADD COLUMN {name} {definition}")
            conn.execute("CREATE INDEX IF NOT EXISTS scores_rank ON scores(profile_hash, score DESC, job_id)")

    def save_jobs(self, jobs):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            seen_at = timestamp()
            for job in jobs:
                _save_job(conn, job, seen_at=seen_at)

    def save_refreshes(self, refreshes, *, workday_scopes=None, per_ats=None,
                       rotation=None, budget=None, run_id=None, link_legacy=True, deferred_attempts=None):
        """Record board results and deactivate only jobs missing from a complete read."""
        if not refreshes and per_ats is None and rotation is None and not deferred_attempts:
            return {}
        with self.connect(budget=budget) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if deferred_attempts:
                conn.executemany(
                    """INSERT INTO deferred_board_attempts(ats,slug,started_at) VALUES (?,?,?)
                    ON CONFLICT(ats,slug) DO UPDATE SET started_at=excluded.started_at
                    WHERE excluded.started_at > deferred_board_attempts.started_at""",
                    ((*board, started_at) for board, started_at in deferred_attempts.items()),
                )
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
                return {}
            if link_legacy:
                self._link_legacy_boards(conn, {(result.ats, result.slug) for result in refreshes})

            saved = {}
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
                        values, created = _save_job(conn, job, preserve_unknown_fields=result.status == "partial",
                                                    seen_at=result.started_at)
                        saved[job.id] = values
                        if run_id is not None:
                            conn.execute("INSERT OR IGNORE INTO search_sightings (run_id,job_id,is_new) VALUES (?,?,?)",
                                         (run_id, job.id, created))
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
            return saved

    def _link_legacy_boards(self, conn, targets):
        legacy_rows = conn.execute(
            """SELECT id, source, url FROM jobs j
            WHERE NOT EXISTS (SELECT 1 FROM board_jobs b WHERE b.job_id=j.id)"""
        ).fetchall()
        for row in legacy_rows:
            key = _legacy_board(row)
            if key in targets:
                conn.execute("INSERT INTO board_jobs (ats,slug,job_id) VALUES (?,?,?)", (*key, row["id"]))

    def link_legacy_boards(self, targets, *, budget=None):
        with self.connect(budget=budget) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._link_legacy_boards(conn, set(targets))

    def board_search_times(self):
        with self.connect() as conn:
            return {(row["ats"], row["slug"]): row["started_at"] for row in conn.execute(
                """SELECT ats,slug,MAX(started_at) AS started_at FROM (
                    SELECT ats,slug,started_at FROM board_refreshes
                    UNION ALL SELECT ats,slug,started_at FROM deferred_board_attempts
                ) GROUP BY ats,slug""",
            )}

    def search_sightings_count(self, run_id):
        with self.connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM search_sightings WHERE run_id=?", (run_id,)).fetchone()[0]

    def search_rankings_page(self, run_id, *, profile_hash, min_score, limit, offset):
        sightings = """JOIN search_sightings r ON r.job_id=j.id
            WHERE r.run_id=? AND r.is_new=1 AND s.profile_hash=?"""
        with self.connect() as conn:
            return self._ranked_queue_page(conn, sightings, (run_id, profile_hash), min_score, limit, offset)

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

    def save_score(self, job, result, *, profile_hash=None):
        if not self.save_scores([(job, result)], profile_hash=profile_hash):
            raise ValueError("Posting changed during ranking. Run rank again.")

    def save_scores(self, scores, *, profile_hash):
        saved = set()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for job, result in scores:
                current = conn.execute("SELECT * FROM jobs WHERE id = ?", (job["id"],)).fetchone()
                if current is None or dict(current) != job:
                    continue
                conn.execute(
                    """INSERT INTO scores (job_id,score,details,profile_hash,match_eligible,location_veto)
                    VALUES (?,?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET
                        score=excluded.score, details=excluded.details, profile_hash=excluded.profile_hash,
                        match_eligible=excluded.match_eligible, location_veto=excluded.location_veto""",
                    (job["id"], result["score"], json.dumps(result), profile_hash,
                     bool(result.get("title_match") and result.get("level_match") and not result["vetoes"]),
                     any(veto["code"] == "location_outside_list" for veto in result["vetoes"])),
                )
                saved.add(job["id"])
        return saved

    def queue(self, limit=DEFAULT_QUEUE_LIMIT, *, recent=False):
        return self.queue_page(limit, recent=recent)[0]

    def jobs_needing_scores(self, profile_hash, *, after, limit):
        start = "j.id > ? AND" if after is not None else ""
        params = (after, profile_hash, limit) if after is not None else (profile_hash, limit)
        with self.connect() as conn:
            return [dict(row) for row in conn.execute(
                f"""SELECT j.* FROM jobs j LEFT JOIN scores s ON j.id=s.job_id
                WHERE {start} (s.profile_hash IS NOT ?
                    OR (julianday(j.posted_at) < julianday('now','-180 days')
                        AND json_extract(s.details, '$.stale') = 0))
                ORDER BY j.id LIMIT ?""",
                params,
            )]

    def rankings_page(self, profile_hash, *, limit, offset, strict_locations):
        visible = " AND s.location_veto=0" if strict_locations else ""
        with self.connect() as conn:
            conn.execute("BEGIN")
            count = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            scored, excluded = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(location_veto), 0) FROM scores WHERE profile_hash=?",
                (profile_hash,),
            ).fetchone()
            rows = conn.execute(
                f"""SELECT j.id,j.source,j.company,j.title,j.location,j.url,s.details
                FROM scores s JOIN jobs j ON j.id=s.job_id WHERE s.profile_hash=?{visible}
                ORDER BY s.score DESC,s.job_id LIMIT ? OFFSET ?""",
                (profile_hash, limit, offset),
            )
            jobs = []
            for row in rows:
                item = dict(row)
                item.update(json.loads(item.pop("details")))
                jobs.append(item)
            return {"jobs": jobs, "total": scored - (excluded if strict_locations else 0),
                    "scores_stale": count > scored, "unscored": count - scored}

    def queue_page(self, limit=DEFAULT_QUEUE_LIMIT, *, recent=False, offset=0, profile_hash=None,
                   min_score=DEFAULT_MIN_SCORE, count_unscored=False):
        if limit < 1 or offset < 0:
            raise ValueError("Queue limit must be positive and offset nonnegative")
        with self.connect() as conn:
            if not recent:
                page = self._ranked_queue_page(
                    conn, f"WHERE s.profile_hash IS ? AND {_QUEUE_ELIGIBLE}", (profile_hash,),
                    min_score, limit, offset, score_tiebreak=",julianday(j.posted_at) DESC,julianday(j.first_seen) DESC",
                )
                if count_unscored:
                    unscored = conn.execute(
                        f"""SELECT COUNT(*) FROM jobs j LEFT JOIN scores s ON j.id=s.job_id
                        WHERE {_QUEUE_ELIGIBLE} AND (s.job_id IS NULL OR s.profile_hash IS NOT ?)""",
                        (profile_hash,),
                    ).fetchone()[0]
                    return (*page, unscored)
                return page
            conn.execute("BEGIN")
            total = conn.execute(f"SELECT COUNT(*) FROM jobs j WHERE {_QUEUE_ELIGIBLE}").fetchone()[0]
            rows = conn.execute(
                f"""SELECT j.id,j.source,j.company,j.title,j.location,j.url,j.posted_at,j.first_seen
                FROM jobs j WHERE {_QUEUE_ELIGIBLE}
                ORDER BY julianday(j.posted_at) DESC,julianday(j.first_seen) DESC,j.id LIMIT ? OFFSET ?""",
                (limit, offset),
            )
            return [dict(row) for row in rows], total, 0

    def _ranked_queue_page(self, conn, filters, params, min_score, limit, offset, *, score_tiebreak=""):
        conn.execute("BEGIN")
        source = f"FROM scores s JOIN jobs j ON j.id=s.job_id {filters}"
        assessed, total = conn.execute(
            f"SELECT COUNT(*), COALESCE(SUM({_RANKED_QUEUE}), 0) {source}", (min_score, *params),
        ).fetchone()
        rows = conn.execute(
            f"""SELECT j.id,j.source,j.company,j.title,j.location,j.url,j.posted_at,j.first_seen,s.details
            {source} AND {_RANKED_QUEUE}
            ORDER BY s.score DESC{score_tiebreak},s.job_id LIMIT ? OFFSET ?""",
            (*params, min_score, limit, offset),
        )
        jobs = []
        for row in rows:
            item = dict(row)
            item["ranking"] = json.loads(item.pop("details"))
            jobs.append(item)
        return jobs, total, assessed - total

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

    def add_contact(self, company, name, kind="other", *, job_id=None, school=None, profile_url=None,
                    mutuals=None, source="manual", role=None, note=None, source_url=None):
        if not isinstance(company, str) or not company.strip():
            raise ValueError("Contact company must be nonempty text")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Contact name must be nonempty text")
        if kind not in CONTACT_KINDS:
            raise ValueError("Contact kind must be one of " + ", ".join(CONTACT_KINDS))
        if source not in CONTACT_SOURCES:
            raise ValueError("Contact source must be one of " + ", ".join(CONTACT_SOURCES))
        record = {
            "company": company.strip(), "name": name.strip(), "kind": kind, "job_id": job_id,
            "school": school, "profile_url": profile_url, "mutuals": mutuals, "source": source,
            "role": role, "note": note, "source_url": source_url, "email": None, "connected_on": None,
        }
        for field in CONTACT_FIELDS:
            value = record[field]
            if value is not None and not isinstance(value, str):
                raise ValueError(f"Contact {field} must be text")
        with self.connect() as conn:
            if job_id is not None:
                record["job_id"] = _find_job(conn, job_id)["id"]
            cursor = conn.execute(
                """INSERT INTO contacts (company,name,kind,job_id,school,profile_url,mutuals,source,role,note,source_url)
                VALUES (:company,:name,:kind,:job_id,:school,:profile_url,:mutuals,:source,:role,:note,:source_url)""",
                record,
            )
            return {"id": cursor.lastrowid, **record}

    def list_contacts(self, company=None):
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT * FROM contacts WHERE (? IS NULL OR company = ? COLLATE NOCASE)
                ORDER BY company COLLATE NOCASE,name COLLATE NOCASE,id""",
                (company, company),
            ).fetchall()
        priority = {kind: rank for rank, kind in enumerate(CONTACT_KINDS)}
        return sorted((dict(row) for row in rows), key=lambda row: priority.get(row["kind"], len(priority)))

    def contacts_for_job(self, target, *, school=None, aliases=None):
        aliases = aliases or {}
        with self.connect() as conn:
            job = _find_job(conn, target, required=False)
            company = job["company"] if job is not None else target
            job_id = job["id"] if job is not None else None
            target_key = company_key(company, aliases)
            rows = conn.execute("SELECT * FROM contacts ORDER BY name COLLATE NOCASE,id").fetchall()
        contacts = []
        school = normalize_text(school)
        for row in rows:
            if not target_key or company_key(row["company"], aliases) != target_key:
                continue
            contact = dict(row)
            priority, reason = contact_priority(contact, school, job_id)
            if normalize_company(company) != normalize_company(contact["company"]):
                reason += " (company alias)"
            contacts.append((priority, {**contact, "reason": reason}))
        contacts.sort(key=lambda item: item[0])
        return [{**contact, "rank": rank} for rank, (_, contact) in enumerate(contacts, start=1)]

    def import_linkedin_connections(self, rows, *, skipped=0, aliases=None, profile_hash=None,
                                    min_score=DEFAULT_MIN_SCORE):
        aliases = aliases or {}
        imported = matches = 0
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            previous = conn.execute("SELECT * FROM contacts WHERE source='connections_export'")
            by_url = set()
            by_name = {}
            by_email = {}
            for contact in previous:
                _index_connection(contact, by_url, by_name, by_email)
            queue_keys = {
                company_key(row["company"], aliases) for row in conn.execute(
                    f"""SELECT DISTINCT j.company FROM scores s JOIN jobs j ON s.job_id=j.id
                    WHERE s.profile_hash IS ? AND {_QUEUE_ELIGIBLE} AND {_RANKED_QUEUE}""",
                    (profile_hash, min_score),
                )
            } - {""}
            for row in rows:
                url = profile_key(row["profile_url"])
                name = _connection_name(row)
                email = normalize_text(row["email"])
                if (url and url in by_url
                        or name and _matching_identity(by_name.get(name), url)
                        or email and _matching_identity(by_email.get(email), url)):
                    skipped += 1
                    continue
                conn.execute(
                    """INSERT INTO contacts (company,name,kind,source,profile_url,email,role,connected_on)
                    VALUES (:company,:name,'connection','connections_export',:profile_url,:email,:role,:connected_on)""",
                    row,
                )
                _index_connection(row, by_url, by_name, by_email)
                imported += 1
                matches += company_key(row["company"], aliases) in queue_keys
        return {"imported": imported, "queue_matches": matches, "skipped": skipped}

    def outreach_report(self):
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT c.kind,c.source,group_concat(e.kind) AS events
                FROM contacts c LEFT JOIN outreach_events e ON e.contact_id=c.id GROUP BY c.id"""
            ).fetchall()
        result = {"by_kind": {}, "by_source": {}}
        for row in rows:
            events = set((row["events"] or "").split(","))
            touched = bool(events & _OUTBOUND_OUTREACH)
            replied = "reply" in events
            for key, value in (("by_kind", row["kind"]), ("by_source", row["source"])):
                counts = result[key].setdefault(value, {
                    "contacts": 0, "touched": 0, "replied": 0, "referred": 0, "touched_replies": 0,
                })
                counts["contacts"] += 1
                counts["touched"] += touched
                counts["replied"] += replied
                counts["referred"] += "referred" in events
                counts["touched_replies"] += touched and replied
        for groups in result.values():
            for counts in groups.values():
                replies = counts.pop("touched_replies")
                counts["reply_rate"] = replies / counts["touched"] if counts["touched"] >= 5 else None
        return result

    def log_outreach(self, contact_id, kind, *, confirmed=False, at=None, text=None,
                     invite_cap=DEFAULT_WEEKLY_INVITE_CAP):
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
            event = {"id": cursor.lastrowid, "contact_id": contact["id"], "kind": kind,
                     "occurred_at": when, "text": text}
            if kind in _INVITES:
                event["invite_budget"] = _invite_budget(conn, datetime.fromisoformat(when), invite_cap)
            return event

    def outreach_due(self, at=None):
        return self.outreach_schedule(at)["due"]

    def outreach_schedule(self, at=None, *, invite_cap=DEFAULT_WEEKLY_INVITE_CAP):
        now = datetime.fromisoformat(timestamp(at))
        with self.connect() as conn:
            conn.execute("BEGIN")
            invite_budget = _invite_budget(conn, now, invite_cap)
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
        due.sort(key=lambda row: (_OUTREACH_PRIORITY[row["action"]], row["due_at"], row["id"]))
        return {"due": due, "invite_budget": invite_budget}
