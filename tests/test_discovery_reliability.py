from collections import Counter
from datetime import datetime
from threading import Barrier, Lock
from time import sleep

import httpx
import pytest

from jobhunt import sources
from test_sources import board, fixture


@pytest.fixture
def clock(monkeypatch):
    now = [0.0]

    def advance(delay):
        now[0] += delay

    monkeypatch.setattr(sources, "monotonic", lambda: now[0])
    monkeypatch.setattr(sources, "sleep", advance)
    monkeypatch.setattr(sources, "uniform", lambda low, high: 0.125)
    return lambda: now[0]


def replay(responses, payload):
    responses = iter(responses)

    def respond(request):
        spec = next(responses)
        if spec.get("timeout"):
            raise httpx.ReadTimeout("fixture timeout", request=request)
        return httpx.Response(spec["status"], headers=spec.get("headers"), json=payload)

    return respond


def test_rate_retries_honor_server_delay_and_exponential_jitter(clock):
    respond = replay(fixture("retry_responses")["rate_then_success"], fixture("greenhouse"))
    started = []

    def handler(request):
        started.append(clock())
        return respond(request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        [result] = sources.refresh_boards(client, [board("greenhouse")])
    assert started == [0, 2, 3.125, 5.25]
    assert result.status == "complete"
    assert len(result.jobs) == 1


def test_retry_after_http_date_and_invalid_header(monkeypatch):
    class FixedDate(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 11, 18, 12, tzinfo=tz)

    monkeypatch.setattr(sources, "datetime", FixedDate)
    assert sources._retry_after("Wed, 18 Nov 2026 12:00:04 GMT") == 4
    assert sources._retry_after("Wed, 18 Nov 2026 11:59:59 GMT") == 0
    assert sources._retry_after("not a valid delay") == 0


def test_rate_failed_boards_replay_after_first_pass_and_report_final_status(clock):
    respond = replay(fixture("retry_responses")["rate_through_first_pass"], fixture("greenhouse"))
    order = []
    progress = []

    def handler(request):
        slug = request.url.path.split("/")[-2]
        order.append(slug)
        return respond(request) if slug == "rate-limited" else httpx.Response(200, json=fixture("greenhouse"))

    targets = [board("greenhouse", "rate-limited"), board("greenhouse", "healthy")]
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        results = sources.refresh_boards(
            client, targets, workers=1,
            progress=lambda done, total, result: progress.append((done, total, result.slug)),
        )
    assert order == ["rate-limited"] * 4 + ["healthy", "rate-limited"]
    assert [(result.slug, result.status) for result in results] == [
        ("rate-limited", "complete"), ("healthy", "complete"),
    ]
    assert progress == [(1, 2, "healthy"), (2, 2, "rate-limited")]


def test_rate_failure_cooldown_outside_deadline_is_preserved_in_recovery(clock):
    attempts = []

    def handler(request):
        attempts.append(clock())
        return httpx.Response(429, headers={"Retry-After": "60"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        [result] = sources.refresh_boards(client, [board("greenhouse")])
    assert attempts == [0]
    assert (result.status, result.reason) == ("failed", "HTTP 429")


@pytest.mark.parametrize("name", ["lever_timeout_then_success", "lever_502_then_success"])
def test_lever_uses_20_second_read_timeout_and_retries_once(clock, name):
    respond = replay(fixture("retry_responses")[name], fixture("lever"))
    timeouts = []

    def handler(request):
        timeouts.append(request.extensions["timeout"]["read"])
        return respond(request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        [result] = sources.refresh_boards(client, [board("lever")])
    assert timeouts == [20, 20]
    assert result.status == "complete"
    assert len(result.jobs) == 1


def test_lever_persistent_timeout_stops_after_two_attempts(clock):
    attempts = []

    def handler(request):
        attempts.append(request)
        raise httpx.ReadTimeout("fixture timeout", request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        [result] = sources.refresh_boards(client, [board("lever")])
    assert len(attempts) == 2
    assert (result.status, result.reason) == ("failed", "board timeout")


def test_workday_budget_paces_listing_and_details_across_tenants(clock):
    started = []

    def handler(request):
        started.append((clock(), request.method, request.url.host))
        name = "workday" if request.method == "POST" else "workday_detail"
        return httpx.Response(200, json=fixture(name))

    targets = [board("workday", f"{tenant}/wd1/Careers") for tenant in ("first", "second")]
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        results = sources.refresh_boards(client, targets, workers=1, workday_requests_per_second=4)
    assert started == [
        (0.0, "POST", "first.wd1.myworkdayjobs.com"),
        (0.25, "GET", "first.wd1.myworkdayjobs.com"),
        (0.5, "POST", "second.wd1.myworkdayjobs.com"),
        (0.75, "GET", "second.wd1.myworkdayjobs.com"),
    ]
    assert [result.status for result in results] == ["complete", "complete"]


@pytest.mark.parametrize(("provider", "limit"), [("greenhouse", 8), ("workday", 3)])
def test_per_host_request_cap(provider, limit):
    active = Counter()
    peak = Counter()
    lock = Lock()
    cohort = Barrier(limit)
    started = 0

    def handler(request):
        nonlocal started
        host = request.url.host
        with lock:
            started += 1
            first_cohort = started <= limit
            active[host] += 1
            peak[host] = max(peak[host], active[host])
        if first_cohort:
            cohort.wait(timeout=2)
        sleep(0.02)
        with lock:
            active[host] -= 1
        payload = {"total": 0, "jobPostings": []} if provider == "workday" else {"jobs": []}
        return httpx.Response(200, json=payload)

    targets = [
        board(provider, f"shared/wd1/Site{i}" if provider == "workday" else f"site{i}")
        for i in range(limit + 4)
    ]
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        results = sources.refresh_boards(client, targets)
    assert list(peak.values()) == [limit]
    assert all(result.status == "complete" for result in results)
