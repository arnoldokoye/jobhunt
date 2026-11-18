import importlib.util
import json
from pathlib import Path

import httpx
import pytest

_FIXTURES = Path(__file__).parent / "fixtures" / "ats"
_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "benchmark_discovery.py"


@pytest.fixture
def benchmark_discovery():
    spec = importlib.util.spec_from_file_location("benchmark_discovery", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_live_benchmark_reports_per_ats_outcomes(benchmark_discovery, monkeypatch, capsys):
    boards = [
        {"ats": ats, "slug": "acme-robotics", "company": "Acme Robotics"}
        for ats in ("greenhouse", "lever", "ashby")
    ]
    boards.append({"ats": "workday", "slug": "acme-robotics/wd1/Careers", "company": "Acme Robotics"})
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
        if host == "acme-robotics.wd1.myworkdayjobs.com":
            if request.method == "POST":
                assert json.loads(request.content)["searchText"] == "intern"
                return httpx.Response(200, json=workday)
            return httpx.Response(404)
        pytest.fail(f"Unexpected benchmark request: {request.url}")

    create_client = httpx.Client

    def mock_client(**kwargs):
        return create_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(benchmark_discovery, "load_boards", lambda: boards)
    monkeypatch.setattr(benchmark_discovery.httpx, "Client", mock_client)
    monkeypatch.delenv("CI", raising=False)
    benchmark_discovery.main(["--live"])

    output = capsys.readouterr().out
    assert "4 live boards searched for 'intern' in " in output
    assert "ashby: 0 ok, 0 partial, 1 failed" in output
    assert "greenhouse: 1 ok, 0 partial, 0 failed" in output
    assert "lever: 0 ok, 0 partial, 1 failed" in output
    assert "workday: 0 ok, 1 partial, 0 failed" in output
    assert "Rate-limit failures (HTTP 429/503): 1/4 (25.00%), plus 0 partial boards" in output


def test_benchmark_live_requires_opt_in_and_refuses_ci(benchmark_discovery, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(benchmark_discovery, "benchmark", lambda: calls.append("offline"))
    monkeypatch.setattr(benchmark_discovery, "live_benchmark", lambda: pytest.fail("unexpected live benchmark"))
    monkeypatch.setenv("CI", "true")

    benchmark_discovery.main([])
    assert calls == ["offline"]
    with pytest.raises(SystemExit) as exc:
        benchmark_discovery.main(["--live"])
    assert exc.value.code == 2
    assert "--live must run outside CI" in capsys.readouterr().err
