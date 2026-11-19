"""Operations shared by the command line and the local MCP server."""

import json
import math
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from queue import Empty, Queue
from threading import Thread

import httpx
import yaml

from jobhunt.answers import plan_answers
from jobhunt.people import DEFAULT_WEEKLY_INVITE_CAP, load_company_aliases, read_linkedin_connections
from jobhunt.profile import EXAMPLE_PROFILE, load_profile, validate_profile
from jobhunt.rank import rank_job
from jobhunt.sources import (
    DEFAULT_TIME_BUDGET, DEFAULT_WORKERS, MAX_WORKERS, RUN_BUDGET_REACHED, WORKDAY_BUDGET_REACHED,
    WORKDAY_RATE_LIMITED, BoardFetchError, DiscoveryBudget, Job, board_key, load_boards,
    load_workday_detail, refresh_boards,
)
from jobhunt.sources.urls import verify_destination
from jobhunt.store import DEFAULT_QUEUE_LIMIT, Store


DEFAULT_REFRESH_HOURS = 0
_ATS = ("greenhouse", "lever", "ashby", "workday")
_BOARD_OUTCOMES = ("complete", "filtered", "partial", "failed", "gone", "skipped_gone", "skipped_recent")


def _discovery_counts():
    return {provider: dict.fromkeys(("ok", "partial", "failed"), 0) for provider in _ATS}


def discovery_timeout_result(elapsed):
    return {
        "jobs": [], "boards": dict.fromkeys(_BOARD_OUTCOMES, 0), "issues": [],
        "per_ats": _discovery_counts(), "workday_rotation_slice_size": 0,
        "workday_coverage": {"successful": 0, "total": 0}, "deferred": dict.fromkeys(_ATS, 0),
        "time_budget_exhausted": True, "elapsed_seconds": elapsed,
        "summary": f"{RUN_BUDGET_REACHED} before a complete report was ready.",
    }


def _workday_slugs(boards):
    return {board_key(board)[1] for board in boards if board["ats"] == "workday"}


