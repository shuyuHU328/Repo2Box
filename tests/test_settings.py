"""End-to-end checks for operator settings, without a live agent or sandbox."""

import tomllib
from importlib.resources import files

import pytest

from repo2box import Engine, cli
from repo2box.settings import ConfigError, load_runtime, user_dir


@pytest.fixture
def runtime_file():
    user_dir().mkdir(parents=True)
    return user_dir() / "runtime.toml"


def test_builtin_runtime_ignores_working_directory(tmp_path, monkeypatch):
    repo = tmp_path / "project"
    (repo / "config").mkdir(parents=True)
    for root in (repo, repo / "config"):
        (root / "runtime.toml").write_text('[opencode]\nimage="untrusted:image"')
    monkeypatch.chdir(repo)
    engine = Engine()
    assert engine.timeout == 600 and engine.max_repairs == 3
    assert engine.agent.image == "ghcr.io/anomalyco/opencode:2.6.5"
    assert "ubuntu:24.04" in engine.exploration_images
    assert not user_dir().exists()


def test_local_opensandbox_matches_client_defaults():
    path = files("repo2box").joinpath("config", "opensandbox.toml")
    config = tomllib.loads(path.read_text(encoding="utf-8"))
    server, docker = config["server"], config["docker"]
    assert server["host"] == docker["host_ip"] == docker["publish_host"] == "127.0.0.1"
    assert server["port"] == 27861
    assert "api_key" not in server
    assert config["runtime"]["type"] == "docker"
    assert docker["network_mode"] == "bridge"
    runtime = Engine().runtime
    assert runtime._domain == f"{server['host']}:{server['port']}"
    assert runtime._protocol == "http"


def test_partial_settings_and_precedence(runtime_file, monkeypatch, tmp_path):
    runtime_file.write_text(
        '[engine]\ntimeout_seconds=50\nmax_repairs=1\n[opencode]\nimage="model:dev"\n'
        '[exploration]\nimages=["image:1", "image:1"]\n'
    )
    first = Engine()
    assert (first.timeout, first.max_repairs) == (50, 1)
    assert first.agent.image == "model:dev"
    assert first.exploration_images == ["image:1"]
    scoped = tmp_path / "project-settings.toml"
    scoped.write_text('[engine]\ntimeout_seconds=30\n[opensandbox]\nprotocol="https"')
    monkeypatch.setenv("REPO2BOX_RUNTIME_CONFIG", str(scoped))
    second = Engine()
    assert (second.timeout, second.max_repairs) == (30, 1)
    assert second.agent.image == "model:dev"
    assert second.runtime._protocol == "https"
    monkeypatch.setenv("REPO2BOX_TIMEOUT_SECONDS", "15.5")
    monkeypatch.setenv("REPO2BOX_MAX_REPAIRS", "0")
    monkeypatch.setenv("REPO2BOX_OPENCODE_IMAGE", "model:pinned")
    monkeypatch.setenv("REPO2BOX_EXPLORATION_IMAGES", "")
    third = Engine()
    assert (third.timeout, third.max_repairs) == (15.5, 0)
    assert third.agent.image == "model:pinned"
    assert third.exploration_images == []
    assert Engine(timeout=7).timeout == 7
    assert first.timeout == 50  # No changes to an already configured engine.


@pytest.mark.parametrize(
    "data",
    [
        "[engine]\ntimeout_seconds = inf",
        "[engine]\ntimeout_seconds = 0",
        "[engine]\nmax_repairs = -1",
        "[engine]\nmax_repairs = true",
        '[opencode]\nimage = "--bad"',
        '[opensandbox]\nprotocol = "tcp"',
        '[opensandbox]\ndomain = "https://sandbox.example"',
        '[exploration]\nimages = ["missingtag"]',
        '[exploration]\nimages = "image:1"',
        '[opencode]\napi_key = "dummy-private-value"',
        "[engnie]\nmax_repairs = 1",
    ],
)
def test_invalid_runtime_fails_before_opening_a_sandbox(runtime_file, data):
    runtime_file.write_text(data)
    with pytest.raises(ConfigError, match="runtime.toml") as exc:
        Engine()
    assert "dummy-private-value" not in str(exc.value)


def test_explicit_config_is_required_and_does_not_block_help(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("REPO2BOX_RUNTIME_CONFIG", str(tmp_path / "missing.toml"))
    with pytest.raises(SystemExit) as error:
        cli.main(["build", ".", "--no-agent"])
    assert error.value.code == 2
    assert "missing.toml" in capsys.readouterr().err
    with pytest.raises(SystemExit) as help_exit:
        cli.main(["build", "--help"])
    assert help_exit.value.code == 0


def test_bad_number_in_environment(monkeypatch):
    monkeypatch.setenv("REPO2BOX_MAX_REPAIRS", "1.2")
    with pytest.raises(ConfigError, match="REPO2BOX_MAX_REPAIRS"):
        load_runtime()


def test_timeout_argument_overrides_unusable_environment_setting(monkeypatch):
    monkeypatch.setenv("REPO2BOX_TIMEOUT_SECONDS", "invalid")
    with pytest.raises(ConfigError, match="REPO2BOX_TIMEOUT_SECONDS"):
        Engine()
    assert Engine(timeout=2.5).timeout == 2.5
