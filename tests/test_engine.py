"""Exercise public entry points against local Git and an entirely simulated runtime."""

import asyncio
import json
import subprocess
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from opensandbox.exceptions import SandboxException

from repo2box import Engine, provision_workspace
from repo2box.agent.tools import _tools
from repo2box.artifacts import Baseline, digest
from repo2box.planning import CONFIG, GENERATED
from repo2box.sandbox import OpenSandboxRuntime
from repo2box.sandbox.runtime import CommandResult, ImageRef


def config(image="app:20", setup="install"):
    return {
        "image": image,
        "postCreateCommand": setup,
        "postStartCommand": "start",
        "customizations": {
            "repo2box": {
                "doctor": [{"run": "health", "service": "api"}],
                "verify": [{"run": "read", "expect_stdout": "ok"}],
            }
        },
    }


def commit(root, files):
    def git(*args):
        return subprocess.check_output(
            [
                "git",
                "-C",
                str(root),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "core.hooksPath=/dev/null",
                *args,
            ],
            text=True,
        ).strip()

    if not (root / ".git").exists():
        root.mkdir()
        git("init", "-q")
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body if isinstance(body, str) else json.dumps(body))
    git("add", ".")
    git("commit", "-qm", "example")
    return git("rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("REPO2BOX_HOME", str(tmp_path / "out"))
    monkeypatch.delenv("REPO2BOX_DISCOVERY_CONFIG", raising=False)
    monkeypatch.delenv("REPO2BOX_EXPLORATION_IMAGES", raising=False)
    return tmp_path / "repo"


def read(result, name):
    return json.loads((Path(result.output_dir) / name).read_text())


class Box:
    def __init__(self, runtime, image, root):
        self.runtime, self.image, self.root = runtime, image, root
        self.number = len(runtime.boxes)
        self.calls = []
        self.probes = []
        self.closed = False

    async def run(self, command, *, cwd, env, timeout):
        assert not self.closed and timeout > 0
        # Only formal execution requires a materialized candidate. Exploration uses probe().
        assert (self.root / CONFIG).is_file()
        self.calls.append((command, cwd, env))
        if self.runtime.on_run:
            response = await self.runtime.on_run(self, command, env)
            if response is not None:
                return response
        if command.startswith("fail"):
            return CommandResult(exit_code=1, stderr="missing library")
        if command == "version":
            return CommandResult(exit_code=0, stdout=self.image.name.split(":")[-1])
        return CommandResult(exit_code=0, stdout="ok\n")

    async def probe(self, command, *, cwd, timeout):
        assert not self.closed and timeout > 0 and cwd == "/workspace"
        self.probes.append(command)
        return CommandResult(exit_code=0, stdout=" ".join(self.probes))


class Runtime:
    def __init__(self, on_run=None):
        self.boxes = []
        self.pins = []
        self.on_run = on_run

    async def prepare(self, spec, root, *, pinned=None):
        self.pins.append(pinned)
        name = spec.image or "app:local"
        return pinned or ImageRef(
            name=name, id="sha256:" + digest(name.encode()), platform="linux/amd64"
        )

    @asynccontextmanager
    async def open(self, image, root, *, timeout):
        assert timeout > 0 and all(b.closed for b in self.boxes)
        box = Box(self, image, root)
        self.boxes.append(box)
        try:
            yield box
        finally:
            box.closed = True


class Agent:
    def __init__(self, handler, *, summarize=False):
        self.handler = handler
        self.summarize = summarize
        self.turns = []

    @asynccontextmanager
    async def open(self, source):
        assert source.name == "analysis" and not (source / ".git").exists()
        self.source = source
        yield self

    async def turn(self, turn):
        if turn.phase == "summary" and not self.summarize:
            return  # Simulate a client that doesn't implement optional summaries.
        self.turns.append(turn.phase)
        await self.handler(turn)


async def change(turn, cfg):
    accepted = await turn.call(
        "submit_repair_delta",
        {
            "base_version": turn.context["base_version"],
            "updates": [{"path": CONFIG, "content": json.dumps(cfg)}],
            "reason": "Reinstall missing library",
        },
    )
    assert accepted == {"accepted": True}


def build(repo, runtime, agent=None, **kwargs):
    return asyncio.run(
        Engine(runtime=runtime, agent=agent, use_agent=agent is not None).build(repo, **kwargs)
    )


@pytest.mark.parametrize(
    "actual,expected,passes",
    [
        ("5\n", "5\n", True),
        ("5\n", "5", True),
        ("5", "5", True),
        ("5", "5\n", False),
        ("5\n\n", "5\n", False),
        ("5 \n", "5", False),
        ("6\n", "5", False),
    ],
)
def test_verify_preserves_explicit_newlines(repo, actual, expected, passes):
    commit(repo, {CONFIG: {"image": "app:20"}})

    async def run(box, command, env):
        return CommandResult(exit_code=0, stdout=actual)

    result = build(repo, Runtime(run), targets=[{"run": "sum", "expect_stdout": expected}])
    assert result.reusable is passes
    assert result.status == ("completed" if passes else "failed")


def test_independent_rebuild_and_cross_process_replay(repo):
    sha = commit(repo, {CONFIG: config(), "app.go": "package main"})
    (repo / "app.go").write_text("unsaved")
    runtime = Runtime()
    r = build(repo, runtime)
    assert r.status == "completed" and r.reusable, r.summary
    assert r.verified_operations == ["service:api", "target-1"]
    assert read(r, "plan.json")["commit"] == sha
    assert read(r, "result.json") == r.model_dump(mode="json")
    assert runtime.pins == [None, r.image]
    assert len(runtime.boxes) == 2
    for box in runtime.boxes:
        assert [c[0] for c in box.calls] == ["install", "start", "health", "read"]
        assert box.closed and not box.root.exists()
    assert (repo / "app.go").read_text() == "unsaved"
    assert not (repo / ".devbox").exists()
    other = Runtime()
    replay = build(repo, other, baseline=r.output_dir)
    assert replay.reusable and other.pins == [r.image]
    assert read(replay, replay.reports[0])["mode"] == "rebuild"
    (Path(r.output_dir) / CONFIG).write_text("{}")
    with pytest.raises(ValueError, match="has changed"):
        Baseline(r.output_dir)


def test_diff_is_from_validated_commit_and_stale_overlays_are_rejected(repo):
    commit(repo, {CONFIG: config(), "go.mod": "v1"})
    first = build(repo, Runtime())
    commit(repo, {"go.mod": "v2"})
    commit(repo, {"README.md": "hello"})
    next_run = build(repo, Runtime(), baseline=first.output_dir)
    assert next_run.reusable, next_run.summary
    assert set(read(next_run, "evidence.json")["changed_paths"]) == {"go.mod", "README.md"}
    commit(repo, {CONFIG: config("app:22")})
    result = build(repo, Runtime(), baseline=first.output_dir)
    assert result.status == "needs_input" and result.missing == [CONFIG]


def test_moved_workspace_can_be_replanned_without_changing_acceptance(repo):
    original = {**config(), "workspaceFolder": "/workspace/backend"}
    commit(repo, {CONFIG: original, "backend/main.go": "package main"})
    first = build(repo, Runtime())
    assert first.reusable
    (repo / "backend").rename(repo / "api")
    commit(repo, {})
    manual = build(repo, Runtime(), baseline=first.output_dir)
    assert manual.status == "needs_input" and manual.missing == ["backend"]

    async def submit(turn):
        assert turn.phase == "plan" and "backend" in turn.context["prior_error"]
        await turn.call(
            "submit_plan", {"config": {**original, "workspaceFolder": "/workspace/api"}}
        )

    updated = build(repo, Runtime(), Agent(submit), baseline=first.output_dir)
    assert updated.reusable and read(updated, "reports/reuse.json")["configuration"] == "replanned"
    assert read(updated, "targets.json") == read(first, "targets.json")
    assert read(updated, "plan.json")["cwd"] == "/workspace/api"


def test_without_goal_or_project_evidence_no_claim_of_reuse(repo):
    commit(repo, {CONFIG: {"image": "tools", "postCreateCommand": "install"}})
    r = build(repo, Runtime())
    assert r.status == "completed" and not r.reusable and not r.verified_operations
    with pytest.raises(ValueError, match="verified baseline"):
        Baseline(r.output_dir)


def test_dependency_layer_is_built_once_and_reused_without_setup(repo, monkeypatch):
    from unittest.mock import AsyncMock

    commit(
        repo,
        {CONFIG: config(setup="pip install -r requirements.txt"), "requirements.txt": "lib==1"},
    )
    built = []

    class Builder(Runtime):
        async def prepare(self, spec, root, *, pinned=None):
            if not pinned:
                assert "pip install" in (root / spec.dockerfile).read_text()
                built.append((root / "requirements.txt").read_text())
            return await super().prepare(spec, root, pinned=pinned)

    async def submit(turn):
        assert turn.phase == "prebuild" and not turn.can_probe
        assert turn.context["setup"] == "pip install -r requirements.txt"
        await turn.call(
            "submit_prebuild",
            {
                "shared": {
                    "files": ["requirements.txt"],
                    "run": turn.context["setup"],
                    "doctor": "import-lib",
                    "post_create": None,
                },
                "reason": "Install pinned libraries once",
            },
        )

    runtime = Builder()
    agent = Agent(submit)
    engine = Engine(runtime=runtime, agent=agent, prebuild=True)
    result = asyncio.run(engine.build(repo))
    assert result.reusable, result.summary
    base = Baseline(result.output_dir)
    assert base.plan.setup is None and built == ["lib==1"]
    assert runtime.pins == [None, base.image]
    for box in runtime.boxes:
        assert [s[0] for s in box.calls] == ["start", "health", "import-lib", "read"]

    @asynccontextmanager
    async def workspace(self, image, root, *, timeout, keep_for):
        assert image == base.image
        box = AsyncMock(id="live")
        box.run.return_value = CommandResult(exit_code=0)
        yield box
        assert [s.args[0] for s in box.run.await_args_list] == ["start", "health", "import-lib"]

    monkeypatch.setattr(OpenSandboxRuntime, "open", workspace)
    assert asyncio.run(provision_workspace(base, lifetime=timedelta(hours=1))) == "live"
    assert asyncio.run(engine.build(repo, baseline=result.output_dir)).reusable
    assert built == ["lib==1"]
    commit(repo, {"requirements.txt": "lib==2"})
    assert asyncio.run(engine.build(repo, baseline=result.output_dir)).reusable
    assert built == ["lib==1", "lib==2"]
    assert agent.turns.count("prebuild") == 1


@pytest.mark.parametrize("decision", ["private", "unknown"])
def test_instance_setup_is_preserved_when_prebuild_is_unsafe(repo, decision):
    commit(repo, {CONFIG: config(setup="init-instance")})

    async def submit(turn):
        if decision == "private":
            await turn.call("submit_prebuild", {"shared": None, "reason": "per-instance state"})
        else:
            await turn.call("report_needs_input", {"reason": "unknown", "missing": ["scope"]})

    runtime = Runtime()
    result = asyncio.run(Engine(runtime=runtime, agent=Agent(submit), prebuild=True).build(repo))
    assert result.reusable and Baseline(result.output_dir).plan.setup == "init-instance"
    assert all(box.calls[0][0] == "init-instance" for box in runtime.boxes)


def test_unconfigured_repo_and_explicit_agent_gap(repo):
    commit(repo, {"Cargo.toml": "[package]"})
    assert build(repo, Runtime()).missing == [CONFIG]

    async def submit(t):
        await t.call("report_needs_input", {"reason": "missing registry", "missing": ["registry"]})

    result = build(repo, Runtime(), Agent(submit))
    assert result.status == "needs_input" and result.missing == ["registry"]
    assert result.recommendation is None


def test_agent_receives_tree_and_key_paths_and_can_read_source_on_demand(repo):
    files = {"go.mod": "module example.org/indexonly", "main.go": "package main"}
    sha = commit(repo, files)
    inventory = {
        "index": ["go.mod"],
        "truncated": False,
        "tree": {
            "entries": ["go.mod", "main.go"],
            "max_depth": 2,
            "omitted_in": [],
            "truncated": False,
        },
    }

    async def submit(turn):
        assert turn.context["repository"] == inventory
        assert not runtime.pins and not runtime.boxes
        for name, content in files.items():
            path = agent.source / name
            assert path.read_text() == content
            assert not path.stat().st_mode & 0o222
        await turn.call("submit_plan", {"config": config()})

    agent = Agent(submit)
    runtime = Runtime()
    result = build(repo, runtime, agent)
    assert result.reusable, result.summary
    assert agent.turns == ["plan"]
    assert runtime.pins == [None, result.image] and len(runtime.boxes) == 2
    assert not list((Path(result.output_dir) / "logs").glob("exploration-*.json"))
    assert read(result, "evidence.json") == {
        "repo": str(repo.resolve()),
        "commit": sha,
        "changed_paths": [],
        **inventory,
    }


EXPLORATION = {"image": "ubuntu:24.04", "reason": "Check native build dependencies"}


@pytest.mark.parametrize("enabled", [True, False], ids=["override", "disabled"])
def test_exploration_images_replace_defaults(repo, monkeypatch, enabled):
    commit(repo, {"Makefile": "build:"})
    tag = "registry.example.com/tools:3"
    pinned = "python@sha256:" + "a" * 64
    images = f" {tag} , {pinned} , {tag} " if enabled else ""
    monkeypatch.setenv("REPO2BOX_EXPLORATION_IMAGES", images)
    runtime = Runtime()

    async def submit(t):
        assert t.can_probe is enabled
        assert t.context.get("exploration_images", []) == ([tag, pinned] if enabled else [])
        with pytest.raises(ValueError):
            await t.call("create_exploration_sandbox", EXPLORATION)
        assert not runtime.pins
        if enabled:
            await t.call("create_exploration_sandbox", {**EXPLORATION, "image": pinned})
            assert runtime.boxes[0].image.name == pinned
        await t.call("submit_plan", {"config": config()})

    result = build(repo, runtime, Agent(submit))
    assert result.reusable, result.summary
    assert len(runtime.boxes) == (3 if enabled else 2)


def test_plan_can_explore_reset_then_build_and_rebuild_from_scratch(repo):
    commit(repo, {"Makefile": "build:"})
    secret = "PRIVATE-8b1d6cc4"
    cfg = config()
    cfg["customizations"]["repo2box"]["inputs"] = [{"name": "TOKEN", "description": "registry"}]

    async def run(box, command, env):
        assert all(b.closed and not b.root.exists() for b in runtime.boxes[:3])
        assert not box.probes and (box.root / "Makefile").read_text() == "build:"
        assert not (box.root / "probe-only").exists()
        assert env == ({"TOKEN": secret} if command == "install" else {})

    runtime = Runtime(run)

    async def submit(t):
        assert t.phase == "plan" and t.can_probe and secret not in str(t.context)
        images = t.context["exploration_images"]
        assert isinstance(images, list) and {"ubuntu:24.04", "python:3.12"} <= set(images)
        assert not runtime.pins
        response = await t.call("create_exploration_sandbox", EXPLORATION)
        assert response["image"] == "ubuntu:24.04" and response["ready"] is True
        first = runtime.boxes[0]
        assert (first.root / "Makefile").read_text() == "build:"
        (first.root / "probe-only").touch()
        with pytest.raises(ValueError):
            await t.call("run_probe_command", {"command": "inspect", "working_directory": "../"})
        await t.call("run_probe_command", {"command": "install"})
        with pytest.raises(ValueError):
            await t.call("submit_plan", {"config": {}})
        response = await t.call("run_probe_command", {"command": "inspect"})
        assert response["stdout"] == "install inspect"
        for image in ("ubuntu:24.04", "python:3.12"):
            await t.call("create_exploration_sandbox", {**EXPLORATION, "image": image})
            marker = runtime.boxes[-1].root / "probe-only"
            assert not marker.exists()
            marker.touch()
            response = await t.call("run_probe_command", {"command": "inspect"})
            assert response["stdout"] == "inspect"
        await t.call("submit_plan", {"config": cfg})
        with pytest.raises(ValueError):
            await t.call("create_exploration_sandbox", EXPLORATION)
        with pytest.raises(ValueError):
            await t.call("run_probe_command", {"command": "late"})

    result = build(repo, runtime, Agent(submit), inputs={"TOKEN": secret})
    assert result.reusable and result.repairs == 0, result.summary
    assert [b.image.name for b in runtime.boxes] == [
        "ubuntu:24.04",
        "ubuntu:24.04",
        "python:3.12",
        "app:20",
        "app:20",
    ]
    assert all(b.closed and not b.root.exists() for b in runtime.boxes)
    assert all(not b.calls for b in runtime.boxes[:3])
    assert [read(result, path)["mode"] for path in result.reports] == ["trial", "rebuild"]
    assert read(result, "logs/exploration-0001.json")
    assert read(result, "logs/probe-0001.json")["command"] == "install"
    assert not (repo / CONFIG).exists() and (repo / "Makefile").read_text() == "build:"
    assert not (repo / "probe-only").exists()


def test_plan_rejects_invalid_requests_and_closes_on_needs_input(repo):
    commit(repo, {"Makefile": "build:"})
    runtime = Runtime()

    async def submit(t):
        with pytest.raises(ValueError):
            await t.call("run_probe_command", {"command": "inspect"})
        for args in (
            {"image": EXPLORATION["image"]},
            {"reason": EXPLORATION["reason"]},
            {**EXPLORATION, "reason": "   "},
            {**EXPLORATION, "image": "untrusted/ubuntu:24.04"},
        ):
            with pytest.raises(ValueError):
                await t.call("create_exploration_sandbox", args)
        assert not runtime.pins and not runtime.boxes
        await t.call("create_exploration_sandbox", EXPLORATION)
        await t.call("report_needs_input", {"reason": "missing registry", "missing": ["registry"]})
        with pytest.raises(ValueError):
            await t.call("run_probe_command", {"command": "late"})

    result = build(repo, runtime, Agent(submit))
    assert result.status == "needs_input" and result.missing == ["registry"], result.summary
    assert result.repairs == 0 and len(runtime.boxes) == 1
    assert runtime.boxes[0].closed and not runtime.boxes[0].probes


def test_mcp_failed_switch_drops_old_instance_and_redacts_sdk_errors(repo):
    commit(repo, {"Makefile": "build:"})
    secret = "sensitive-adapter-detail"

    class FailedSwitch(Runtime):
        async def prepare(self, spec, root, *, pinned=None):
            if spec.image == "python:3.12":
                assert self.boxes[0].closed
                self.failed_root = root
                raise SandboxException(secret)
            return await super().prepare(spec, root, pinned=pinned)

    runtime = FailedSwitch()

    async def submit(turn):
        tools = _tools(turn, "localhost")

        async def call(name, args):
            # MCP requests need not share a task with each other or the engine.
            return await asyncio.create_task(tools.call_tool(name, args))

        await call("create_exploration_sandbox", EXPLORATION)
        await call("run_probe_command", {"command": "echo token=embedded-value"})
        with pytest.raises(ToolError, match="SandboxException") as exc:
            await call("create_exploration_sandbox", {**EXPLORATION, "image": "python:3.12"})
        assert secret not in str(exc.value)
        assert not runtime.failed_root.exists()
        with pytest.raises(ToolError, match="Create an exploration sandbox first"):
            await call("run_probe_command", {"command": "late"})
        await call("submit_plan", {"payload": {"config": config()}})

    result = build(repo, runtime, Agent(submit))
    assert result.reusable and result.repairs == 0, result.summary
    failed = read(result, "logs/exploration-0002.json")
    assert not failed["ready"] and secret not in str(failed)
    log = read(result, "logs/probe-0001.json")
    assert log["phase"] == "plan" and log["exploration"] == 1
    assert "embedded-value" not in str(log)


def test_no_more_tools_if_exploration_cleanup_fails(repo):
    commit(repo, {"Makefile": "build:"})

    class FailedCleanup(Runtime):
        @asynccontextmanager
        async def open(self, image, root, *, timeout):
            async with super().open(image, root, timeout=timeout) as box:
                yield box
            raise SandboxException("private details")

    async def submit(turn):
        await turn.call("create_exploration_sandbox", EXPLORATION)
        with pytest.raises(RuntimeError, match="cleanup failed"):
            await turn.call("create_exploration_sandbox", EXPLORATION)
        with pytest.raises(ValueError, match="closed"):
            await turn.call("submit_plan", {"config": config()})

    runtime = FailedCleanup()
    result = build(repo, runtime, Agent(submit))
    assert result.status == "failed" and "cleanup failed" in result.summary
    assert len(runtime.boxes) == 1 and "private details" not in result.summary


@pytest.mark.parametrize("cancel", [True, False], ids=["cancel", "deadline"])
def test_interrupted_plan_cleans_up_exploration(repo, cancel):
    commit(repo, {"Makefile": "build:"})
    runtime = Runtime()

    async def submit(t):
        await t.call("create_exploration_sandbox", EXPLORATION)
        if cancel:
            asyncio.current_task().cancel()
        await asyncio.sleep(10)

    engine = Engine(runtime=runtime, agent=Agent(submit), timeout=0.7)
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(engine.build(repo))
    else:
        result = asyncio.run(engine.build(repo))
        assert result.status == "failed" and "时限" in result.summary
    assert len(runtime.boxes) == 1 and runtime.boxes[0].closed


def test_target_plan_probe_repair_rebuild(repo):
    commit(repo, {"web/index.ts": "export {}", "backend/main.go": "package main"})
    script = GENERATED + "check.sh"

    async def submit(t):
        assert ("repository" in t.context) == (t.phase in {"targets", "plan"})
        if t.phase != "plan":
            with pytest.raises(ValueError):
                await t.call("create_exploration_sandbox", EXPLORATION)
        if t.phase == "targets":
            with pytest.raises(ValueError):
                await t.call("run_probe_command", {"command": "inspect"})
            await t.call(
                "submit_targets",
                {
                    "targets": [{"run": "sh " + script, "expect_stdout": "ok"}],
                    "files": {script: "echo ok"},
                },
            )
        elif t.phase == "plan":
            assert t.context["target_files"] == {script: "echo ok"}
            await t.call("submit_plan", {"config": config(setup="fail")})
        else:
            assert t.phase == "repair" and t.can_probe
            for i in range(5):
                result = await t.call("run_probe_command", {"command": str(i)})
            assert result["stdout"] == "0 1 2 3 4"
            with pytest.raises(ValueError, match="protected"):
                await t.call(
                    "submit_repair_delta",
                    {
                        "base_version": 1,
                        "updates": [{"path": script, "content": "true"}],
                        "reason": "skip",
                    },
                )
            await change(t, config())
            with pytest.raises(ValueError, match="closed"):
                await change(t, config())

    agent = Agent(submit)
    runtime = Runtime()
    r = build(repo, runtime, agent, goal="check API")
    assert r.status == "completed" and r.reusable, r.summary
    assert agent.turns == ["targets", "plan", "repair"]
    assert [len(b.probes) for b in runtime.boxes] == [5, 0, 0]
    assert r.repairs == 1 and read(r, "repairs/v2.json")["base_version"] == 1
    assert read(r, "targets.json")[0]["run"] == "sh " + script
    assert not (repo / CONFIG).exists()
    assert build(repo, Runtime(), baseline=r.output_dir).reusable


@pytest.mark.parametrize("fixed", [False, True])
def test_trial_and_rebuild_share_three_repairs(repo, fixed):
    commit(repo, {CONFIG: config(setup="fail-0")})

    async def run(box, cmd, env):
        if box.number == 3 and cmd == "read":
            return CommandResult(exit_code=0, stdout="unexpected")

    async def submit(t):
        version = t.context["base_version"]
        assert ("repository" in t.context) == (version == 1)
        assert t.can_probe == (version != 3)
        setup = "install" if version == 2 or (version == 3 and fixed) else f"fail-{version}"
        await change(t, config(setup=setup + "-fixed" if version == 3 and fixed else setup))

    rt = Runtime(run)
    r = build(repo, rt, Agent(submit))
    assert r.repairs == 3 and r.reusable == fixed, r.summary
    assert r.status == ("completed" if fixed else "failed")
    assert len(rt.boxes) == (6 if fixed else 5)
    assert all(b.closed for b in rt.boxes)


def test_missing_and_scoped_credentials(repo):
    cfg = config(setup="fail")
    cfg["customizations"]["repo2box"]["inputs"] = [{"name": "TOKEN", "description": "registry"}]
    commit(repo, {CONFIG: cfg})
    runtime = Runtime()
    missing = build(repo, runtime)
    assert missing.status == "needs_input" and missing.missing == ["TOKEN"] and not runtime.pins
    secret = "PRIVATE-8b1d6cc4"

    async def run(box, cmd, env):
        if env:
            return CommandResult(exit_code=int(cmd == "fail"), stdout=secret, stderr=secret[::-1])

    async def submit(t):
        assert (
            not t.can_probe and secret not in str(t.context) and secret[::-1] not in str(t.context)
        )
        with pytest.raises(ValueError):
            await t.call("run_probe_command", {"command": "inspect"})
        await change(t, {**cfg, "postCreateCommand": "install"})

    rt = Runtime(run)
    result = build(repo, rt, Agent(submit), inputs={"TOKEN": secret})
    assert result.reusable, result.summary
    for box in rt.boxes:
        for command, _, env in box.calls:
            assert env == ({"TOKEN": secret} if command in {"fail", "install"} else {})
    for path in Path(result.output_dir).rglob("*"):
        if path.is_file():
            assert secret not in path.read_text() and secret[::-1] not in path.read_text()


def test_deadline_stops_during_repair_and_cleans_up(repo):
    commit(repo, {CONFIG: config(setup="fail")})

    async def submit(t):
        await asyncio.sleep(10)

    runtime = Runtime()
    result = asyncio.run(Engine(runtime=runtime, agent=Agent(submit), timeout=0.7).build(repo))
    assert result.status == "failed" and "时限" in result.summary
    assert runtime.boxes[0].closed and result.repairs == 0 and result.reports


SPEC = {
    "checks": [
        {"name": "app", "run": "version", "evidence": "running application", "expected": "22"}
    ]
}


@pytest.mark.parametrize(
    "version,expected", [("22", "pass"), ("20", "block"), ("unknown", "unknown")]
)
def test_upgrade_uses_observed_version_and_clean_baseline(repo, version, expected):
    commit(repo, {CONFIG: config()})
    base = build(repo, Runtime())

    async def run(box, cmd, env):
        if cmd == "version" and box.number:
            return CommandResult(exit_code=0, stdout=version if version != "unknown" else "")

    async def submit(t):
        assert not t.can_probe
        assert ("repository" in t.context) == (t.phase in {"targets", "upgrade"})
        if t.phase == "targets":
            await t.call("submit_targets", SPEC)
        else:
            await change(t, config(image="app:22", setup=f"install-{t.context['base_version']}"))

    rt = Runtime(run)
    result = asyncio.run(
        Engine(runtime=rt, agent=Agent(submit)).upgrade(base.output_dir, "upgrade")
    )
    assert result.status == "completed" and result.recommendation == expected, result.summary
    assert result.reusable == (expected == "pass")
    assert rt.pins[:3] == [base.image, None, result.image]
    assert result.repairs == (3 if expected == "block" else 0)
    if expected == "pass":
        assert build(repo, Runtime(), baseline=result.output_dir).reusable


@pytest.mark.parametrize(
    "failure,advice",
    [("version", "block"), ("trial", "block"), ("prepare", "block"), ("incomplete", "unknown")],
)
def test_upgrade_keeps_verdict_when_repair_needs_input(repo, failure, advice):
    from repo2box.sandbox import CandidateError

    commit(repo, {CONFIG: config()})
    base = build(repo, Runtime())

    class UpgradeRuntime(Runtime):
        async def prepare(self, spec, root, *, pinned=None):
            if failure == "prepare" and pinned is None:
                raise CandidateError("missing image")
            return await super().prepare(spec, root, pinned=pinned)

    async def run(box, cmd, env):
        if box.number == 1 and cmd == "read":
            if failure == "trial":
                return CommandResult(exit_code=1, stderr="incompatible dependency")
            if failure == "incomplete":
                return CommandResult(exit_code=None, error="no terminal status")

    async def submit(t):
        if t.phase == "upgrade":
            await change(t, config("app:21" if failure == "version" else "app:22"))
        else:
            assert t.phase == "repair"
            await t.call("report_needs_input", {"reason": "manual fix", "missing": ["dependency"]})

    result = asyncio.run(
        Engine(runtime=UpgradeRuntime(run), agent=Agent(submit)).upgrade(base.output_dir, spec=SPEC)
    )
    assert result.status == "needs_input" and result.missing == ["dependency"]
    assert "manual fix" in result.summary and result.repairs == 0
    assert ("建议暂缓升级" if advice == "block" else "升级证据不足") in result.summary
    assert result.recommendation == advice and not result.reusable
    assert read(result, "result.json") == result.model_dump(mode="json")
    if failure == "prepare":
        assert "reports/prepare-v2.json" in result.reports
    else:
        assert "reports/compare-v2.json" in result.reports
        comparison = read(result, "reports/compare-v2.json")
        if failure == "version":
            assert comparison["versions"]["app"]["state"] == "version_mismatch"
            assert "从 20 变为 21，与要求的 22 不符" in result.summary
        elif failure == "trial":
            assert comparison["new_failures"] == ["target-1"]
            assert "target-1" in result.summary
        else:
            assert comparison["candidate_targets"]["target-1"] == "not_run"


def test_upgrade_reassesses_repaired_candidate(repo):
    commit(repo, {CONFIG: config()})
    base = build(repo, Runtime())

    async def submit(t):
        await change(t, config("app:21" if t.phase == "upgrade" else "app:22"))

    result = asyncio.run(
        Engine(runtime=Runtime(), agent=Agent(submit)).upgrade(base.output_dir, spec=SPEC)
    )
    assert result.recommendation == "pass" and result.reusable and result.repairs == 1
    assert read(result, "reports/compare-v2.json")["versions"]["app"]["state"] == "version_mismatch"
    assert read(result, "reports/compare-v3.json")["versions"]["app"]["state"] == "matched"


def test_upgrade_already_at_target(repo):
    commit(repo, {CONFIG: config("app:22")})
    base = build(repo, Runtime())
    rt = Runtime()
    r = asyncio.run(Engine(runtime=rt, use_agent=False).upgrade(base.output_dir, spec=SPEC))
    assert r.recommendation == "pass" and r.reusable and len(rt.boxes) == 1


def test_upgrade_normalizes_version_whitespace_on_both_sides(repo):
    commit(repo, {CONFIG: config("app:22")})
    base = build(repo, Runtime())
    spec = {"checks": [{**SPEC["checks"][0], "expected": " 22\r\n"}]}

    async def run(box, cmd, env):
        if cmd == "version":
            return CommandResult(exit_code=0, stdout="\t22\n")

    result = asyncio.run(
        Engine(runtime=Runtime(run), use_agent=False).upgrade(base.output_dir, spec=spec)
    )
    assert result.recommendation == "pass" and result.reusable, result.summary
    version = read(result, "reports/unchanged.json")["versions"]["app"]
    assert version["before"] == version["actual"] == version["expected"] == "22"


@pytest.mark.parametrize(
    "code,stdout", [(0, " \n"), (1, "22\n"), pytest.param(0, "x" * 16385, id="oversized")]
)
def test_explicit_probe_without_baseline_version_stops_before_upgrade(repo, code, stdout):
    commit(repo, {CONFIG: config()})
    base = build(repo, Runtime())

    async def run(box, cmd, env):
        if cmd == "version":
            return CommandResult(exit_code=code, stdout=stdout)

    async def unexpected(turn):
        pytest.fail(f"Invalid explicit probe triggered {turn.phase}")

    rt = Runtime(run)
    result = asyncio.run(
        Engine(runtime=rt, agent=Agent(unexpected)).upgrade(base.output_dir, spec=SPEC)
    )
    assert result.recommendation == "unknown" and not result.reusable, result.summary
    assert rt.pins == [base.image]


def test_generated_probe_is_rechecked_on_baseline_before_upgrade(repo):
    commit(repo, {CONFIG: config()})
    base = build(repo, Runtime())
    app = SPEC["checks"][0]
    db = {"name": "db", "run": "db-version", "evidence": "connected database", "expected": None}
    broken = {"checks": [{**app, "run": "fail-if-not-22"}, db]}
    fixed = {"checks": [app, db]}

    async def submit(t):
        if t.phase == "upgrade":
            assert t.context["baseline"]["versions"]["app"] == "20"
            await change(t, config("app:22"))
        elif "version_failures" in t.context:
            assert set(t.context["version_failures"]) == {"app"} and "repository" not in t.context
            for altered in (
                {"checks": [{**app, "expected": "20"}, db]},
                {"checks": [app, {**db, "run": "other-db-version"}]},
                {**fixed, "extra_targets": [{"run": "new-target"}]},
            ):
                with pytest.raises(ValueError):
                    await t.call("submit_targets", altered)
            await t.call("submit_targets", fixed)
        else:
            await t.call("submit_targets", broken)

    agent = Agent(submit)
    result = asyncio.run(Engine(runtime=Runtime(), agent=agent).upgrade(base.output_dir, "upgrade"))
    assert result.recommendation == "pass" and result.reusable, result.summary
    assert agent.turns == ["targets", "targets", "upgrade"]
    assert read(result, "targets.json") == read(base, "targets.json")
    assert read(result, "reports/compare-v2.json")["versions"]["app"]["actual"] == "22"


@pytest.mark.parametrize("budget,retries", [(0, 0), (3, 1)])
def test_unreadable_version_never_triggers_candidate_repairs(repo, monkeypatch, budget, retries):
    commit(repo, {CONFIG: config()})
    base = build(repo, Runtime())
    monkeypatch.setenv("REPO2BOX_MAX_REPAIRS", str(budget))

    async def submit(t):
        assert t.phase == "targets"
        if "version_failures" in t.context:
            assert (
                t.context["version_failures"]["app"]["error"] == "Version command returned no value"
            )
        await t.call("submit_targets", SPEC)

    async def run(box, cmd, env):
        if cmd == "version":
            return CommandResult(exit_code=0, stdout="\n")

    rt, agent = Runtime(run), Agent(submit)
    result = asyncio.run(Engine(runtime=rt, agent=agent).upgrade(base.output_dir, "upgrade"))
    assert result.recommendation == "unknown" and not result.reusable
    assert rt.pins == [base.image] * (retries + 1)
    assert result.repairs == retries


def test_configuration_error_during_image_build_is_repairable_without_a_box(repo):
    from repo2box.sandbox import CandidateError

    commit(repo, {CONFIG: config("bad:tag")})

    class MissingTag(Runtime):
        async def prepare(self, spec, root, *, pinned=None):
            if spec.image == "bad:tag":
                raise CandidateError("manifest unknown")
            return await super().prepare(spec, root, pinned=pinned)

    async def submit(t):
        assert t.phase == "repair" and not t.can_probe
        assert t.context["failure"]["phase"] == "prepare"
        await change(t, config())

    rt = MissingTag()
    r = build(repo, rt, Agent(submit))
    assert r.reusable and r.repairs == 1 and len(rt.boxes) == 2, r.summary
    assert read(r, "reports/prepare-v1.json")["error"] == "manifest unknown"


def test_upgraded_baseline_version_drift_fails_replay(repo):
    commit(repo, {CONFIG: config("app:22")})
    base = build(repo, Runtime())
    upgraded = asyncio.run(
        Engine(runtime=Runtime(), use_agent=False).upgrade(base.output_dir, spec=SPEC)
    )
    assert upgraded.reusable

    async def different_version(box, cmd, env):
        if cmd == "version":
            return CommandResult(exit_code=0, stdout="20")

    replay = build(repo, Runtime(different_version), baseline=upgraded.output_dir)
    assert not replay.reusable and replay.status == "failed"
    assert "版本" in replay.summary


def test_upgrade_must_not_silently_rewrite_the_lockfile(repo):
    commit(repo, {CONFIG: config(), "web/yarn.lock": "original"})
    base = build(repo, Runtime())

    async def tampered(box, cmd, env):
        if "sha256sum -c" in cmd:
            assert digest(b"original") in cmd and "/workspace/web/yarn.lock" in cmd
            if box.number:
                return CommandResult(exit_code=1, stderr="modified")

    async def submit(t):
        assert ("repository" in t.context) == (t.phase == "upgrade")
        await change(t, config("app:22", setup=f"install-{t.context['base_version']}"))

    result = asyncio.run(
        Engine(runtime=Runtime(tampered), agent=Agent(submit)).upgrade(base.output_dir, spec=SPEC)
    )
    assert result.recommendation == "block" and not result.reusable, result.summary
    assert read(result, "reports/002-trial.json")["steps"][-1]["phase"] == "integrity"


def test_short_input_cannot_corrupt_serialized_result_or_enum(repo):
    cfg = config()
    cfg["customizations"]["repo2box"]["inputs"] = [{"name": "TOKEN", "description": "registry"}]
    commit(repo, {CONFIG: cfg})
    values = {"TOKEN": "pass"}
    result = build(repo, Runtime(), inputs=values)
    assert result.reusable
    assert read(result, result.reports[-1])["targets"] == {"target-1": "passed"}
    assert build(repo, Runtime(), baseline=result.output_dir, inputs=values).reusable


def test_user_supplied_targets_override_config_without_a_model(repo):
    commit(repo, {CONFIG: config()})
    runtime = Runtime()
    result = asyncio.run(
        Engine(runtime=runtime, use_agent=False).build(
            repo, targets=[{"run": "check-api", "expect_stdout": "ok"}]
        )
    )
    assert result.reusable and read(result, "targets.json")[0]["run"] == "check-api"
    assert all(box.calls[-1][0] == "check-api" for box in runtime.boxes)
    with pytest.raises(ValueError):
        asyncio.run(Engine(runtime=runtime, use_agent=False).build(repo, goal="build", targets=[]))


def test_cross_commit_rebuild_prepares_dockerfile_again(repo):
    cfg = config()
    del cfg["image"]
    cfg["build"] = {"dockerfile": "Dockerfile", "context": ".."}
    commit(repo, {CONFIG: cfg, ".devcontainer/Dockerfile": "FROM tools", "Cargo.lock": "a"})
    base = build(repo, Runtime())
    commit(repo, {"Cargo.lock": "b"})
    runtime = Runtime()
    result = build(repo, runtime, baseline=base.output_dir)
    assert result.reusable, result.summary
    assert runtime.pins == [None, result.image]
    reuse = read(result, "reports/reuse.json")
    assert reuse["configuration"] == "reused" and reuse["image"] == "prepare"
    assert reuse["changed_paths"] == ["Cargo.lock"]


def events(result):
    return [
        json.loads(line)
        for line in (Path(result.output_dir) / "events.jsonl").read_text().splitlines()
    ]


def test_long_log_keeps_summary_and_original_output_while_comparing_before_clip(repo, capsys):
    from repo2box.cli import main

    commit(repo, {CONFIG: {"image": "app:20"}})
    text = "configure\n" + "compiling\n" * 1040 + "100% tests passed, 0 tests failed out of 22\n"

    async def run(box, cmd, env):
        if cmd == "check":
            return CommandResult(exit_code=0, stdout=text)

    rt = Runtime(run)
    result = build(repo, rt, targets=[{"run": "check", "expect_stdout": text}])
    assert result.reusable, result.summary
    step = read(result, result.reports[-1])["steps"][-1]
    assert step["phase"] == "verify" and step["truncated"]
    assert len(step["stdout"]) == 4096
    assert step["stdout"].startswith("configure\n") and step["stdout"].endswith("out of 22\n")
    log = read(result, step["log_path"])
    assert log["stdout"] == text and not log["truncated"]
    history = events(result)
    starts = [e["id"] for e in history if e["event"] == "start"]
    ends = [e for e in history if e["event"] == "end"]
    assert starts == sorted(e["id"] for e in ends)
    assert all(e["seconds"] >= 0 for e in ends)
    assert [e["mode"] for e in ends if e["stage"] == "destroy"] == ["trial", "rebuild"]
    assert ends[-1]["stage"] == "task" and ends[-1]["reusable"]
    assert main(["inspect", result.output_dir]) == 0
    timeline = capsys.readouterr().out
    assert "rebuild.verify" in timeline and step["log_path"] in timeline
    assert "compiling" not in timeline
    # Alter one character that falls inside the omitted region.
    mismatch = text[:6000] + "!" + text[6001:]
    failed = build(repo, rt, targets=[{"run": "check", "expect_stdout": mismatch}])
    assert failed.status == "failed"
    assert any(
        e["stage"] == "verify" and e["status"] == "failed" and e["exit_code"] == 0
        for e in events(failed)
    )


def test_probe_and_failed_step_have_independent_output_budgets(repo, monkeypatch):
    commit(repo, {"README.md": "test"})
    cfg = repo.parent / "limits.toml"
    cfg.write_text("disk_bytes=130\nreport_chars=80\nprobe_chars=145\nrepair_chars=200\n")
    monkeypatch.setenv("REPO2BOX_LOG_CONFIG", str(cfg))
    text = "开头" + "a" * 300 + "结束"

    async def run(box, cmd, env):
        if cmd == "fail-install":
            return CommandResult(exit_code=1, stderr=text)

    async def submit(t):
        if t.phase == "plan":
            await t.call("create_exploration_sandbox", EXPLORATION)
            probe = await t.call("run_probe_command", {"command": text})
            assert len(probe["stdout"]) == 145
            assert probe["stdout"].endswith("结束")
            await t.call("submit_plan", {"config": config(setup="fail-install")})
        else:
            failed = t.context["failure"]["steps"][0]
            assert len(failed["stderr"]) == 200 and failed["stderr"].endswith("结束")
            await change(t, config())

    result = build(repo, Runtime(run), Agent(submit))
    assert result.reusable and result.repairs == 1, result.summary
    step = read(result, result.reports[0])["steps"][0]
    assert len(step["stderr"]) == 80 and step["stderr"].endswith("结束")
    for path, stream in [(step["log_path"], "stderr"), ("logs/probe-0001.json", "stdout")]:
        logged = read(result, path)
        assert logged["truncated"] and len(logged[stream].encode()) <= 130
        assert logged[stream].startswith("开头") and logged[stream].endswith("结束")
    assert "开头" not in str(events(result))
    assert any(e["stage"] == "agent.repair" for e in events(result))


def test_sensitive_output_is_masked_before_any_truncation(repo):
    commit(repo, {CONFIG: config()})
    token = "sk-" + "x" * 50

    async def run(box, cmd, env):
        if cmd == "install":
            return CommandResult(exit_code=0, stdout="start" + "a" * 10000 + "\n" + token)

    result = build(repo, Runtime(run))
    assert result.reusable
    for path in Path(result.output_dir).rglob("*"):
        if path.is_file():
            assert token not in path.read_text()
    assert read(result, "logs/001-trial-001.json")["stdout"] == "[redacted]"


def test_tiny_report_limit_does_not_change_version_observation(repo, monkeypatch):
    commit(repo, {CONFIG: config("app:22")})
    base = build(repo, Runtime())
    cfg = repo.parent / "limits.toml"
    cfg.write_text("report_chars=1\n")
    monkeypatch.setenv("REPO2BOX_LOG_CONFIG", str(cfg))
    result = asyncio.run(
        Engine(runtime=Runtime(), use_agent=False).upgrade(base.output_dir, spec=SPEC)
    )
    assert result.recommendation == "pass" and result.reusable


def test_deadline_and_secondary_cleanup_error_are_both_visible(repo):
    commit(repo, {CONFIG: config()})

    class FailedCleanup(Runtime):
        @asynccontextmanager
        async def open(self, image, root, *, timeout):
            try:
                async with super().open(image, root, timeout=timeout) as box:
                    yield box
            finally:
                raise RuntimeError("cleanup failed")

    async def run(box, command, env):
        await asyncio.sleep(10)

    result = asyncio.run(
        Engine(runtime=FailedCleanup(run), use_agent=False, timeout=0.7).build(repo)
    )
    assert "时限" in result.summary and "cleanup failed" in result.summary
    timeline = events(result)
    assert timeline[-1]["status"] == "timeout"
    assert any(e["stage"] == "destroy" and e["status"] == "failed" for e in timeline)


def test_image_build_failure_keeps_docker_log_tail_for_repair(repo, monkeypatch):
    from unittest.mock import AsyncMock, Mock

    from repo2box.sandbox import opensandbox as sandbox

    commit(repo, {CONFIG: config()})
    detail = "building header\n" + "A" * 20000 + "\ndid not complete successfully: exit code: 1"
    process = Mock(returncode=1, communicate=AsyncMock(return_value=(b"", detail.encode())))

    class ImageFailure(Runtime):
        async def prepare(self, spec, root, *, pinned=None):
            if spec.image == "app:20":
                with monkeypatch.context() as m:
                    m.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
                    await sandbox._docker("buildx", "build", ".")
            return await super().prepare(spec, root, pinned=pinned)

    async def submit(t):
        error = t.context["failure"]["error"]
        assert len(error) == 16384 and "building header" in error and error.endswith("code: 1")
        await change(t, config("app:22"))

    result = build(repo, ImageFailure(), Agent(submit))
    assert result.reusable, result.summary
    step = next(e for e in events(result) if e["stage"] == "prepare" and e["status"] == "failed")
    assert step["exit_code"] == 1 and read(result, step["log_path"])["stderr"] == detail
    report = read(result, "reports/prepare-v1.json")
    assert len(report["error"]) == 4096 and report["error"].endswith("code: 1")


def test_invalid_log_configuration_does_not_reserve_run_directory(repo, monkeypatch):
    from repo2box.log_limits import LogConfigError

    cfg = repo.parent / "bad-log-limits.toml"
    cfg.write_text("report_chars = -10")
    monkeypatch.setenv("REPO2BOX_LOG_CONFIG", str(cfg))
    out = repo.parent / "first"
    with pytest.raises(LogConfigError):
        build(repo, Runtime(), output_dir=out)
    assert not out.exists()


@pytest.mark.parametrize("limit", [0, 1])
def test_user_config_controls_repair_loop_and_exploration(repo, limit):
    commit(repo, {"README.md": "run tests"})
    config_dir = Path.home() / ".config" / "repo2box"
    config_dir.mkdir(parents=True)
    (config_dir / "runtime.toml").write_text(
        f"[engine]\nmax_repairs={limit}\n[exploration]\nimages=[]"
    )

    async def submit(t):
        if t.phase == "plan":
            assert not t.can_probe
            assert t.context["exploration_images"] == []
            await t.call("submit_plan", {"config": config(setup="fail-a")})
        else:
            await change(t, config(setup="fail-b"))

    agent = Agent(submit)
    result = build(repo, Runtime(), agent)
    assert result.status == "failed" and result.repairs == limit
    assert agent.turns == ["plan"] + ["repair"] * limit


def test_private_build_and_upgrade_keep_git_and_model_credentials_separate(repo, monkeypatch):
    import os
    import shutil
    from unittest.mock import AsyncMock

    from repo2box import GitCredentials, ModelConfig

    sha = commit(repo, {CONFIG: config("app:22")})
    url = "https://git.example/org/application.git"
    credentials = GitCredentials(repo_url=url, username="developer", token="fixture-read-token")
    provider = ModelConfig(
        model="team/code", api_key="fixture-model-key", base_url="https://model.example/v1"
    )
    masked = (credentials.token, credentials.basic_auth(), provider.api_key)
    clone_calls = []
    original = asyncio.create_subprocess_exec

    async def spawn(binary, *args, cwd, env, **kwargs):
        assert binary == "git" and "http.followRedirects=false" in args
        assert not any(secret in str(args) for secret in masked)
        assert provider.api_key not in str(env)
        if "clone" in args:
            assert args[-4:-1] == ("--bare", "--", url)
            assert kwargs["stderr"] == asyncio.subprocess.DEVNULL
            assert str(cwd) == env["HOME"]
            # Ask Git to resolve its own header settings locally, without a remote request.
            options = ["git", "config", "--get-urlmatch", "http.extraHeader"]
            actual = await asyncio.to_thread(
                subprocess.check_output, [*options, url + "/info/refs"], cwd=cwd, env=env
            )
            assert actual.strip() == f"Authorization: Basic {credentials.basic_auth()}".encode()
            other = await asyncio.to_thread(
                subprocess.run,
                [*options, url + "-other"],
                cwd=cwd,
                env=env,
                capture_output=True,
                check=False,
            )
            assert other.returncode != 0 and not other.stdout
            shutil.copytree(repo / ".git", args[-1])
            clone_calls.append(url)
            return AsyncMock(
                returncode=0,
                communicate=AsyncMock(return_value=(b"", b"")),
                wait=AsyncMock(return_value=0),
            )
        assert "GIT_CONFIG_VALUE_0" not in env
        return await original(binary, *args, cwd=cwd, env=env, **kwargs)

    async def run(box, cmd, env):
        assert not env
        if cmd == "install":
            # Simulate a provider accidentally echoing a value into an adapter stream.
            return CommandResult(exit_code=0, stderr=" ".join(masked))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    before = dict(os.environ)
    engine = Engine(runtime=Runtime(run), model=provider, timeout=30)
    first = asyncio.run(engine.build(url, git_credentials=credentials))
    assert first.reusable, first.summary
    assert read(first, "plan.json")["commit"] == sha
    assert read(first, "plan.json")["repo"] == url
    second = asyncio.run(engine.upgrade(first.output_dir, spec=SPEC, git_credentials=credentials))
    assert second.recommendation == "pass", second.summary
    assert clone_calls == [url, url]
    for result in (first, second):
        files = [p for p in Path(result.output_dir).rglob("*") if p.is_file()]
        content = "\n".join(p.read_text() for p in files)
        assert "[redacted]" in content
        assert not any(secret in content for secret in masked)
    assert dict(os.environ) == before


# These images all satisfy the same application smoke test. Runtime checks are the
# only evidence that a later upgrade has retained the earlier environment promises.
_NODE = {"name": "node", "run": "node-major", "expected": "22", "evidence": "API runtime"}
_PG = {"name": "postgres", "run": "pg-major", "expected": None, "evidence": "connected database"}
_PY = {"name": "python", "run": "python-minor", "expected": "3.12", "evidence": "worker runtime"}
_TOOLCHAINS = {
    "web:original": ("20", "15", "3.11"),
    "web:node22": ("22", "15", "3.11"),
    "web:python312": ("22", "15", "3.12"),
    "web:node-regression": ("20", "15", "3.12"),
    "web:db-regression": ("22", "14", "3.12"),
    "web:node24": ("24", "15", "3.11"),
}


async def _versions(box, command, env):
    node, db, python = _TOOLCHAINS[box.image.name]
    versions = {
        "node-major": node,
        "node-full": node + ".1.0",
        "pg-major": db,
        "python-minor": python,
    }
    if command in versions:
        return CommandResult(exit_code=0, stdout=versions[command])


@pytest.fixture
def node22(repo, monkeypatch):
    monkeypatch.setenv("REPO2BOX_MAX_REPAIRS", "0")
    commit(repo, {CONFIG: config("web:original")})
    first = build(repo, Runtime())

    async def upgrade(t):
        await change(t, config("web:node22"))

    engine = Engine(runtime=Runtime(_versions), agent=Agent(upgrade))
    result = asyncio.run(engine.upgrade(first.output_dir, spec={"checks": [_NODE, _PG]}))
    assert result.reusable, result.summary
    return result


@pytest.mark.parametrize(
    "image,regressed",
    [
        ("web:python312", None),
        ("web:node-regression", "node"),
        ("web:db-regression", "postgres"),
    ],
)
def test_upgrade_python_preserves_previously_verified_node_and_database(
    repo, node22, image, regressed
):
    async def submit(t):
        if t.phase == "targets":
            assert t.context["baseline_versions"] == {"node": "22", "postgres": "15"}
            await t.call("submit_targets", {"checks": [_PY]})
        else:
            assert t.phase == "upgrade"
            await change(t, config(image))

    runtime = Runtime(_versions)
    engine = Engine(runtime=runtime, agent=Agent(submit))
    result = asyncio.run(engine.upgrade(node22.output_dir, "Upgrade the Python worker to 3.12"))
    comparison = read(result, "reports/compare-v3.json")
    assert set(comparison["versions"]) == {"node", "postgres", "python"}
    assert comparison["versions"]["python"]["state"] == "matched"
    assert not comparison["new_failures"]
    if regressed:
        assert result.recommendation == "block" and not result.reusable
        assert comparison["versions"][regressed]["state"] == "version_mismatch"
        with pytest.raises(ValueError, match="verified baseline"):
            Baseline(result.output_dir)
    else:
        assert result.recommendation == "pass" and result.reusable
        assert build(repo, Runtime(_versions), baseline=result.output_dir).reusable
    assert len(runtime.boxes) == 3  # Baseline, trial and independent rebuild.


@pytest.mark.parametrize("probe,target", [("node-major", "24"), ("node-full", "24.1.0")])
def test_explicit_same_component_upgrade_can_change_target_and_probe(node22, probe, target):
    async def submit(t):
        await change(t, config("web:node24"))

    runtime = Runtime(_versions)
    engine = Engine(runtime=runtime, agent=Agent(submit))
    spec = {"checks": [{**_NODE, "expected": target, "run": probe}]}
    result = asyncio.run(engine.upgrade(node22.output_dir, spec=spec))
    assert result.reusable and result.recommendation == "pass", result.summary
    assert Baseline(result.output_dir).report.versions == {"node": target, "postgres": "15"}
    assert any(call[0] == "node-major" for call in runtime.boxes[0].calls)


@pytest.mark.parametrize("probe,target", [("node-major", "24"), ("node-full", "24.1.0")])
def test_drifted_original_cannot_be_approved_as_already_upgraded(node22, probe, target):
    async def changed(box, cmd, env):
        if cmd in {"node-major", "node-full"}:
            return CommandResult(exit_code=0, stdout="24" if cmd == "node-major" else "24.1.0")
        return await _versions(box, cmd, env)

    runtime = Runtime(changed)
    spec = {"checks": [{**_NODE, "expected": target, "run": probe}]}
    engine = Engine(runtime=runtime, use_agent=False)
    result = asyncio.run(engine.upgrade(node22.output_dir, spec=spec))
    assert not result.reusable and result.recommendation == "unknown"
    assert "基线版本" in result.summary and len(runtime.boxes) == 1


@pytest.mark.parametrize("invalid", ["missing", "mismatch", "failed"])
def test_failed_or_inconsistent_version_evidence_cannot_seed_an_upgrade(node22, invalid):
    # The artifact manifest only establishes byte integrity. A version probe can
    # fail even if all application targets in the same report passed.
    report_name = next(name for name in node22.reports if name.endswith("-rebuild.json"))
    report = read(node22, report_name)
    if invalid == "missing":
        del report["versions"]["postgres"]
    elif invalid == "mismatch":
        report["versions"]["node"] = "20"
    else:
        next(step for step in report["steps"] if step["phase"] == "version")["passed"] = False
    data = json.dumps(report).encode()
    root = Path(node22.output_dir)
    (root / report_name).write_bytes(data)
    metadata = read(node22, "result.json")
    metadata["manifest"][report_name] = digest(data)
    (root / "result.json").write_text(json.dumps(metadata))

    # Publication, workspace handoff and upgrades all load the same validated record.
    with pytest.raises(ValueError, match="基线版本记录"):
        Baseline(node22.output_dir)


@pytest.mark.parametrize("version", ["22", "20"])
def test_workspace_validates_previous_versions_without_replaying_targets(
    node22, monkeypatch, version
):
    from unittest.mock import AsyncMock

    base = Baseline(node22.output_dir)
    sandbox = AsyncMock(id="workspace-1")
    sandbox.run.side_effect = [
        CommandResult(exit_code=0, stdout=text) for text in ("", "", "", version, "15")
    ]
    lifetime = timedelta(hours=2)

    @asynccontextmanager
    async def open_workspace(self, image, root, *, timeout, keep_for):
        assert image == base.image and keep_for == lifetime and 0 < timeout <= 90
        assert (root / CONFIG).read_text() == base.files[CONFIG]
        yield sandbox

    monkeypatch.setattr(OpenSandboxRuntime, "open", open_workspace)
    start = provision_workspace(base, lifetime=lifetime, timeout=90)
    if version == "22":
        assert asyncio.run(start) == "workspace-1"
    else:
        with pytest.raises(ValueError, match="versions"):
            asyncio.run(start)
    assert [call.args[0] for call in sandbox.run.await_args_list] == [
        "install",
        "start",
        "health",
        "node-major",
        "pg-major",
    ]
    assert base.plan.target_refs == ["target-1"]