def _workday_coverage(slugs, history):
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=24)
    successful = sum(
        slug in slugs and bool(success) and since <= datetime.fromisoformat(success) <= now
        for slug, (success, _) in history.items()
    )
    return {"successful": successful, "total": len(slugs)}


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

    def database(self, *, budget=None):
        if not self.store.path.is_file():
            raise ValueError("Run jobhunt init first")
        self.store.initialize(budget=budget)
        return self.store

    def profile(self):
        if not self.profile_path.is_file():
            raise ValueError("Run jobhunt init first")
        return load_profile(self.profile_path)

    def find_jobs(
        self, search="", boards_path=None, *, ats=None, limit_boards=None,
        workers=DEFAULT_WORKERS, board_timeout=None, since_hours=None, progress=None,
        refresh_hours=DEFAULT_REFRESH_HOURS, full=False, time_budget=DEFAULT_TIME_BUDGET,
        started_at=None,
    ):
        budget = DiscoveryBudget(time_budget) if started_at is None else DiscoveryBudget(time_budget, started_at)
        response = Queue(maxsize=1)

        def run():
            try:
                response.put(self._find_jobs(
                    budget, search, boards_path, ats=ats, limit_boards=limit_boards,
                    workers=workers, board_timeout=board_timeout, since_hours=since_hours,
                    progress=progress, refresh_hours=refresh_hours, full=full,
                ))
            except Exception as exc:
                response.put(exc)

        # Bound local setup and finalization as well as the network workers.
        if budget.time_left():
            Thread(target=run, daemon=True).start()
            try:
                result = response.get(timeout=budget.time_left())
            except Empty:
                pass
            else:
                if not isinstance(result, Exception):
                    return result
                if not isinstance(result, TimeoutError) or budget.time_left():
                    raise result
        return discovery_timeout_result(budget.elapsed())

    def _find_jobs(self, budget, search, boards_path, *, ats, limit_boards, workers,
                   board_timeout, since_hours, progress, refresh_hours, full):
        run_started_at = datetime.now(timezone.utc).isoformat()
        store = self.database(budget=budget)
        catalog = load_boards(boards_path)
        budget.check_total()
        boards = [board for board in catalog if ats is None or board["ats"] == ats]
        if not boards:
            raise ValueError("No boards match the selection")
        if type(workers) is not int or workers < 1:
            raise ValueError("Workers must be a positive integer")
        if (isinstance(refresh_hours, bool) or not isinstance(refresh_hours, (int, float))
                or not math.isfinite(refresh_hours) or refresh_hours < 0):
            raise ValueError("Refresh hours must be a nonnegative number")
        now = datetime.now(timezone.utc)
        try:
            recent_since = (now - timedelta(hours=refresh_hours)).isoformat() if refresh_hours else None
        except OverflowError as exc:
            raise ValueError("Refresh hours is outside the supported range") from exc
        cutoff = None
        if since_hours is not None:
            if type(since_hours) is not int or since_hours < 1:
                raise ValueError("Since hours must be a positive integer")
            try:
                cutoff = now - timedelta(hours=since_hours)
            except OverflowError as exc:
                raise ValueError("Since hours is outside the supported range") from exc
        workers = min(workers, MAX_WORKERS)
        outcomes = dict.fromkeys(_BOARD_OUTCOMES, 0)
        per_ats = _discovery_counts()
        gone = {(row["ats"], row["slug"]) for row in store.gone_boards()}
        preferences = {}
        if any(board["ats"] == "workday" for board in boards) and self.profile_path.is_file():
            preferences = self.profile().get("preferences") or {}
        favorite_names = {name.strip().casefold() for name in preferences.get("favorite_companies") or []}
        favorites = set()
        active_boards = []
        workday_boards = {}
        for board in boards:
            provider, slug = board_key(board)
            if provider == "workday" and (
                board["company"].strip().casefold() in favorite_names
                or slug.split("/")[0].casefold() in favorite_names
            ):
                favorites.add(slug)
            if (provider, slug) in gone and not (provider == "workday" and slug in favorites):
                outcomes["skipped_gone"] += 1
            elif provider == "workday":
                workday_boards.setdefault(slug, board)
                if full:
                    active_boards.append(board)
            else:
                active_boards.append(board)
        rotation_size = 0
        if workday_boards:
            pending = {slug: index for index, slug in enumerate(store.pending_workday())}
            if full:
                if pending:
                    ordered_workday = iter(sorted(
                        (board for board in active_boards if board["ats"] == "workday"),
                        key=lambda board: pending.get(board_key(board)[1], len(pending)),
                    ))
                    active_boards = [next(ordered_workday) if board["ats"] == "workday" else board
                                     for board in active_boards]
            else:
                history = store.workday_history()
                # Break success ties by oldest attempt so persistently failing boards
                # take turns after boards deferred by an earlier run.
                ordered = sorted(workday_boards, key=lambda slug: (
                    pending.get(slug, len(pending)), history.get(slug, ("", "")),
                ))
                rotation_size = math.ceil(len(workday_boards) / 4)
                selected = set(ordered[:rotation_size]) | favorites
                active_boards.extend(workday_boards[slug] for slug in ordered if slug in selected)
        if limit_boards is not None:
            if limit_boards < 1:
                raise ValueError("Board limit must be positive")
            active_boards = active_boards[:limit_boards]
        has_workday = any(board["ats"] == "workday" for board in active_boards)
        new_grad = any(level.strip().casefold() == "new grad" for level in preferences.get("levels") or [])
        workday_scopes = {}
        cached = store.recent_workday_scans(recent_since) if has_workday and recent_since and not full else {}
        scan_boards = []
        jobs = {}

        def add_job(job):
            item = asdict(job)
            del item["description"]
            jobs.setdefault(job.id, item)

        for board in active_boards:
            provider, slug = board_key(board)
            if provider == "workday":
                scope = json.dumps([search.strip(), new_grad, since_hours, bool(board.get("favorite"))])
                workday_scopes[slug] = scope
                if slug not in favorites and (slug, scope) in cached:
                    outcomes["skipped_recent"] += 1
                    for job in cached[slug, scope]:
                        if cutoff and job.posted_at and datetime.fromisoformat(job.posted_at) + timedelta(days=1) <= cutoff:
                            continue
                        add_job(job)
                    continue
            scan_boards.append(board)
        limits = httpx.Limits(max_connections=workers, max_keepalive_connections=workers)
        refreshes = []
        if scan_boards:
            with httpx.Client(timeout=12.0, limits=limits, trust_env=False) as client:
                refreshes = refresh_boards(
                    client, scan_boards, search=search, workers=workers, new_grad=new_grad,
                    board_timeout=board_timeout, since_hours=since_hours, progress=progress, budget=budget,
                )
        issues = []
        for refresh in refreshes:
            outcomes[refresh.status] += 1
            count_as = {"complete": "ok", "filtered": "ok", "gone": "failed"}.get(refresh.status, refresh.status)
            per_ats[refresh.ats][count_as] += 1
            if refresh.status in {"partial", "failed", "gone"}:
                issues.append({
                    "ats": refresh.ats, "slug": refresh.slug, "status": refresh.status,
                    "reason": refresh.reason,
                })
            for job in refresh.jobs:
                add_job(job)
        deferred = dict.fromkeys(_ATS, 0)
        for provider, _ in budget.deferred:
            deferred[provider] += 1
        rotation = (run_started_at, workday_scopes, {
            slug for provider, slug in budget.deferred if provider == "workday"
        }) if workday_scopes else None
        store.save_refreshes(refreshes, workday_scopes=workday_scopes, per_ats=per_ats, rotation=rotation, budget=budget)
        coverage = _workday_coverage(_workday_slugs(catalog), store.workday_history())
        elapsed = budget.elapsed()
        reasons = set(budget.deferred.values())
        exhausted = RUN_BUDGET_REACHED in reasons
        summary = [f"Discovery recorded results for {len(refreshes):,} boards and found {len(jobs):,} jobs "
                   f"in {elapsed:.2f} seconds."]
        if exhausted:
            summary.append(f"{RUN_BUDGET_REACHED}.")
        if WORKDAY_BUDGET_REACHED in reasons:
            summary.append(f"{WORKDAY_BUDGET_REACHED}.")
        if budget.workday_rate_limited:
            summary.append(f"{WORKDAY_RATE_LIMITED}.")
        if deferred["workday"]:
            summary.append(f"{deferred['workday']:,} unfinished Workday boards have priority in the next rotation.")
        other_deferred = sum(deferred.values()) - deferred["workday"]
        if other_deferred:
            summary.append(f"{other_deferred:,} other boards were deferred.")
        return {
            "jobs": list(jobs.values()), "boards": outcomes, "issues": issues, "per_ats": per_ats,
            "workday_rotation_slice_size": rotation_size,
            "workday_coverage": coverage, "deferred": deferred,
            "time_budget_exhausted": exhausted, "elapsed_seconds": elapsed, "summary": " ".join(summary),
        }

    def gone_boards(self):
        return self.database().gone_boards()

    def board_coverage(self, boards_path=None):
        store = self.database()
        return {
            "per_ats": store.last_discovery_summary(),
            "workday_coverage": _workday_coverage(_workday_slugs(load_boards(boards_path)), store.workday_history()),
        }

    def rank_jobs(self, job_id=None):
        store = self.database()
        profile = self.profile()
        postings = store.jobs() if job_id is None else [store.get_job(job_id)]
        review = profile.get("llm_review")
        ranked = []
        for posting in postings:
            if review:
                posting = self._with_workday_detail(store, posting)
            result = rank_job(Job(**posting), profile, review=review)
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

    def get_job(self, job_id, *, details=True):
        store = self.database()
        posting = store.get_job(job_id)
        return self._with_workday_detail(store, posting) if details else posting

    def _with_workday_detail(self, store, posting):
        if posting["source"] != "workday" or posting["description"]:
            return posting
        original = Job(**posting)
        try:
            with httpx.Client(timeout=12.0, trust_env=False) as client:
                detail = load_workday_detail(client, original)
        except (BoardFetchError, httpx.HTTPError):
            return posting
        return store.save_workday_detail(original, detail)

    def import_resume(self, path, *, confirm_token=None):
        from jobhunt.tailor.importer import import_resume

        target = self.home / "resume.md"
        result = import_resume(path, target, confirm_token=confirm_token)
        if result["status"] == "preview" and self.profile_path.is_file():
            try:
                source = self._resume_source(self.profile()).resolve()
            except (ValueError, OSError, RuntimeError):
                pass
            else:
                if source != target:
                    result["warnings"].append(
                        "Your profile specifies a different tailoring source. "
                        "Clear resume.source in your profile to tailor from this import."
                    )
        return result

    def tailor_resume(self, job_id, out=None, *, backend=None):
        from jobhunt.tailor import tailor_resume

        job = Job(**self.get_job(job_id))
        source_path = self._resume_source(self.profile())
        folder = job.id if re.fullmatch(r"[a-zA-Z0-9_-]+", job.id) else sha256(job.id.encode()).hexdigest()
        output_dir = Path(out).expanduser() if out is not None else self.home / "tailored" / folder
        return tailor_resume(job, source_path, output_dir, backend=backend)

    def add_contact(self, company, name, kind="other", **details):
        return self.database().add_contact(company, name, kind, **details)

    def list_contacts(self, company=None):
        return self.database().list_contacts(company)

    def contacts_for_job(self, target):
        profile = self.profile()
        return self.database().contacts_for_job(
            target, school=(profile.get("education") or {}).get("school"),
            aliases=load_company_aliases(self.home / "company_aliases.yaml"),
        )

    def import_linkedin_connections(self, path):
        rows, skipped = read_linkedin_connections(path)
        return self.database().import_linkedin_connections(
            rows, skipped=skipped, aliases=load_company_aliases(self.home / "company_aliases.yaml"),
            recent=bool(missing_preferences(self.profile())),
        )

    def _weekly_invite_cap(self):
        preferences = self.profile().get("preferences") or {}
        return preferences.get("weekly_invite_cap", DEFAULT_WEEKLY_INVITE_CAP)

    def log_outreach(self, contact_id, kind, *, confirmed=False, at=None, text=None):
        cap = self._weekly_invite_cap() if kind in {"invite", "invite_note"} else DEFAULT_WEEKLY_INVITE_CAP
        return self.database().log_outreach(contact_id, kind, confirmed=confirmed, at=at, text=text, invite_cap=cap)

    def outreach_due(self, at=None):
        return self.database().outreach_schedule(at, invite_cap=self._weekly_invite_cap())

    def outreach_report(self):
        return self.database().outreach_report()

    def fill_form(self, job_id, *, url=None, profile_dir=None, dry_run=False, _headless=False, _observe=None):
        # Resolve the selected job before starting the browser worker.
        self.get_job(job_id, details=False)
        from jobhunt.form_fill import fill_form

        return fill_form(self, job_id, url=url, profile_dir=profile_dir, dry_run=dry_run,
                         headless=_headless, observe=_observe)

    def check_destination(self, job_id, url):
        return verify_destination(self.get_job(job_id, details=False), url)

    def plan_answers(self, fields, job_id=None):
        employer = self.get_job(job_id, details=False)["company"] if job_id is not None else None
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
        from jobhunt.browser_setup import INSTALL_FIX, check_browser_setup, chromium_installed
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
                "fix": "Ask jobhunt to import your resume from a PDF, DOCX or TXT file, "
                       "then review the preview before saving.",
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
        report["browser_setup"] = check_browser_setup()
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
