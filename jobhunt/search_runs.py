"""Launch and inspect discovery processes that live independently of MCP."""

import errno
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock, Thread
from time import monotonic, sleep
from uuid import uuid4

from jobhunt.rank import rank_job
from jobhunt.service import DEFAULT_REFRESH_HOURS
from jobhunt.sources import DEFAULT_WORKERS, DiscoveryBudget, Job


DEFAULT_BACKGROUND_BUDGET = 900.0
DEFAULT_STATUS_LIMIT = 10
_MAX_STATUS_LIMIT = 25


def _read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _write(path, record):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as data:
        staged = Path(data.name)
        try:
            json.dump(record, data, ensure_ascii=False)
            data.close()
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)


@contextmanager
def _lock_guard(home):
    """Serialize launcher and worker handoff without holding the OS lock during discovery."""
    with (home / ".search-lock-guard").open("ab") as file:
        if os.name == "nt":
            import msvcrt

            file.seek(0)

            def acquire():
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            def acquire():
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)

        deadline = monotonic() + 1
        while True:
            try:
                acquire()
                break
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK} or monotonic() >= deadline:
                    raise
                sleep(0.02)
        yield


def _pid_alive(pid):
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED
        try:
            return kernel.WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _run_path(home, run_id):
    if not re.fullmatch(r"[a-f0-9]{32}", run_id):
        raise ValueError("Invalid search run ID")
    return home / "search_runs" / f"{run_id}.json"


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


def _failed(state, message):
    return {**state, "state": "failed", "finished": True, "finished_at": _utc_now(), "last_error": message}


def _save_interrupted(home, lock):
    if run_id := lock.get("run_id"):
        path = _run_path(home, run_id)
        state = _read(path)
        if state and not state["finished"]:
            _write(path, _failed(state, "Discovery worker exited before finishing."))


def start_search(
    app, search="", boards_path=None, *, ats=None, limit_boards=None, workers=DEFAULT_WORKERS,
    board_timeout=None, since_hours=None, refresh_hours=DEFAULT_REFRESH_HOURS, full=False,
    time_budget=DEFAULT_BACKGROUND_BUDGET,
):
    """Start a detached worker or return the run already active in this home."""
    DiscoveryBudget(time_budget)
    if not app.profile_path.is_file() or not app.store.path.is_file():
        raise ValueError("Run profile setup before starting a search")
    lock_path = app.home / "search.lock"
    with _lock_guard(app.home):
        lock = _read(lock_path)
        if _pid_alive(lock.get("pid")):
            run_id = lock.get("run_id")
            return {"run_id": run_id, "finished": False, "state": "running" if run_id else "foreground_running",
                    "already_running": True}
        _save_interrupted(app.home, lock)
        run_id = uuid4().hex
        path = _run_path(app.home, run_id)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        state = {
            "run_id": run_id, "state": "starting", "finished": False, "started_at": _utc_now(),
            "last_error": None, "boards_done": 0, "boards_deferred": 0, "jobs_found": 0, "per_ats": {},
            "options": {
                "search": search, "boards_path": str(Path(boards_path).expanduser().resolve()) if boards_path else None,
                "ats": ats, "limit_boards": limit_boards, "workers": workers, "board_timeout": board_timeout,
                "since_hours": since_hours, "refresh_hours": refresh_hours, "full": full, "time_budget": time_budget,
            },
        }
        _write(path, state)
        # Reserve the run before spawning. A new worker can recover the handoff
        # if the starter is killed between creating the child and recording its PID.
        reservation = {"pid": os.getpid(), "run_id": run_id, "latest_id": run_id}
        _write(lock_path, reservation)
        detach = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {
            "start_new_session": True,
        }
        try:
            worker = subprocess.Popen(
                [sys.executable, "-m", "jobhunt", "--home", str(app.home), "_search_worker", run_id],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **detach,
            )
        except OSError as exc:
            _write(path, _failed(state, f"Could not start discovery worker: {exc}"))
            _write(lock_path, {"pid": None, "run_id": None, "latest_id": run_id})
            raise
        try:
            _write(lock_path, {**reservation, "pid": worker.pid})
        finally:
            Thread(target=worker.wait, daemon=True).start()
    return {"run_id": run_id, "finished": False, "state": "starting", "already_running": False}


