"""Offline model settings checks with an isolated operator home."""

from stat import S_IMODE
from unittest.mock import Mock

import pytest

from repo2box import cli
from repo2box.agent import opencode
from repo2box.agent.model_config import load_model, save_model

URL = "https://gateway.example/service/v1"
MODEL = "vendor/team/coder:latest"
KEY = "dummy-private-key"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("REPO2BOX_MODEL", "REPO2BOX_MODEL_KEY", "REPO2BOX_MODEL_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


def test_original_provider_without_base_url(monkeypatch):
    monkeypatch.setenv("REPO2BOX_MODEL", "openai/example")
    monkeypatch.setenv("REPO2BOX_MODEL_KEY", KEY)
    model, key, url = load_model()
    assert key == KEY and url is None
    config = opencode._config(model, url)
    assert config["model"] == "openai/example"
    assert config["providers"]["openai"]["settings"] == {"apiKey": "{env:REPO2BOX_MODEL_KEY}"}


def test_configure_model_and_map_compatible_provider(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", Mock(side_effect=[URL + "/", MODEL]))
    password = Mock(return_value=KEY)
    monkeypatch.setattr(cli.getpass, "getpass", password)
    assert cli.main(["configure-model"]) == 0
    password.assert_called_once()
    captured = capsys.readouterr()
    assert KEY not in captured.out + captured.err
    path = tmp_path / ".config/repo2box/model.json"
    assert S_IMODE(path.stat().st_mode) == 0o600
    assert load_model() == (MODEL, KEY, URL)

    config = opencode._config(MODEL, URL)
    assert config["model"] == "repo2box/agent"
    provider = config["providers"]["repo2box"]
    assert provider["package"] == "@opencode/ai/providers/openai-compatible"
    assert provider["models"]["agent"]["modelID"] == MODEL
    assert provider["settings"]["baseURL"] == URL
    assert provider["env"] == ["REPO2BOX_MODEL_KEY"]
    assert KEY not in str(config)
    assert {"action": "provider.use", "resource": "repo2box", "effect": "allow"} in config[
        "policies"
    ]


def test_configure_model_refuses_pipe(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    with pytest.raises(SystemExit) as exc:
        cli.main(["configure-model"])
    assert exc.value.code == 2
    assert not (tmp_path / ".config/repo2box/model.json").exists()


@pytest.mark.parametrize(
    "invalid",
    [
        "file:///tmp/v1",
        "https://user:secret@gateway.example/v1",
        "https://gateway.example:90000/v1",
        URL + "?key=secret",
        URL + "/chat/completions/",
        URL + "/responses",
        URL + "/{env:REPO2BOX_MODEL_KEY}",
    ],
)
def test_invalid_base_url_preserves_existing_config(invalid):
    save_model(MODEL, KEY, URL)
    with pytest.raises(ValueError) as exc:
        save_model("other", "replacement-key", invalid)
    assert invalid not in str(exc.value)
    assert load_model() == (MODEL, KEY, URL)


def test_environment_never_borrows_file_credentials(monkeypatch):
    save_model(MODEL, KEY, URL)
    override = "https://other.example/v1"
    monkeypatch.setenv("REPO2BOX_MODEL_BASE_URL", override)
    monkeypatch.setenv("REPO2BOX_MODEL", "other")
    with pytest.raises(ValueError):
        load_model()
    monkeypatch.setenv("REPO2BOX_MODEL_KEY", "other-key")
    assert load_model() == ("other", "other-key", override)


def test_reject_shared_and_symlinked_config():
    path = save_model(MODEL, KEY, URL)
    path.chmod(0o644)
    with pytest.raises(ValueError):
        load_model()
    path.chmod(0o600)
    target = path.rename(path.with_name("other.json"))
    path.symlink_to(target)
    with pytest.raises(ValueError):
        load_model()


def test_sdk_model_overrides_are_atomic_and_never_persisted(tmp_path, monkeypatch):
    from repo2box import Engine, ModelConfig

    monkeypatch.setenv("REPO2BOX_MODEL", "global/default")
    monkeypatch.setenv("REPO2BOX_MODEL_KEY", "operator-key")
    one = ModelConfig(model=MODEL, api_key=KEY, base_url=URL + "/")
    two = ModelConfig(model="team/alternate", api_key="other-model-key")
    first = Engine(model=one, timeout=12)
    second = Engine(model=two, timeout=24)
    assert load_model(first.agent.model) == (MODEL, KEY, URL)
    assert load_model(second.agent.model) == ("team/alternate", "other-model-key", None)
    assert (first.timeout, second.timeout) == (12, 24)
    assert KEY not in repr(one)
    assert load_model() == ("global/default", "operator-key", None)
    assert not (tmp_path / ".config").exists()
    with pytest.raises(ValueError):
        ModelConfig(model=MODEL, api_key="", base_url=URL)
