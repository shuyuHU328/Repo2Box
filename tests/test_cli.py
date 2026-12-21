import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from repo2box import Engine, cli
from repo2box.models import Result


@pytest.fixture
def engine(monkeypatch):
    state = SimpleNamespace(
        result=Result(status="completed", summary="配置成功", reusable=True, output_dir="run"),
        call=None,
    )

    class FakeEngine:
        def __init__(self, *, timeout, use_agent, on_progress, prebuild):
            state.prebuild = prebuild
            state.timeout = timeout
            state.use_agent = use_agent
            self.progress = on_progress

        async def build(self, **kwargs):
            state.call = ("build", kwargs)
            self.progress("开始 " + kwargs["inputs"].get("TOKEN", ""))
            if isinstance(state.result, BaseException):
                raise state.result
            return state.result

        async def upgrade(self, **kwargs):
            state.call = ("upgrade", kwargs)
            return state.result

    monkeypatch.setattr(cli, "Engine", FakeEngine)
    return state


def test_build_defaults(engine, capsys):
    assert cli.main(["build", "."]) == 0
    assert engine.timeout is None  # Delegate to the runtime configuration.
    assert Engine(use_agent=False).timeout == 600
    assert engine.use_agent
    assert not engine.prebuild
    assert engine.call == (
        "build",
        {
            "repo": ".",
            "rev": "HEAD",
            "baseline": None,
            "output_dir": None,
            "goal": None,
            "inputs": {},
        },
    )
    output = capsys.readouterr()
    assert "配置成功" in output.out and "任务目录  run" in output.out
    assert "开始" in output.err


def test_prebuild_is_explicit_and_cannot_change_a_baseline(engine):
    assert cli.main(["build", ".", "--prebuild"]) == 0
    assert engine.prebuild
    for option in (["--no-agent"], ["--baseline", "./run"]):
        with pytest.raises(SystemExit) as error:
            cli.main(["build", ".", "--prebuild", *option])
        assert error.value.code == 2


def test_selective_environment_and_json(engine, capsys, monkeypatch, tmp_path):
    secret = 'sensitive"\nvalue'
    monkeypatch.setenv("TOKEN", secret)
    monkeypatch.setenv("PRIVATE", "unrequested")
    monkeypatch.delenv("MISSING", raising=False)
    engine.result = Result(
        status="needs_input", missing=["MISSING"], summary=f"输入不足 {secret}", output_dir="run"
    )
    args = ["build", ".", "--rev", "v1", "--baseline", "old", "--out", str(tmp_path)]
    args += ["--input-env", "TOKEN", "--input-env", "MISSING", "--timeout", "2.5"]
    assert cli.main([*args, "--goal", "编译", "--json", "--no-agent"]) == 3
    assert engine.timeout == 2.5
    assert not engine.use_agent
    assert engine.call == (
        "build",
        {
            "repo": ".",
            "rev": "v1",
            "baseline": Path("old"),
            "output_dir": tmp_path,
            "goal": "编译",
            "inputs": {"TOKEN": secret},
        },
    )
    output = capsys.readouterr()
    assert "sensitive" not in output.out + output.err
    assert "开始" in output.err
    assert json.loads(output.out)["missing"] == ["MISSING"]


def test_literal_env_file_and_upgrade_spec(engine, monkeypatch, tmp_path):
    env = tmp_path / "inputs"
    env.write_text("# comment\n\nTOKEN= a=$HOME $(false) #literal \nEMPTY=\n")
    spec = tmp_path / "spec.json"
    spec.write_text('{"checks": []}')
    repo = tmp_path / "source"
    plan = SimpleNamespace(repo=str(repo))
    monkeypatch.setattr(cli, "Baseline", lambda path: SimpleNamespace(plan=plan))
    args = ["upgrade", "--baseline", "old", "--env-file", str(env), "--spec", str(spec)]
    assert cli.main(args) == 0
    assert engine.call == (
        "upgrade",
        {
            "baseline": Path("old"),
            "output_dir": None,
            "spec": {"checks": []},
            "instruction": "",
            "inputs": {"TOKEN": " a=$HOME $(false) #literal ", "EMPTY": ""},
        },
    )
    plan.repo = str(tmp_path)
    with pytest.raises(SystemExit) as exc:
        cli.main(args)
    assert exc.value.code == 2


