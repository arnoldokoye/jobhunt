"""Operations shared by the command line and the local MCP server."""

import os
import re
import shutil
import sqlite3
import sys
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

import httpx
import yaml

from jobhunt.answers import plan_answers
from jobhunt.profile import EXAMPLE_PROFILE, load_profile, validate_profile
from jobhunt.rank import rank_job
from jobhunt.sources import DEFAULT_WORKERS, Job, board_key, load_boards, refresh_boards
from jobhunt.sources.urls import verify_destination
from jobhunt.store import DEFAULT_QUEUE_LIMIT, Store


_BOARD_OUTCOMES = ("complete", "filtered", "partial", "failed", "gone", "skipped_gone")


class JobHunt:
    def __init__(self, home: Path):
        self.home = home.expanduser().resolve()
        self.profile_path = self.home / "profile.yaml"
        self.store = Store(self.home / "jobs.db")

    def init(self, setup=None):
        if setup is not None:
            validate_profile(setup)
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            with open(self.profile_path, "x", encoding="utf-8", opener=_private_file) as profile:
                if setup:
                    profile.write(yaml.safe_dump({**load_profile(EXAMPLE_PROFILE), **setup}, sort_keys=False))
                else:
                    profile.write(EXAMPLE_PROFILE.read_text(encoding="utf-8"))
        except FileExistsError:
            pass
        try:
            with open(self.store.path, "xb", opener=_private_file):
                pass
        except FileExistsError:
            pass
        self.store.initialize()
        return {"profile": str(self.profile_path), "database": str(self.store.path)}

    def database(self):
        if not self.store.path.is_file():
            raise ValueError("Run jobhunt init first")
        self.store.initialize()
        return self.store

    def profile(self):
        if not self.profile_path.is_file():
            raise ValueError("Run jobhunt init first")
        return load_profile(self.profile_path)

    def find_jobs(
        self, search="", boards_path=None, *, ats=None, limit_boards=None,
        workers=DEFAULT_WORKERS, board_timeout=None, since_hours=None, progress=None,
    ):
        store = self.database()
        boards = [board for board in load_boards(boards_path) if ats is None or board["ats"] == ats]
        if not boards:
            raise ValueError("No boards match the selection")
        if type(workers) is not int or workers < 1:
            raise ValueError("Workers must be a positive integer")
        outcomes = dict.fromkeys(_BOARD_OUTCOMES, 0)
        gone = {(row["ats"], row["slug"]) for row in store.gone_boards()}
        active_boards = []
        for board in boards:
            if board_key(board) in gone:
                outcomes["skipped_gone"] += 1
            else:
                active_boards.append(board)
        if limit_boards is not None:
            if limit_boards < 1:
                raise ValueError("Board limit must be positive")
            active_boards = active_boards[:limit_boards]
        limits = httpx.Limits(max_connections=workers, max_keepalive_connections=workers)
        with httpx.Client(timeout=12.0, limits=limits, trust_env=False) as client:
            refreshes = refresh_boards(
                client, active_boards, search=search, workers=workers,
                board_timeout=board_timeout, since_hours=since_hours, progress=progress,
            )
        store.save_refreshes(refreshes)
        jobs = {}
        issues = []
        for refresh in refreshes:
            outcomes[refresh.status] += 1
            if refresh.status in {"partial", "failed", "gone"}:
                issues.append({
                    "ats": refresh.ats, "slug": refresh.slug, "status": refresh.status,
                    "reason": refresh.reason,
                })
            for job in refresh.jobs:
                item = asdict(job)
                del item["description"]
                jobs.setdefault(job.id, item)
        return {"jobs": list(jobs.values()), "boards": outcomes, "issues": issues}

    def gone_boards(self):
        return self.database().gone_boards()

    def rank_jobs(self, job_id=None):
        store = self.database()
        profile = self.profile()
        postings = store.jobs() if job_id is None else [store.get_job(job_id)]
        ranked = []
        for posting in postings:
            result = rank_job(Job(**posting), profile, review=profile.get("llm_review"))
            store.save_score(posting, result)
            ranked.append({"id": posting["id"], **result})
        return ranked

    def get_queue(self, limit=DEFAULT_QUEUE_LIMIT):
        missing = missing_preferences(self.profile())
        jobs, total = self.database().queue_page(limit, recent=bool(missing))
        return {
            "heading": "Recent postings (setup incomplete)" if missing else "Ranked postings",
            "banner": "Set " + ", ".join(missing) + " in profile.yaml to rank by fit." if missing else None,
            "jobs": jobs,
            "total": total,
        }

    def get_job(self, job_id):
        return self.database().get_job(job_id)

    def tailor_resume(self, job_id, out=None, *, backend=None):
        from jobhunt.tailor import tailor_resume

        job = Job(**self.get_job(job_id))
        source = self.profile().get("resume", {}).get("source") or "resume.md"
        source_path = self.home / Path(source).expanduser()
        folder = job.id if re.fullmatch(r"[a-zA-Z0-9_-]+", job.id) else sha256(job.id.encode()).hexdigest()
        output_dir = Path(out).expanduser() if out is not None else self.home / "tailored" / folder
        return tailor_resume(job, source_path, output_dir, backend=backend)

    def add_contact(self, company, name, kind="other", *, job_id=None):
        return self.database().add_contact(company, name, kind, job_id=job_id)

    def list_contacts(self, company=None):
        return self.database().list_contacts(company)

    def log_outreach(self, contact_id, kind, *, confirmed=False, at=None, text=None):
        return self.database().log_outreach(contact_id, kind, confirmed=confirmed, at=at, text=text)

    def outreach_due(self, at=None):
        return self.database().outreach_due(at)

    def fill_form(self, job_id, *, url=None, profile_dir=None, dry_run=False, _headless=False, _observe=None):
        # Resolve the selected job before starting the browser worker.
        self.get_job(job_id)
        from jobhunt.form_fill import fill_form

        return fill_form(self, job_id, url=url, profile_dir=profile_dir, dry_run=dry_run,
                         headless=_headless, observe=_observe)

    def check_destination(self, job_id, url):
        return verify_destination(self.get_job(job_id), url)

    def plan_answers(self, fields, job_id=None):
        employer = self.get_job(job_id)["company"] if job_id is not None else None
        return plan_answers(fields, self.profile(), employer=employer)

    def log_applied(self, job_id, confirmed, at=None):
        return self.database().log_applied(job_id, confirmed, at)

    def log_outcome(self, job_id, status, at=None):
        return self.database().log_outcome(job_id, status, at)

    def get_stats(self):
        return self.database().stats()

    def get_profile_facts(self):
        profile = self.profile()
        return {
            key: profile[key]
            for key in ("identity", "links", "education", "work_authorization")
            if key in profile
        }

    def _resume_pdf(self, profile):
        value = profile.get("resume", {}).get("pdf")
        if not value:
            return None
        try:
            path = (self.home / Path(value).expanduser()).resolve()
            if path.is_file():
                with path.open("rb") as pdf:
                    if pdf.read(5) == b"%PDF-":
                        return path
        except (OSError, RuntimeError, ValueError):
            pass
        return None

    def get_resume_path(self, job_id, url):
        if self.check_destination(job_id, url)["status"] != "verified":
            return {"status": "needs_user_check", "path": None}
        path = self._resume_pdf(self.profile())
        return {"status": "ready" if path else "missing_pdf", "path": str(path) if path else None}

    def doctor(self):
        report = {
            "python": {"version": sys.version.split()[0], "ok": sys.version_info >= (3, 11)},
        }
        try:
            profile = self.profile()
        except ValueError as exc:
            report["profile"] = {"ok": False, "reason": str(exc)}
            report["resume_pdf"] = {"ok": False}
        else:
            missing = missing_preferences(profile)
            if not profile.get("identity", {}).get("name"):
                missing.append("identity.name")
            report["profile"] = {"ok": not missing, "missing": missing}
            report["resume_pdf"] = {"ok": self._resume_pdf(profile) is not None}
        try:
            with self.database().connect() as db:
                ok = db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        except (ValueError, OSError, sqlite3.Error):
            ok = False
        report["database"] = {"ok": ok}
        report["mcp"] = {
            engine: {"cli_on_path": shutil.which(engine) is not None,
                     "registration_hint": f"{engine} mcp add jobhunt -- jobhunt mcp"}
            for engine in ("claude", "codex")
        }
        report["browser"] = (
            "Install Chromium with 'python -m playwright install chromium' for jobhunt fill. "
            "Verify access to Claude in Chrome or the Codex browser if you use it for manual fallback."
        )
        return report


def missing_preferences(profile):
    preferences = profile.get("preferences", {})
    education = profile.get("education", {})
    settings = {
        "preferences.title_keywords": preferences.get("title_keywords") or preferences.get("role_families"),
        "preferences.levels": preferences.get("levels"),
        "preferences.locations": preferences.get("locations"),
    }
    if set(preferences.get("levels", ())) & {"intern", "internship", "co-op"}:
        settings["education.degree_in_progress"] = education.get("degree_in_progress")
        settings["education.end"] = education.get("end")
    return [key for key, value in settings.items() if not value]


def _private_file(path, flags):
    return os.open(path, flags, 0o600)
