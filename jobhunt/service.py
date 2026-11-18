"""Operations shared by the command line and the local MCP server."""

import os
import re
import shutil
import sqlite3
import sys
import tempfile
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
    def __init__(self, home: Path, resume_override: str | None = None):
        self.home = home.expanduser().resolve()
        self.resume_override = resume_override or None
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
        self._initialize_database()
        return {"profile": str(self.profile_path), "database": str(self.store.path)}

    def save_profile(self, profile, *, original):
        validate_profile(profile)
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._initialize_database()
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.home, delete=False,
        ) as draft:
            path = Path(draft.name)
            try:
                yaml.safe_dump(profile, draft, sort_keys=False)
                draft.close()
                if original is None:
                    os.link(path, self.profile_path)
                elif self.profile_path.read_bytes() == original:
                    os.replace(path, self.profile_path)
                else:
                    raise ValueError("The profile changed during setup. Start setup again.")
            except (FileExistsError, FileNotFoundError) as exc:
                raise ValueError("The profile changed during setup. Start setup again.") from exc
            finally:
                path.unlink(missing_ok=True)
        return {"profile": str(self.profile_path), "database": str(self.store.path)}

    def _initialize_database(self):
        try:
            with open(self.store.path, "xb", opener=_private_file):
                pass
        except FileExistsError:
            pass
        self.store.initialize()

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
        source_path = self._resume_source(self.profile())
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

    def _resume_source(self, profile):
        source = profile.get("resume", {}).get("source") or "resume.md"
        return self.home / Path(source).expanduser()

    def _resume_pdf(self, profile):
        value = self.resume_override or profile.get("resume", {}).get("pdf")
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
        from jobhunt.browser_setup import INSTALL_FIX, chromium_installed
        from jobhunt.tailor.source import parse_source

        report = {
            "python": {"version": sys.version.split()[0], "ok": sys.version_info >= (3, 11)},
        }
        profile = {}
        try:
            profile = self.profile()
        except (ValueError, OSError) as exc:
            fix = ("Ask jobhunt to set up your profile in chat." if not self.profile_path.exists()
                   else "Check the local profile.yaml for errors and read permissions, then run doctor again.")
            report["profile"] = {
                "ok": False, "reason": str(exc) if self.profile_path.exists() else "No profile yet.",
                "fix": fix,
            }
        else:
            missing = missing_preferences(profile)
            if not profile.get("identity", {}).get("name"):
                missing.append("identity.name")
            report["profile"] = {"ok": not missing, "missing": missing}
            if missing:
                report["profile"]["fix"] = "Ask jobhunt to run profile setup and provide the missing details."

        report["resume_pdf"] = {"ok": self._resume_pdf(profile) is not None}
        if not report["resume_pdf"]["ok"]:
            report["resume_pdf"]["fix"] = (
                "Set Resume PDF to an existing PDF in the Claude extension settings or change the --resume path."
                if self.resume_override else
                "Run profile setup and give the path to your resume PDF, or set it in the Claude extension settings."
            )
        try:
            parse_source(self._resume_source(profile).read_text(encoding="utf-8"))
        except (ValueError, OSError):
            report["resume_source"] = {
                "ok": False,
                "fix": "Save your resume as resume.md in your jobhunt folder using examples/resume.example.md "
                       "as a template, or give its Markdown file path during profile setup.",
            }
        else:
            report["resume_source"] = {"ok": True}
        try:
            with self.database().connect() as db:
                ok = db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        except (ValueError, OSError, sqlite3.Error):
            ok = False
        report["database"] = {"ok": ok}
        if not ok:
            report["database"]["fix"] = (
                "Check that your jobhunt folder is writable and ask jobhunt to set up your profile."
                if not self.store.path.exists() else
                "Check that your jobhunt folder is writable. If the tracker still fails, ask your tester contact for help."
            )
        report["mcp"] = {
            engine: {"cli_on_path": shutil.which(engine) is not None,
                     "registration_hint": f"{engine} mcp add jobhunt -- jobhunt mcp"}
            for engine in ("claude", "codex")
        }
        report["browser"] = {"ok": chromium_installed()}
        if not report["browser"]["ok"]:
            report["browser"]["fix"] = INSTALL_FIX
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
