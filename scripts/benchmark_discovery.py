"""Benchmark discovery with synthetic responses or, on request, public ATS boards."""

import argparse
from collections import Counter
from functools import partial
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import perf_counter, sleep
from unittest.mock import patch

import httpx

from jobhunt.service import JobHunt
from jobhunt.sources import DEFAULT_WORKERS, load_boards, refresh_boards


def workday_response(request):
    if request.method == "GET":
        return {"jobPostingInfo": {"jobDescription": "Python experience."}}
    offset = json.loads(request.content)["offset"]
    if offset not in (0, 20):
        raise AssertionError(f"Fetched an older Workday page at offset {offset}")
    return {
        "total": 100,
        "jobPostings": [
            {
                "title": "Robotics Intern" if i in (0, 20) else "Design Intern",
                "externalPath": f"/job/posting-{i}",
                "postedOn": "Posted Today" if offset == 0 else "Posted 10 Days Ago",
            }
            for i in range(offset, offset + 20)
        ],
    }


def benchmark():
    counts = Counter(board["ats"] for board in load_boards())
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
    with TemporaryDirectory(prefix="jobhunt-bench-") as directory:
        app = JobHunt(Path(directory))
        app.init()
        with (
            patch("jobhunt.service.load_boards", return_value=boards),
            patch("jobhunt.service.httpx.Client", side_effect=lambda **kwargs: create_client(
                transport=httpx.MockTransport(respond), **kwargs,
            )) as client,
            patch("jobhunt.service.refresh_boards", new=partial(refresh_boards, workday_requests_per_second=1_000)),
        ):
            started = perf_counter()
            result = app.find_jobs("robotics", since_hours=48)
            elapsed = perf_counter() - started
            assert client.call_count == 1
    assert len(result["jobs"]) == len(boards)
    assert result["boards"]["filtered"] == len(boards)
    assert not result["issues"]
    assert requests["workday_get"] == counts["workday"]
    assert requests["workday_post"] == counts["workday"] * 2
    print(f"{len(boards):,} boards, {len(result['jobs']):,} matches, "
          f"{requests.total():,} mocked requests in {elapsed:.2f} s (25 ms per request)")


def live_benchmark():
    boards = load_boards()
    limits = httpx.Limits(max_connections=DEFAULT_WORKERS, max_keepalive_connections=DEFAULT_WORKERS)
    started = perf_counter()
    with httpx.Client(timeout=12.0, limits=limits, trust_env=False) as client:
        refreshes = refresh_boards(client, boards, search="intern")
    elapsed = perf_counter() - started

    counts = Counter((refresh.ats, refresh.status) for refresh in refreshes)
    print(f"{len(refreshes):,} live boards searched for 'intern' in {elapsed:.2f} s")
    for ats in sorted({board["ats"] for board in boards}):
        ok = counts[ats, "complete"] + counts[ats, "filtered"]
        failed = counts[ats, "failed"] + counts[ats, "gone"]
        print(f"{ats}: {ok:,} ok, {counts[ats, 'partial']:,} partial, {failed:,} failed")

    rate_issues = Counter(
        refresh.status for refresh in refreshes
        if {"HTTP 429", "HTTP 503"}.intersection((refresh.reason or "").split("; "))
    )
    rate_failures = rate_issues["failed"]
    rate_pct = 100 * rate_failures / len(refreshes) if refreshes else 0
    print(f"Rate-limit failures (HTTP 429/503): {rate_failures:,}/{len(refreshes):,} ({rate_pct:.2f}%), "
          f"plus {rate_issues['partial']:,} partial boards")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Read the full packaged public catalog")
    args = parser.parse_args(argv)
    if args.live:
        if os.environ.get("CI"):
            parser.error("--live must run outside CI")
        live_benchmark()
    else:
        benchmark()


if __name__ == "__main__":
    main()
