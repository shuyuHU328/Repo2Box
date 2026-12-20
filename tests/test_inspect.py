import json

import pytest

from repo2box import cli
from repo2box.artifacts import Redactor
from repo2box.models import Result


def event(id, stage, elapsed, status="running", **kwargs):
    return (
        json.dumps(
            {
                "event": "start" if status == "running" else "end",
                "id": id,
                "stage": stage,
                "elapsed_seconds": elapsed,
                "status": status,
                **kwargs,
            }
        )
        + "\n"
    )


def test_live_timeline_is_local_grouped_and_ordered(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "Engine", lambda *a, **kw: pytest.fail("inspect used the engine"))
    path = tmp_path / "events.jsonl"
    data = (
        event(1, "task", 0)
        + event(2, "agent.plan", 0.05)
        + event(3, "probe", 0.1, mode="explore", command="private-command")
        + event(
            3,
            "probe",
            0.55,
            "failed",
            seconds=0.45,
            exit_code=7,
            log_path="logs/probe-0001.json",
            error="private-detail",
        )
        + event(2, "agent.plan", 1, "completed", seconds=0.95)
        + event(4, "verify", 1.01, mode="trial")
    )
    path.write_text(data + '{"event":"end","id":')
    assert cli.main(["inspect", str(tmp_path)]) == 0
    output = capsys.readouterr().out
    assert "private" not in output
    rows = [line.split() for line in output.splitlines()[1:]]
    assert rows == [
        ["0.000s", "-", "running", "task", "-", "-"],
        ["0.050s", "0.950s", "completed", "agent.plan", "-", "-"],
        ["0.100s", "0.450s", "failed", "explore.probe", "7", "logs/probe-0001.json"],
        ["1.010s", "-", "running", "trial.verify", "-", "-"],
    ]
    assert path.read_text() == data + '{"event":"end","id":'


@pytest.mark.parametrize(
    "record",
    [
        None,
        "",
        "{partial",
        "{private-data}\n",
        event(1, "task\x1b[2Jprivate-data", 0),
        event(1, "verify", 0, log_path="logs/../private-data"),
        event(1, "verify", 0, log_path="logs/private-data\n\x1b[2J"),
    ],
)
def test_missing_or_invalid_timeline_fails_safely(tmp_path, capsys, record):
    if record is not None:
        (tmp_path / "events.jsonl").write_text(record)
    assert cli.main(["inspect", str(tmp_path)]) == 1
    output = capsys.readouterr()
    assert not output.out and output.err
    assert "private-data" not in output.err and "\x1b" not in output.err


def test_plain_result_has_inspect_hint_but_json_is_unchanged(capsys):
    result = Result(status="completed", summary="ok", output_dir="my task", elapsed_seconds=1.25)
    cli._show(result, False, Redactor({}))
    output = capsys.readouterr().out
    assert "1.250 秒" in output and "repo2box inspect 'my task'" in output
    cli._show(result, True, Redactor({}))
    assert json.loads(capsys.readouterr().out) == result.model_dump(mode="json")
