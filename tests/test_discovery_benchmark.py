from contextlib import contextmanager
import importlib.util
import json
from pathlib import Path

import httpx
import pytest

from jobhunt import service

_FIXTURES = Path(__file__).parent / "fixtures" / "ats"
_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "benchmark_discovery.py"


@pytest.fixture
def benchmark_discovery():
    spec = importlib.util.spec_from_file_location("benchmark_discovery", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_live_benchmark_reports_default_rotation_and_per_ats_outcomes(benchmark_discovery, monkeypatch, capsys):
    boards = [
        {"ats": ats, "slug": "acme-robotics", "company": "Acme Robotics"}
        for ats in ("greenhouse", "lever", "ashby")
    ]
    boards.extend(
        {"ats": "workday", "slug": f"acme-robotics-{i}/wd1/Careers", "company": "Acme Robotics"}
        for i in range(5)
    )
    greenhouse = json.loads((_FIXTURES / "greenhouse.json").read_text())
    workday = json.loads((_FIXTURES / "workday.json").read_text())
    for posting in workday["jobPostings"]:
        posting["title"] = "Robotics Intern"

    def respond(request):
        host = request.url.host
        if host == "boards-api.greenhouse.io":
            return httpx.Response(200, json=greenhouse)
        if host == "api.ashbyhq.com":
            return httpx.Response(404)
        if host == "api.lever.co":
            return httpx.Response(429, headers={"Retry-After": "120"})
        if host.endswith(".myworkdayjobs.com"):
            assert request.method == "POST"
            assert json.loads(request.content)["searchText"] == "intern"
            return httpx.Response(200, json=workday)
        pytest.fail(f"Unexpected benchmark request: {request.url}")

    create_client = httpx.Client

    def mock_client(**kwargs):
        return create_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(service, "load_boards", lambda path=None: boards)
    monkeypatch.setattr(benchmark_discovery.httpx, "Client", mock_client)
    monkeypatch.delenv("CI", raising=False)
    benchmark_discovery.main(["--live"])

    output = capsys.readouterr().out
    assert "5 live boards searched for 'intern'" in output
    assert "Workday rotation slice: 2 boards" in output
    assert "ashby: 0 ok, 0 partial, 1 failed" in output
    assert "greenhouse: 1 ok, 0 partial, 0 failed" in output
    assert "lever: 0 ok, 0 partial, 1 failed" in output
    assert "workday: 2 ok, 0 partial, 0 failed" in output
    assert "Board failures: 2/5 (40.00%)" in output
    assert "Rate-limit failures (HTTP 429/503): 1/5 (20.00%), plus 0 partial boards" in output
    assert "Process wall time was " in output
    assert "(budget 300 s)." in output


def test_benchmark_live_requires_opt_in_and_refuses_ci(benchmark_discovery, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(benchmark_discovery, "benchmark", lambda budget, start: calls.append(budget))
    monkeypatch.setattr(benchmark_discovery, "live_benchmark", lambda *_: pytest.fail("unexpected live benchmark"))
    monkeypatch.setenv("CI", "true")

    benchmark_discovery.main([])
    assert calls == [300]
    with pytest.raises(SystemExit) as exc:
        benchmark_discovery.main(["--live"])
    assert exc.value.code == 2
    assert "--live must run outside CI" in capsys.readouterr().err


@pytest.mark.parametrize(("flags", "query"), [([], "robotics"), (["--live"], "intern")])
def test_benchmark_budget_and_wall_time_include_startup_and_cleanup(
    benchmark_discovery, monkeypatch, capsys, flags, query,
):
    now = 102.0

    @contextmanager
    def directory(**_):
        nonlocal now
        yield "synthetic"
        now += 1

    class App:
        def __init__(self, home):
            assert home == Path("synthetic")

        def init(self):
            nonlocal now
            now += 1

        def find_jobs(self, search, *, time_budget, started_at, **_):
            nonlocal now
            assert search == query
            assert (time_budget, started_at, now) == (8, 100, 103)
            now += 4
            return {
                "jobs": [], "per_ats": {}, "issues": [],
                "workday_rotation_slice_size": 1, "deferred": {"workday": 1},
                "time_budget_exhausted": True,
                "summary": "Deferred one Workday board.",
            }

    monkeypatch.setattr(benchmark_discovery, "monotonic", lambda: now)
    monkeypatch.setattr(benchmark_discovery, "TemporaryDirectory", directory)
    monkeypatch.setattr(benchmark_discovery, "JobHunt", App)
    monkeypatch.setattr(benchmark_discovery, "load_boards", lambda: [{"ats": "workday"}])
    monkeypatch.delenv("CI", raising=False)

    benchmark_discovery.main([*flags, "--time-budget", "8"], started_at=100)

    output = capsys.readouterr().out
    assert "Process wall time was 8.00 s (budget 8 s)." in output
    assert "Deferred one Workday board." in output


def test_benchmark_skips_discovery_if_setup_uses_budget(benchmark_discovery, monkeypatch, capsys):
    now = 0

    class App:
        def __init__(self, home):
            pass

        def init(self):
            nonlocal now
            now = 2

        def find_jobs(self, *args, **kwargs):
            pytest.fail("discovery started after the process deadline")

    monkeypatch.setattr(benchmark_discovery, "monotonic", lambda: now)
    monkeypatch.setattr(benchmark_discovery, "JobHunt", App)
    monkeypatch.setattr(benchmark_discovery, "load_boards", lambda: [{"ats": "workday"}])

    benchmark_discovery.main(["--time-budget", "2"])

    output = capsys.readouterr().out
    assert "time budget expired before discovery began" in output
    assert "Process wall time was 2.00 s" in output