@pytest.mark.parametrize(("advice", "code"), [("block", 4), ("unknown", 4), ("pass", 0)])
def test_upgrade_exit_status(engine, advice, code):
    engine.result = engine.result.model_copy(update={"recommendation": advice})
    assert cli.main(["upgrade", "--baseline", "old", "--instruction", "升级 Node"]) == code
    assert engine.call[1]["instruction"] == "升级 Node"
    assert engine.call[1]["spec"] is None


def test_upgrade_needs_input_still_displays_block(engine, capsys):
    engine.result = Result(
        status="needs_input",
        recommendation="block",
        summary="需调整依赖",
        missing=["dependency"],
        output_dir="run",
    )
    args = ["upgrade", "--baseline", "old", "--instruction", "升级 Node"]
    assert cli.main(args) == 3
    text = capsys.readouterr().out
    assert "[需补充信息] 需调整依赖" in text and "升级建议  暂缓升级" in text
    assert "needs_input" not in text and "block" not in text
    assert cli.main([*args, "--json"]) == 3
    assert json.loads(capsys.readouterr().out) == engine.result.model_dump(mode="json")


@pytest.mark.parametrize("contents", ["[]", "null", "not JSON"])
def test_upgrade_spec_must_be_object(engine, tmp_path, contents):
    path = tmp_path / "spec.json"
    path.write_text(contents)
    with pytest.raises(SystemExit) as exc:
        cli.main(["upgrade", "--baseline", "old", "--spec", str(path)])
    assert exc.value.code == 2
    assert engine.call is None


def test_env_file_in_source_and_symlink_rejected(engine, tmp_path):
    repo = tmp_path / "source"
    repo.mkdir()
    inside, outside = repo / "inputs", tmp_path / "link"
    inside.write_text("TOKEN=private")
    outside.symlink_to(inside)
    for path in (inside, outside):
        with pytest.raises(SystemExit) as exc:
            cli.main(["build", str(repo), "--env-file", str(path)])
        assert exc.value.code == 2
    assert engine.call is None


@pytest.mark.parametrize("contents", ["TOKEN=secret\nTOKEN=other", "export TOKEN=secret", "secret"])
def test_malformed_env_does_not_leak(engine, tmp_path, contents, capsys):
    path = tmp_path / "inputs"
    path.write_text(contents)
    with pytest.raises(SystemExit) as exc:
        cli.main(["build", str(tmp_path / "source"), "--env-file", str(path)])
    assert exc.value.code == 2
    assert "secret" not in capsys.readouterr().err
    assert engine.call is None


@pytest.mark.parametrize(
    "args",
    [
        ["build", ".", "--input-env", "TOKEN", "--env-file", "inputs"],
        ["build", ".", "--input-env", "TOKEN=secret"],
        *[["build", ".", "--timeout", t] for t in ("0", "-1", "nan", "inf")],
        ["upgrade", "--baseline", "old"],
        ["upgrade", "--instruction", "升级 Node"],
    ],
)
def test_bad_arguments(engine, args, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(args)
    assert exc.value.code == 2
    assert "secret" not in capsys.readouterr().err
    assert engine.call is None


def test_failed_result_and_engine_error(engine, capsys):
    engine.result = engine.result.model_copy(update={"status": "failed", "reusable": False})
    assert cli.main(["build", "."]) == 1
    engine.result = ValueError("do not echo")
    assert cli.main(["build", "."]) == 1
    assert "do not echo" not in capsys.readouterr().err


def test_fixed_targets_file_and_goal_are_exclusive(engine, tmp_path):
    checks = tmp_path / "targets.json"
    checks.write_text('[{"run":"make check","expect_stdout":"ok"}]')
    assert cli.main(["build", ".", "--targets", str(checks), "--no-agent"]) == 0
    assert engine.call[1]["targets"][0].run == "make check"
    with pytest.raises(SystemExit) as conflict:
        cli.main(["build", ".", "--goal", "test", "--targets", str(checks)])
    assert conflict.value.code == 2
    checks.write_text("[]")
    with pytest.raises(SystemExit) as invalid:
        cli.main(["build", ".", "--targets", str(checks)])
    assert invalid.value.code == 2
