"""End-to-end summary and upgrade handoff with local Git and simulated agents."""

import asyncio
import json
from pathlib import Path

import pytest
from test_engine import SPEC, Agent, Runtime, build, change, commit, config, read

from repo2box import Engine
from repo2box.artifacts import Store
from repo2box.planning import CONFIG, GENERATED
from repo2box.sandbox.runtime import CommandResult

NOTE = "服务启动后完成了独立探活。"
EXPERIENCE = "先安装依赖，再启动服务并检查 API 连接。"


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    commit(root, {"README.md": "Example service"})
    return root


@pytest.mark.parametrize("explicit_spec", [False, True])
def test_verified_experience_reaches_both_upgrade_sessions(project, explicit_spec):
    runtime = Runtime()
    summaries = []

    async def submit(t):
        if t.phase == "plan":
            return await t.call("submit_plan", {"config": config()})
        summaries.append(t)
        assert len(runtime.boxes) == 2 and all(b.closed for b in runtime.boxes)
        with pytest.raises(ValueError):
            await t.call("run_probe_command", {"command": "pwd"})
        with pytest.raises(ValueError):
            await t.call("report_needs_input", {"reason": "no", "missing": ["dependency"]})
        await t.call("submit_summary", {"summary": NOTE, "experience": EXPERIENCE})

    agent = Agent(submit, summarize=True)
    base = build(project, runtime, agent)
    assert agent.turns == ["plan", "summary"]
    (turn,) = summaries
    assert not turn.can_probe and "repository" not in turn.context
    facts = turn.context["facts"]
    assert facts["reusable"] and facts["status"] == "completed" and facts["recommendation"] is None
    assert facts["outcome"] and base.summary.startswith(facts["outcome"]) and NOTE in base.summary
    assert read(base, "result.json")["summary"] == base.summary
    assert read(base, "experience.json")["experience"] == EXPERIENCE
    replay = build(project, Runtime(), baseline=base.output_dir)
    assert read(replay, "experience.json")["source"] == "baseline"
    assert read(replay, "experience.json")["experience"] == EXPERIENCE

    received = {}

    async def upgrade(t):
        received[t.phase] = t.context.get("baseline_experience")
        if t.phase == "targets":
            return await t.call("submit_targets", SPEC)
        await change(t, config("app:22"))

    engine = Engine(runtime=Runtime(), agent=Agent(upgrade))
    args = {"spec": SPEC} if explicit_spec else {"instruction": "升级到 22"}
    result = asyncio.run(engine.upgrade(base.output_dir, **args))
    assert result.reusable and result.recommendation == "pass", result.summary
    assert received == (
        {"upgrade": EXPERIENCE}
        if explicit_spec
        else dict.fromkeys(["targets", "upgrade"], EXPERIENCE)
    )
    assert read(result, "reports/compare-v2.json")["versions"]["app"]["actual"] == "22"
    assert "app 的版本从 20 变为 22" in result.summary and "升级验证通过" in result.summary
    assert "app 22" in read(result, "experience.json")["experience"]


@pytest.mark.parametrize(
    "failure", ["exception", "invalid", "credential", "input", "verdict", "control"]
)
def test_summary_failure_cannot_invalidate_or_leak_a_verified_build(project, failure):
    secret = "private-model-input"
    token = "sk-" + "a" * 32

    async def submit(t):
        if t.phase == "plan":
            return await t.call("submit_plan", {"config": config()})
        if failure == "exception":
            raise RuntimeError(secret)
        payload = {"summary": NOTE, "experience": EXPERIENCE}
        if failure == "invalid":
            payload["experience"] = []
        elif failure == "credential":
            payload["experience"] = token
        elif failure == "input":
            payload["summary"] = secret
        elif failure == "control":
            payload["summary"] = NOTE + "\n\x1b[2J"
        else:
            payload["recommendation"] = "block"
        await t.call("submit_summary", payload)

    agent = Agent(submit, summarize=True)
    result = build(project, Runtime(), agent, inputs={"TOKEN": secret})
    assert agent.turns == ["plan", "summary"]
    assert result.status == "completed" and result.reusable and result.recommendation is None
    assert result.summary and NOTE not in result.summary
    experience = read(result, "experience.json")["experience"]
    assert experience and experience != EXPERIENCE
    for value in (secret, token):
        assert value not in result.summary and value not in experience
    assert build(project, Runtime(), baseline=result.output_dir).reusable


