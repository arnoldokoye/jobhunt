"""Benchmark discovery with synthetic responses or, on request, public ATS boards."""

from time import monotonic, sleep

# Start the clock before importing the discovery stack.
_PROCESS_STARTED = monotonic()

import argparse
from collections import Counter
from functools import partial
import json
import math
import os
from pathlib import Path
from queue import Empty, Queue
from tempfile import TemporaryDirectory
from threading import Lock, Thread
from unittest.mock import patch

import httpx

from jobhunt.service import JobHunt
from jobhunt.sources import DEFAULT_TIME_BUDGET, load_boards, refresh_boards

_STARTUP_TIMEOUT = "The benchmark time budget expired before discovery began."


def workday_response(request):
    assert request.method == "POST", "Workday discovery must only read listings"
    body = json.loads(request.content)
    assert body["searchText"] == "robotics"
    offset = body["offset"]
    if offset not in (0, 20):
        raise AssertionError(f"Fetched an older Workday page at offset {offset}")
    return {
        "total": 100,
        "jobPostings": [
            {
                "title": "Robotics Intern",
                "externalPath": f"/job/posting-{i}",
                "postedOn": "Posted Today" if i == 0 else "Posted 10 Days Ago",
            }
            for i in range(offset, offset + 20)
        ],
    }


def _run_find(search, time_budget, started_at, **kwargs):
    deadline = started_at + time_budget
    if monotonic() < deadline:
        with TemporaryDirectory(prefix="jobhunt-bench-") as directory:
            app = JobHunt(Path(directory))
            app.init()
            if monotonic() < deadline:
                return app.find_jobs(search, time_budget=time_budget, started_at=started_at, **kwargs)
    return None


def benchmark(time_budget, started_at):
    counts = Counter(board["ats"] for board in load_boards())
    workday_slice = math.ceil(counts["workday"] / 4)
    expected = counts.total() - counts["workday"] + workday_slice
    boards = [
        {
            "ats": ats, "company": "Acme Robotics",
            "slug": f"synthetic-{i}/wd1/Careers" if ats == "workday" else f"synthetic-{i}",
        }
        for ats, count in counts.items()
        for i in range(count)
    ]
    requests = Counter()
    lock = Lock()

    def respond(request):
        sleep(0.025)
        host = request.url.host
        if host.endswith(".myworkdayjobs.com"):
            payload = workday_response(request)
            route = f"workday_{request.method.lower()}"
        else:
            slug = request.url.path.split("/")[-2 if host == "boards-api.greenhouse.io" else -1]
            url = f"https://example.com/{host}/{slug}/robotics"
            if host == "boards-api.greenhouse.io":
                payload = {"jobs": [{"title": "Robotics Intern", "absolute_url": url}]}
            elif host == "api.lever.co":
                payload = [{"text": "Robotics Intern", "hostedUrl": url}]
            elif host == "api.ashbyhq.com":
                payload = {"jobs": [{"title": "Robotics Intern", "jobUrl": url}]}
            else:
                raise AssertionError(f"Unexpected mock host {host}")
            route = host
        with lock:
            requests[route] += 1
        return httpx.Response(200, json=payload)

    create_client = httpx.Client
    with (
        patch("jobhunt.service.load_boards", return_value=boards),
        patch("jobhunt.service.httpx.Client", side_effect=lambda **kwargs: create_client(
            transport=httpx.MockTransport(respond), **kwargs,
        )) as client,
        patch("jobhunt.service.refresh_boards", new=partial(refresh_boards, workday_requests_per_second=1_000)),
    ):
        result = _run_find("robotics", time_budget, started_at, since_hours=48)
    if result is None:
        return [_STARTUP_TIMEOUT]
    with lock:
        received = requests.copy()
    attempted = sum(sum(outcomes.values()) for outcomes in result["per_ats"].values())
    assert received["workday_get"] == 0
    if not result["time_budget_exhausted"] and not any(result["deferred"].values()):
        assert result["workday_rotation_slice_size"] == workday_slice
        assert client.call_count == 1
        assert len(result["jobs"]) == expected
        assert result["boards"]["filtered"] == expected
        assert not result["issues"]
        assert received["workday_post"] == workday_slice * 2
    return [
        f"{attempted:,} boards, {len(result['jobs']):,} matches, "
        f"{received.total():,} mocked requests (25 ms per request)",
        result["summary"],
    ]


def live_benchmark(time_budget, started_at):
    result = _run_find("intern", time_budget, started_at)
    if result is None:
        return [_STARTUP_TIMEOUT]

    counts = result["per_ats"]
    attempted = sum(sum(outcomes.values()) for outcomes in counts.values())
    failures = sum(outcomes["failed"] for outcomes in counts.values())
    failure_pct = 100 * failures / attempted if attempted else 0
    lines = [
        f"{attempted:,} live boards searched for 'intern'",
        f"Workday rotation slice: {result['workday_rotation_slice_size']:,} boards",
    ]
    for ats, outcomes in sorted(counts.items()):
        lines.append(f"{ats}: {outcomes['ok']:,} ok, {outcomes['partial']:,} partial, {outcomes['failed']:,} failed")
    lines.append(f"Board failures: {failures:,}/{attempted:,} ({failure_pct:.2f}%)")

    rate_issues = Counter(
        issue["status"] for issue in result["issues"]
        if {"HTTP 429", "HTTP 503"}.intersection((issue["reason"] or "").split("; "))
    )
    rate_failures = rate_issues["failed"]
    rate_pct = 100 * rate_failures / attempted if attempted else 0
    lines.append(f"Rate-limit failures (HTTP 429/503): {rate_failures:,}/{attempted:,} ({rate_pct:.2f}%), "
                 f"plus {rate_issues['partial']:,} partial boards")
    return [*lines, result["summary"]]


def main(argv=None, *, started_at=None):
    if started_at is None:
        started_at = monotonic()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true",
                        help="Benchmark one default find run when other scanners are idle")
    parser.add_argument("--time-budget", type=float, default=DEFAULT_TIME_BUDGET, metavar="SECONDS",
                        help=f"Cap benchmark wall time (default {DEFAULT_TIME_BUDGET:g} seconds)")
    args = parser.parse_args(argv)
    if not math.isfinite(args.time_budget) or args.time_budget <= 0:
        parser.error("--time-budget must be a positive number of seconds")
    if args.live and os.environ.get("CI"):
        parser.error("--live must run outside CI")
    deadline = started_at + args.time_budget
    if monotonic() >= deadline:
        lines = [_STARTUP_TIMEOUT]
    else:
        response = Queue(maxsize=1)

        def run():
            try:
                mode = live_benchmark if args.live else benchmark
                response.put(mode(args.time_budget, started_at))
            except BaseException as exc:
                response.put(exc)

        Thread(target=run, daemon=True).start()
        try:
            lines = response.get(timeout=max(0, deadline - monotonic()))
        except Empty:
            lines = ["The benchmark time budget expired before the report was ready."]
        if isinstance(lines, BaseException):
            raise lines
    if lines:
        print("\n".join(lines))
    elapsed = monotonic() - started_at
    print(f"Process wall time was {elapsed:.2f} s (budget {args.time_budget:g} s).")


if __name__ == "__main__":
    main(started_at=_PROCESS_STARTED)