def search_status(app, run_id=None, *, limit=DEFAULT_STATUS_LIMIT, offset=0):
    """Read the latest progress and a page of ranked new jobs for a completed run."""
    if type(limit) is not int or not 1 <= limit <= _MAX_STATUS_LIMIT:
        raise ValueError(f"Search status limit must be between 1 and {_MAX_STATUS_LIMIT}")
    if type(offset) is not int or offset < 0:
        raise ValueError("Search status offset must be nonnegative")
    lock = _read(app.home / "search.lock")
    run_id = run_id or lock.get("latest_id")
    page = {"jobs": [], "total": 0, "next": None}
    if run_id is None:
        return {"run_id": None, "state": "not_started", "finished": True, "last_error": None,
                "boards_done": 0, "boards_deferred": 0, "jobs_found": 0, "per_ats": {}, **page}
    path = _run_path(app.home, run_id)
    state = _read(path)
    if not state:
        raise ValueError("Unknown search run ID")
    if not state["finished"] and (lock.get("run_id") != run_id or not _pid_alive(lock.get("pid"))):
        # A finishing worker may have released the lock since the first read.
        state = _read(path)
        if not state["finished"]:
            state = _failed(state, "Discovery worker exited before finishing.")
            state["jobs_found"] = app.store.search_sightings_count(run_id)
    if state["state"] == "completed":
        jobs, total = app.store.search_rankings_page(run_id, limit=limit, offset=offset)
        page = {"jobs": jobs, "total": total, "next": offset + len(jobs) if offset + len(jobs) < total else None}
    return {key: value for key, value in state.items() if key != "options"} | page


def _release(home, *, run_id, pid):
    with _lock_guard(home):
        path = home / "search.lock"
        lock = _read(path)
        if lock.get("run_id") == run_id and lock.get("pid") == pid:
            _write(path, {"pid": None, "run_id": None, "latest_id": lock.get("latest_id")})


@contextmanager
def foreground_search(app):
    """Keep the foreground CLI and detached search from refreshing simultaneously."""
    if not app.home.is_dir():
        raise ValueError("Run jobhunt init first")
    pid = os.getpid()
    with _lock_guard(app.home):
        path = app.home / "search.lock"
        lock = _read(path)
        if _pid_alive(lock.get("pid")):
            active = lock.get("run_id") or "foreground"
            raise ValueError(f"A discovery run is already active for this home ({active})")
        _save_interrupted(app.home, lock)
        _write(path, {"pid": pid, "run_id": None, "latest_id": lock.get("latest_id")})
    try:
        yield
    finally:
        _release(app.home, run_id=None, pid=pid)


def run_worker(app, run_id):
    """Worker entry point. Keep all progress and final results in the local home."""
    path = _run_path(app.home, run_id)
    lock_path = app.home / "search.lock"
    pid = os.getpid()
    with _lock_guard(app.home):
        lock = _read(lock_path)
        state = _read(path)
        if lock.get("run_id") != run_id or state.get("state") != "starting":
            return 1
        _write(lock_path, {**lock, "pid": pid})
        state.update(state="running")
        _write(path, state)

    state_lock = Lock()

    def report(**progress):
        with state_lock:
            if not state["finished"]:
                state.update(progress)
                _write(path, state)

    try:
        results = app.find_jobs(**state["options"], run_id=run_id, report=report)
        report(state="ranking")
        profile = app.profile()
        new_jobs = []
        scores = []
        for posting, is_new in app.store.search_jobs(run_id):
            ranking = rank_job(Job(**posting), profile)
            scores.append((posting, ranking))
            if is_new and not ranking["vetoes"]:
                new_jobs.append({**{key: value for key, value in posting.items() if key != "description"},
                                 "ranking": ranking})
        app.store.save_scores(scores)
        app.store.save_search_rankings(run_id, new_jobs)
        with state_lock:
            state.update(
                state="completed", finished=True, finished_at=_utc_now(),
                jobs_found=app.store.search_sightings_count(run_id),
                summary=results["summary"], time_budget_exhausted=results["time_budget_exhausted"],
            )
            state.pop("options", None)
            _write(path, state)
    except Exception as exc:
        with state_lock:
            state.update(_failed(state, str(exc) or type(exc).__name__))
            state.pop("options", None)
            _write(path, state)
        return 1
    finally:
        _release(app.home, run_id=run_id, pid=pid)
    return 0
