import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from repo2box.agent.api import AgentTurn
from repo2box.agent.prompts import prompt
from repo2box.discovery import analysis_copy, discover


@pytest.fixture(autouse=True)
def use_bundled_rules(monkeypatch):
    monkeypatch.delenv("REPO2BOX_DISCOVERY_CONFIG", raising=False)


def _write(root: Path, name: str, content: str):
    path = root / name
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(content)


def test_mixed_sources_without_docs_or_ci(tmp_path: Path):
    _write(tmp_path, "frontend/package.json", "line\n" * 80)
    _write(tmp_path, "backend/go.mod", "module example")
    _write(tmp_path, "backend/Makefile", "build:\n\techo ok")
    _write(tmp_path, "backend/main.go", "package main")
    inventory = discover(tmp_path)
    assert inventory == discover(tmp_path)
    assert inventory == {
        "index": ["backend/Makefile", "backend/go.mod", "frontend/package.json"],
        "truncated": False,
        "tree": {
            "entries": [
                "backend/",
                "frontend/",
                "backend/Makefile",
                "backend/go.mod",
                "backend/main.go",
                "frontend/package.json",
            ],
            "max_depth": 2,
            "truncated": False,
            "omitted_in": [],
        },
    }


def test_limits_and_priority(tmp_path: Path):
    for i in range(300):
        _write(tmp_path, f"component{i}/Makefile", "x" * 10000)
    _write(tmp_path, ".github/workflows/ci.yml", "name: check")
    _write(tmp_path, ".devcontainer/devcontainer.json", "{}")
    inventory = discover(tmp_path)
    assert inventory["truncated"]
    assert len(inventory["index"]) == 256
    assert len(inventory["tree"]["entries"]) == 150
    assert all(name.endswith("/") for name in inventory["tree"]["entries"])
    assert "." in inventory["tree"]["omitted_in"]
    assert "files" not in inventory
    assert inventory["index"][:2] == [".devcontainer/devcontainer.json", ".github/workflows/ci.yml"]


def test_rules_reload_and_match_basename_or_path(tmp_path: Path, monkeypatch):
    root = tmp_path / "repo"
    rules = tmp_path / "rules.toml"
    _write(root, "README.md", "hello")
    _write(root, "nested/PROJECT.zig", "contents")
    _write(root, "project.zig", "contents")
    _write(root, "ops/deploy.yml", "contents")
    _write(root, "other/deploy.yml", "contents")
    _write(root, "discovery.toml", "patterns = ['.*']")
    assert discover(root)["index"] == ["README.md"]
    monkeypatch.setenv("REPO2BOX_DISCOVERY_CONFIG", str(rules))
    rules.write_text(r"patterns = ['ops/deploy\.yml', 'project\.zig', '.*\.zig']")
    assert discover(root)["index"] == ["ops/deploy.yml", "project.zig", "nested/PROJECT.zig"]
    rules.write_text(r"patterns = ['other/.*']")
    assert discover(root)["index"] == ["other/deploy.yml"]
    rules.write_text(r"patterns = ['no-such-file']")
    data = discover(root)
    assert not data["index"] and not data["truncated"]
    assert "nested/PROJECT.zig" in data["tree"]["entries"]
    target = tmp_path / "analysis"
    analysis_copy(root, target)
    assert (target / "nested/PROJECT.zig").read_text() == "contents"