@pytest.mark.parametrize("state", ["legacy", "missing", "changed", "invalid"])
def test_optional_experience_cannot_break_or_redirect_an_upgrade(project, state):
    commit(project, {CONFIG: config()})
    base = build(project, Runtime())
    assert base.summary and read(base, "experience.json")["experience"]
    path = Path(base.output_dir) / "experience.json"
    if state == "legacy":
        record = read(base, "result.json")
        del record["experience_digest"]
        (path.parent / "result.json").write_text(json.dumps(record))
    if state in {"legacy", "missing"}:
        path.unlink()
    elif state == "changed":
        path.write_text(json.dumps({**read(base, "experience.json"), "experience": "untrusted"}))
    else:
        path.write_text("{")

    async def upgrade(t):
        assert not t.context.get("baseline_experience")
        await change(t, config("app:22"))

    engine = Engine(runtime=Runtime(), agent=Agent(upgrade))
    result = asyncio.run(engine.upgrade(base.output_dir, spec=SPEC))
    assert result.recommendation == "pass" and result.reusable, result.summary


def test_blocked_upgrade_cannot_publish_experience(project, monkeypatch):
    monkeypatch.setenv("REPO2BOX_MAX_REPAIRS", "0")
    commit(project, {CONFIG: config()})
    base = build(project, Runtime())

    async def upgrade(t):
        if t.phase == "upgrade":
            return await change(t, config("app:21"))
        await t.call("submit_summary", {"summary": NOTE, "experience": EXPERIENCE})

    engine = Engine(runtime=Runtime(), agent=Agent(upgrade, summarize=True))
    result = asyncio.run(engine.upgrade(base.output_dir, spec=SPEC))
    assert result.recommendation == "block" and not result.reusable
    assert "建议暂缓升级" in result.summary and "21，与要求的 22 不符" in result.summary
    assert NOTE not in result.summary
    assert not (Path(result.output_dir) / "experience.json").exists()


def test_existing_config_and_same_commit_replay_do_not_start_a_summary_agent(project):
    commit(project, {CONFIG: config()})

    async def unexpected(turn):
        pytest.fail(f"Unexpected model turn: {turn.phase}")

    agent = Agent(unexpected, summarize=True)
    first = build(project, Runtime(), agent)
    replay = build(project, Runtime(), agent, baseline=first.output_dir)
    assert not agent.turns
    for result in (first, replay):
        assert result.reusable and result.summary
        assert read(result, "experience.json")["experience"]


def test_new_goal_is_independent_and_replanning_gets_history_once(project):
    commit(project, {CONFIG: config()})
    first = build(project, Runtime())
    history = read(first, "experience.json")["experience"]
    # A new version of the repository-owned config requires a fresh proposal.
    commit(project, {CONFIG: config("app:22")})
    received = []

    async def submit(t):
        received.append((t.phase, t.context.get("baseline_experience")))
        if t.phase == "targets":
            return await t.call("submit_targets", {"targets": [{"run": "new-test"}]})
        if t.phase == "plan":
            return await t.call("submit_plan", {"config": config("app:22", setup="fail setup")})
        if t.phase == "repair":
            return await change(t, config("app:22"))
        await t.call("submit_summary", {"summary": NOTE, "experience": EXPERIENCE})

    result = build(
        project, Runtime(), Agent(submit, summarize=True), baseline=first.output_dir, goal="新目标"
    )
    assert result.reusable, result.summary
    assert received == [("targets", None), ("plan", history), ("repair", None), ("summary", None)]
    assert read(result, "targets.json")[0]["run"] == "new-test"
    assert read(result, "experience.json")["experience"] == EXPERIENCE
    assert read(first, "experience.json")["experience"] == history


def test_failed_execution_explains_where_to_look_without_opening_an_agent(project):
    commit(project, {CONFIG: config(setup="fail install")})
    result = build(project, Runtime())
    assert result.status == "failed" and not result.reusable
    assert "退出码为 1" in result.summary and "1 项未完成" in result.summary
    step = read(result, result.reports[-1])["steps"][0]
    assert step["log_path"] in result.summary
    assert (Path(result.output_dir) / step["log_path"]).is_file()
    assert not (Path(result.output_dir) / "experience.json").exists()


