"""Benchmark discovery with synthetic responses or, on request, public ATS boards."""

import argparse
from collections import Counter
from functools import partial
import json
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import perf_counter, sleep
from unittest.mock import patch

import httpx

from jobhunt.service import JobHunt
from jobhunt.sources import load_boards, refresh_boards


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


def benchmark():
    counts = Counter(board["ats"] for board in load_boards())
    workday_slice = math.ceil(counts["workday"] / 4)
    attempted = counts.total() - counts["workday"] + workday_slice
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
    assert result["workday_rotation_slice_size"] == workday_slice
    assert len(result["jobs"]) == attempted
    assert result["boards"]["filtered"] == attempted
    assert not result["issues"]
    assert requests["workday_get"] == 0
    assert requests["workday_post"] == workday_slice * 2
    print(f"{attempted:,} boards, {len(result['jobs']):,} matches, "
          f"{requests.total():,} mocked requests in {elapsed:.2f} s (25 ms per request)")


def live_benchmark():
    with TemporaryDirectory(prefix="jobhunt-bench-") as directory:
        app = JobHunt(Path(directory))
        app.init()
        started = perf_counter()
        result = app.find_jobs("intern")
        elapsed = perf_counter() - started

    counts = result["per_ats"]
    attempted = sum(sum(outcomes.values()) for outcomes in counts.values())
    failures = sum(outcomes["failed"] for outcomes in counts.values())
    failure_pct = 100 * failures / attempted if attempted else 0
    print(f"{attempted:,} live boards searched for 'intern' in {elapsed:.2f} s")
    print(f"Workday rotation slice: {result['workday_rotation_slice_size']:,} boards")
    for ats, outcomes in sorted(counts.items()):
        print(f"{ats}: {outcomes['ok']:,} ok, {outcomes['partial']:,} partial, {outcomes['failed']:,} failed")
    print(f"Board failures: {failures:,}/{attempted:,} ({failure_pct:.2f}%)")

    rate_issues = Counter(
        issue["status"] for issue in result["issues"]
        if {"HTTP 429", "HTTP 503"}.intersection((issue["reason"] or "").split("; "))
    )
    rate_failures = rate_issues["failed"]
    rate_pct = 100 * rate_failures / attempted if attempted else 0
    print(f"Rate-limit failures (HTTP 429/503): {rate_failures:,}/{attempted:,} ({rate_pct:.2f}%), "
          f"plus {rate_issues['partial']:,} partial boards")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true",
                        help="Benchmark one default find run when other scanners are idle")
    args = parser.parse_args(argv)
    if args.live:
        if os.environ.get("CI"):
            parser.error("--live must run outside CI")
        live_benchmark()
    else:
        benchmark()


if __name__ == "__main__":
    main()
