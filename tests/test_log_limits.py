import re
from dataclasses import FrozenInstanceError

import pytest

from repo2box.log_limits import LogConfigError, LogLimits, clip, load_limits, split_budget


def test_defaults_immutable_and_custom_settings_reloaded(tmp_path, monkeypatch):
    monkeypatch.delenv("REPO2BOX_LOG_CONFIG", raising=False)
    defaults = load_limits()
    assert defaults == LogLimits(1_048_576, 8192, 16384, 4096, 25)
    with pytest.raises(FrozenInstanceError):
        defaults.disk_bytes = 1
    config = tmp_path / "logs.toml"
    monkeypatch.setenv("REPO2BOX_LOG_CONFIG", str(config))
    config.write_text("report_chars = 1000\nhead_percent = 50")
    assert load_limits() == LogLimits(report_chars=1000, head_percent=50)
    config.write_text("probe_chars = 300")
    assert load_limits() == LogLimits(probe_chars=300)


def test_log_limits_merge_default_home_and_explicit_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("REPO2BOX_LOG_CONFIG", raising=False)
    user = tmp_path / ".config/repo2box/log_limits.toml"
    user.parent.mkdir(parents=True, exist_ok=True)
    user.write_text("disk_bytes = 1000\nreport_chars = 90")
    assert load_limits() == LogLimits(disk_bytes=1000, report_chars=90)

    explicit = tmp_path / "limits.toml"
    explicit.write_text("report_chars = 200\nhead_percent = 50")
    monkeypatch.setenv("REPO2BOX_LOG_CONFIG", str(explicit))
    assert load_limits() == LogLimits(disk_bytes=1000, report_chars=200, head_percent=50)
    user.write_text("disk_bytes = 0")
    with pytest.raises(LogConfigError, match=r"log_limits\.toml: disk_bytes"):
        load_limits()


@pytest.mark.parametrize(
    "contents",
    [
        None,
        "disk_bytes = 0",
        "probe_chars = -1",
        "report_chars = false",
        "repair_chars = 1.0",
        "head_percent = 100",
        "head_percent = 0",
        "report_char = 1024",
        "[unknown]",
        "broken = [",
    ],
)
def test_bad_log_configuration_reports_its_path(tmp_path, monkeypatch, contents):
    config = tmp_path / "logs.toml"
    monkeypatch.setenv("REPO2BOX_LOG_CONFIG", str(config))
    if contents is not None:
        config.write_text(contents)
    with pytest.raises(ValueError, match="logs.toml"):
        load_limits()


def test_streams_share_budget_and_reclaim_unused_space():
    assert split_budget([], 20) == []
    assert split_budget([300, 0, 25], 90) == [65, 0, 25]
    assert split_budget([300, 20, 100], 90) == [35, 20, 35]
    assert split_budget([3, 8, 3], 90) == [3, 8, 3]
    assert split_budget([0, 0, 2], 0) == [0, 0, 0]
    small = split_budget([2, 2, 2], 2)
    assert sum(small) == 2 and max(small) == 1


def test_clip_keeps_summary_and_header_within_budget():
    output = "configure\n" + "compiling\n" * 1024 + "100% tests passed\n"
    assert clip(output, 16384, 25) == output
    report = clip(output, 4096, 25)
    start, count, end = re.split(r"\n\.\.\. \[(\d+) chars omitted\] \.\.\.\n", report)
    assert len(report) == 4096
    assert len(start) == (len(start) + len(end)) // 4
    assert len(output) == len(start) + int(count) + len(end)
    assert start.startswith("configure\n") and end.endswith("100% tests passed\n")


@pytest.mark.parametrize("by_bytes", [False, True])
def test_clip_honors_tiny_limits_and_multibyte_boundaries(by_bytes):
    text = "开头🚀\n" + "a丙b🌍" * 20 + "\n结束"

    def size(value):
        return len(value.encode()) if by_bytes else len(value)

    for limit in range(size(text) + 2):
        value = clip(text, limit, 25, by_bytes=by_bytes)
        assert size(value) <= limit
        assert "�" not in value
        if limit >= size(text):
            assert value == text
        elif limit >= size(text[0] + text[-1]):
            assert value.startswith(text[0]) and value.endswith(text[-1])
        if " omitted]" in value:
            left, count, unit, right = re.split(r"\n\.\.\. \[(\d+) (\w+) omitted\] \.\.\.\n", value)
            assert size(left) + int(count) + size(right) == size(text)
            assert unit == ("bytes" if by_bytes else "chars")