def test_discovery_combines_home_and_explicit_rules(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    monkeypatch.setenv("HOME", str(tmp_path))
    _write(root, "nested/build.zig", "contents")
    _write(root, "README.md", "contents")
    _write(root, ".config/repo2box/discovery.toml", "patterns = ['.*']")
    _write(tmp_path, ".config/repo2box/discovery.toml", "[tree]\nmax_depth = 1\nmax_entries = 1")
    data = discover(root)
    assert data["tree"]["max_depth"] == 1
    assert data["index"] == ["README.md"]

    rules = tmp_path / "custom.toml"
    rules.write_text("patterns = ['build[.]zig']\n[tree]\nmax_depth = 3")
    monkeypatch.setenv("REPO2BOX_DISCOVERY_CONFIG", str(rules))
    data = discover(root)
    assert data["tree"]["max_depth"] == 3
    assert len(data["tree"]["entries"]) == 1
    assert data["index"] == ["nested/build.zig"]


def test_legacy_home_patterns_merge_with_explicit_limits(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    monkeypatch.setenv("HOME", str(tmp_path))
    _write(root, "README.md", "contents")
    _write(root, "build.zig", "contents")
    _write(root, "nested/build.zig", "contents")
    _write(tmp_path, ".config/repo2box/discovery.toml", "patterns = ['build[.]zig']")
    rules = tmp_path / "custom.toml"
    rules.write_text("[key_files]\nmax_entries = 1")
    monkeypatch.setenv("REPO2BOX_DISCOVERY_CONFIG", str(rules))
    data = discover(root)
    assert data["index"] == ["build.zig"] and data["truncated"]

    _write(tmp_path, ".config/repo2box/discovery.toml", "patterns = ['(']")
    with pytest.raises(ValueError, match=r"discovery\.toml: invalid regex in patterns\[0\]"):
        discover(root)


@pytest.mark.parametrize(
    "content",
    [
        "patterns = [",
        "patterns = []",
        "patterns = ['(']",
        "patterns = [3]",
        "[tree]\nmax_depth = 0",
        "[tree]\nmax_entries = -1",
        "[tree]\nmax_depth = true",
        "[key_files]\nmax_entries = 2.5",
        "[key_files]\nmax_entires = 3",
        "[key_files]\npatterns = ['(']",
        "patterns = ['a']\n[key_files]\npatterns = ['b']",
    ],
)
def test_invalid_rules_report_source(tmp_path: Path, monkeypatch, content):
    rules = tmp_path / "broken.toml"
    rules.write_text(content)
    monkeypatch.setenv("REPO2BOX_DISCOVERY_CONFIG", str(rules))
    with pytest.raises(ValueError, match="broken.toml"):
        discover(tmp_path)


def test_untrusted_agent_configs_secrets_and_caches_excluded(tmp_path: Path, monkeypatch):
    rules = tmp_path / "rules.toml"
    rules.write_text("patterns = ['.*']")
    monkeypatch.setenv("REPO2BOX_DISCOVERY_CONFIG", str(rules))
    root = tmp_path / "repo"
    target = tmp_path / "analysis"
    for path in [
        ".env",
        "sub/.env.local",
        ".git/config",
        ".docker/config.json",
        ".mcp.json",
        ".repo2box/log",
        "sub/secret.pem",
        "node_modules/third/package.json",
        ".opencode/plugins/test.js",
        "opencode.jsonc",
        ".claude/settings.json",
        "AGENTS.md",
        "sub/CLAUDE.md",
    ]:
        _write(root, path, "hidden")
    (root / "leak").symlink_to(".env")
    (root / "plugins").symlink_to(".opencode", target_is_directory=True)
    _write(root, "scripts/setup.sh", "TOKEN=likely-private-value")
    _write(root, "README.md", "x" * 66000 + "\nTOKEN=likely-private-value")
    _write(root, "README", "binary\0data")
    (root / "binary").write_bytes(b"\xff\xfe")
    _write(root, "src/main.py", "pass")
    _write(root, ".env.example", "HOST=localhost")
    inventory = discover(root)
    assert set(inventory["index"]) == {".env.example", "src/main.py"}
    assert inventory["tree"]["entries"] == ["src/", ".env.example", "src/main.py"]
    assert not inventory["tree"]["truncated"]
    assert "private-value" not in json.dumps(inventory)
    analysis_copy(root, target)
    copied = {p.relative_to(target).as_posix() for p in target.rglob("*") if p.is_file()}
    assert copied == {".env.example", "src/main.py"}
    assert not (target / "src/main.py").stat().st_mode & 0o222
    assert (root / ".opencode/plugins/test.js").read_text() == "hidden"
    with pytest.raises(ValueError):
        analysis_copy(root, root / "analysis")
    with pytest.raises(ValueError):
        analysis_copy(root, target)


def test_tree_and_key_limits_are_independent_and_reload(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    rules = tmp_path / "rules.toml"
    _write(root, "apps/backend/go.mod", "module example")
    _write(root, "apps/web/package.json", "{}")
    _write(root, "bin/dev", "run")
    _write(root, "Procfile", "start")
    _write(root, "private/sub/.env", "never include")
    monkeypatch.setenv("REPO2BOX_DISCOVERY_CONFIG", str(rules))
    rules.write_text("[tree]\nmax_depth = 1\nmax_entries = 3")
    data = discover(root)
    assert data["tree"] == {
        "entries": ["apps/", "bin/", "Procfile"],
        "omitted_in": ["apps/", "bin/"],
        "max_depth": 1,
        "truncated": True,
    }
    assert data["index"] == ["apps/backend/go.mod", "apps/web/package.json"]
    assert not data["truncated"]

    rules.write_text("[tree]\nmax_depth = 3\nmax_entries = 8\n[key_files]\nmax_entries = 1")
    data = discover(root)
    assert data["index"] == ["apps/backend/go.mod"] and data["truncated"]
    assert not data["tree"]["truncated"] and not data["tree"]["omitted_in"]
    assert len(data["tree"]["entries"]) == 8
    assert "bin/dev" in data["tree"]["entries"]
    assert "apps/web/package.json" in data["tree"]["entries"]

    rules.write_text("[tree]\nmax_entries = 3\n[key_files]\npatterns = ['dev']")
    data = discover(root)
    assert data["tree"]["entries"] == ["apps/", "bin/", "apps/backend/"]
    assert data["tree"]["omitted_in"] == [".", "apps/", "apps/backend/", "bin/"]
    assert data["index"] == ["bin/dev"] and not data["truncated"]


def test_prompt_renders_directory_branches_and_deep_keys_once(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    _write(root, "apps/backend/go.mod", "module do-not-embed")
    _write(root, "bin/dev", "not-in-prompt")
    _write(root, "Procfile", "omitted body")
    _write(root, "setup\n$task", "omitted body")
    data = discover(root)
    context = {"goal": "run app", "repository": data}
    message = prompt(AgentTurn("targets", context, False, AsyncMock()))
    assert "├── apps/\n│   └── backend/ …" in message
    assert "├── bin/\n│   └── dev" in message
    assert "Procfile" in message and r"setup\n$task" in message
    assert message.count("apps/backend/go.mod") == 1
    assert "do-not-embed" not in message and "not-in-prompt" not in message
    assert json.loads(message.splitlines()[-1]) == {"goal": "run app"}
    assert context["repository"] is data
    followup = prompt(AgentTurn("repair", {"base_version": 1}, False, AsyncMock()))
    assert "## Repository structure" not in followup and "## Key files" not in followup
