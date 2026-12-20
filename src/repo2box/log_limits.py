"""Engine-side limits for persisted output, reports and agent context."""

import os
import tomllib
from dataclasses import dataclass, fields
from importlib.resources import files
from pathlib import Path


class LogConfigError(ValueError):
    """Invalid or unreadable operator-supplied log limits."""


@dataclass(frozen=True)
class LogLimits:
    disk_bytes: int = 1_048_576
    probe_chars: int = 8_192
    repair_chars: int = 16_384
    report_chars: int = 4_096
    head_percent: int = 25

    def __post_init__(self):
        for field in fields(self):
            value = getattr(self, field.name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{field.name} must be a positive integer")
        if self.head_percent >= 100:
            raise ValueError("head_percent must be between 1 and 99")


def load_limits() -> LogLimits:
    """Apply optional operator overrides once per task, outside the target repository."""
    source = files(__package__).joinpath("log_limits.toml")
    try:
        values = tomllib.loads(source.read_text(encoding="utf-8"))
        if override := os.getenv("REPO2BOX_LOG_CONFIG"):
            source = Path(override).expanduser()
            values.update(tomllib.loads(source.read_text(encoding="utf-8")))
        if unknown := values.keys() - {field.name for field in fields(LogLimits)}:
            raise ValueError(f"unknown log setting {min(unknown)}")
        return LogLimits(**values)
    except (OSError, ValueError) as exc:
        raise LogConfigError(f"Cannot read log limits from {source}: {exc}") from exc


def split_budget(lengths: list[int], budget: int) -> list[int]:
    """Give short streams their full length before dividing the remainder evenly."""
    shares = [0] * len(lengths)
    for rank, index in enumerate(sorted(range(len(lengths)), key=lengths.__getitem__)):
        shares[index] = min(lengths[index], budget // (len(lengths) - rank))
        budget -= shares[index]
    return shares


def clip(text: str, limit: int, head_percent: int, *, by_bytes: bool = False) -> str:
    """Keep both ends of already redacted output. Include the marker in the limit."""
    if limit <= 0:
        return ""
    data = text.encode() if by_bytes else text
    size = len(data)
    if size <= limit:
        return text

    first = len(text[0].encode()) if by_bytes else 1
    last = len(text[-1].encode()) if by_bytes else 1
    if limit < first + last:
        # When even two characters do not fit, prefer the tail.
        return text[-1] if last <= limit else text[0] if first <= limit else ""

    unit = "bytes" if by_bytes else "chars"
    for template in (f"\n... [{{}} {unit} omitted] ...\n", "[+{}]", ""):
        reserve = len(template.format(size - limit))
        while limit - reserve >= first + last:
            room = limit - reserve
            left = max(first, min(room - last, room * head_percent // 100))
            right = size - (room - left)
            if by_bytes:
                # Move cuts off UTF-8 continuation bytes without decoding a partial character.
                while data[left] & 0xC0 == 0x80:
                    left -= 1
                right = size - (room - left)
                while data[right] & 0xC0 == 0x80:
                    right += 1
            marker = template.format(right - left)
            if len(marker) <= reserve:
                if by_bytes:
                    return data[:left].decode() + marker + data[right:].decode()
                return text[:left] + marker + text[right:]
            # Adding the marker can increase the number of digits in its count.
            reserve = len(marker)