@pytest.mark.parametrize("timeout", [0, 0.02])
def test_summary_timeout_or_disabled_preserves_verification(
    project, tmp_path, monkeypatch, timeout
):
    settings = tmp_path / "runtime.toml"
    settings.write_text(f"[engine]\nsummary_timeout_seconds = {timeout}\n")
    monkeypatch.setenv("REPO2BOX_RUNTIME_CONFIG", str(settings))

    async def submit(t):
        if t.phase == "plan":
            return await t.call("submit_plan", {"config": config()})
        await asyncio.sleep(2)
        pytest.fail("Optional summary exceeded its time budget")

    agent = Agent(submit, summarize=True)
    result = build(project, Runtime(), agent)
    assert agent.turns == (["plan", "summary"] if timeout else ["plan"])
    assert result.status == "completed" and result.reusable
    assert "独立重建通过" in result.summary
    assert read(result, "experience.json")["source"] == "engine"
    assert build(project, Runtime(), baseline=result.output_dir).reusable


def test_summary_evidence_excludes_sensitive_stages_and_tokens(project):
    secret = "private-registry-input"
    token = "sk-" + "A" * 40
    cfg = config(setup=f"sh {GENERATED}setup.sh")
    cfg["customizations"]["repo2box"]["inputs"] = [{"name": "TOKEN", "description": "registry"}]
    captured = []

    async def run(box, cmd, env):
        if env:
            return CommandResult(exit_code=0, stdout=secret[::-1])
        if cmd == "health":
            return CommandResult(exit_code=0, stdout=token)

    async def submit(t):
        if t.phase == "plan":
            return await t.call(
                "submit_plan",
                {
                    "config": cfg,
                    "files": {f"{GENERATED}setup.sh": "sensitive-setup"},
                },
            )
        captured.append(t.context["facts"])
        await t.call("submit_summary", {"summary": NOTE, "experience": EXPERIENCE})

    result = build(project, Runtime(run), Agent(submit, summarize=True), inputs={"TOKEN": secret})
    assert result.reusable and NOTE in result.summary
    (facts,) = captured
    assert "setup" not in facts and "scripts" not in facts
    for value in (secret, secret[::-1], token, "sensitive-setup"):
        assert value not in json.dumps(facts)
        assert value not in result.summary
        assert value not in read(result, "experience.json")["experience"]


def test_summary_uses_final_build_files_and_repair_rationale(project):
    cfg = config(setup="fail install")
    del cfg["image"]
    cfg["build"] = {"dockerfile": "repo2box/Dockerfile"}
    captured = []

    async def submit(t):
        if t.phase == "plan":
            return await t.call(
                "submit_plan",
                {
                    "config": cfg,
                    "files": {
                        f"{GENERATED}Dockerfile": "FROM app:20\nRUN install compiler",
                        f"{GENERATED}setup.sh": "install library",
                        f"{GENERATED}unrelated.sh": "ignored",
                    },
                },
            )
        if t.phase == "repair":
            return await change(t, {**cfg, "postCreateCommand": f"sh {GENERATED}setup.sh"})
        captured.append(t.context["facts"])
        await t.call("submit_summary", {"summary": NOTE, "experience": EXPERIENCE})

    result = build(project, Runtime(), Agent(submit, summarize=True))
    assert result.reusable and result.repairs == 1 and "1 轮" in result.summary
    (facts,) = captured
    assert "install compiler" in facts["dockerfile"]
    assert facts["scripts"] == {f"{GENERATED}setup.sh": "install library"}
    assert facts["proposed_changes"] == ["Reinstall missing library"]
    assert "fail install" not in json.dumps(facts)


def test_experience_write_error_does_not_invalidate_baseline(project, monkeypatch):
    commit(project, {CONFIG: config()})

    def unavailable(*args):
        raise OSError("cannot write optional notes")

    monkeypatch.setattr(Store, "save_experience", unavailable)
    result = build(project, Runtime())
    assert result.reusable and result.experience_digest is None
    assert build(project, Runtime(), baseline=result.output_dir).reusable
