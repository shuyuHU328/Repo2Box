import runpy
from pathlib import Path

import httpx
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check_opensandbox.py"


def check(monkeypatch, result):
    requests = []

    def handle_request(self, request):
        requests.append(request)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle_request)
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    return exit_info.value.code, requests


def test_only_checks_health_without_credentials(monkeypatch, capsys):
    monkeypatch.setenv("OPEN_SANDBOX_API_KEY", "test-secret")
    code, requests = check(monkeypatch, httpx.Response(200, json={"status": "healthy"}))
    assert code == 0
    (request,) = requests
    assert request.method == "GET"
    assert str(request.url) == "http://127.0.0.1:27861/health"
    assert "test-secret" not in str(request.headers)
    assert "test-secret" not in str(capsys.readouterr())


def test_uses_runtime_settings_and_env_overrides(monkeypatch, tmp_path):
    config = tmp_path / "runtime.toml"
    config.write_text('[opensandbox]\nprotocol = "https"\ndomain = "old.example"\n')
    monkeypatch.setenv("REPO2BOX_RUNTIME_CONFIG", str(config))
    monkeypatch.setenv("OPEN_SANDBOX_DOMAIN", "sandbox.example:8443")
    code, requests = check(monkeypatch, httpx.Response(200, json={"status": "healthy"}))
    assert code == 0
    assert str(requests[0].url) == "https://sandbox.example:8443/health"


@pytest.mark.parametrize(
    "result",
    [
        httpx.ConnectTimeout("timeout"),
        httpx.Response(302, headers={"Location": "https://other.example"}),
        httpx.Response(503, json={"status": "healthy"}),
        httpx.Response(200, json={"status": "unhealthy"}),
        httpx.Response(200, text="<html>other service</html>"),
    ],
)
def test_failed_checks_stop_after_one_request(monkeypatch, capsys, result):
    code, requests = check(monkeypatch, result)
    assert code == 1
    assert len(requests) == 1
    assert "127.0.0.1:27861" in capsys.readouterr().err


def test_invalid_config_makes_no_request(monkeypatch):
    monkeypatch.setenv("OPEN_SANDBOX_DOMAIN", "http://localhost:8080")
    code, requests = check(monkeypatch, None)
    assert code == 1
    assert not requests
