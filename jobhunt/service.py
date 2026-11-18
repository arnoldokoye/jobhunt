"""Operations shared by the command line and the local MCP server."""

import os
from dataclasses import asdict
from pathlib import Path

import httpx

from jobhunt.answers import plan_answers
from jobhunt.profile import EXAMPLE_PROFILE, load_profile
from jobhunt.rank import rank_job
from jobhunt.sources import Job, discover, load_boards
from jobhunt.store import Store


class JobHunt:
    def __init__(self, home: Path):
        self.home = home.expanduser().resolve()
        self.profile_path = self.home / "profile.yaml"
        self.store = Store(self.home / "jobs.db")

    def init(self):
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            with open(self.profile_path, "x", encoding="utf-8", opener=_private_file) as profile:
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
        return self.store

    def profile(self):
        if not self.profile_path.is_file():
            raise ValueError("Run jobhunt init first")
        return load_profile(self.profile_path)

    def find_jobs(self, search="", boards_path=None):
        store = self.database()
        boards = load_boards(boards_path)
        with httpx.Client(timeout=12.0, trust_env=False) as client:
            jobs = discover(client, boards, search=search)
        store.save_jobs(jobs)
        return [
            {key: value for key, value in asdict(job).items() if key != "description"}
            for job in jobs
        ]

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

    def get_queue(self, limit=20):
        return self.database().queue(limit)

    def get_job(self, job_id):
        return self.database().get_job(job_id)

    def plan_answers(self, fields):
        return plan_answers(fields, self.profile())

    def log_applied(self, job_id, confirmed, at=None):
        return self.database().log_applied(job_id, confirmed, at)

    def log_outcome(self, job_id, status, at=None):
        return self.database().log_outcome(job_id, status, at)

    def get_stats(self):
        return self.database().stats()

    def get_profile_facts(self):
        profile = self.profile()
        facts = {
            key: profile[key]
            for key in ("identity", "links", "education", "work_authorization", "resume")
            if key in profile
        }
        if facts.get("resume", {}).get("pdf"):
            path = Path(facts["resume"]["pdf"]).expanduser()
            facts["resume"] = {**facts["resume"], "pdf": str((self.home / path).resolve())}
        return facts


def _private_file(path, flags):
    return os.open(path, flags, 0o600)
