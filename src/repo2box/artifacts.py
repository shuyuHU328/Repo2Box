"""Task-local output and strict, read-only loading of a prior run."""

import asyncio
import hashlib
import json
import os
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel

from .discovery import redact_probe_text
from .log_limits import LogLimits, clip, split_budget
from .models import Check, Plan, Report, Result
from .sandbox.runtime import CommandResult
from .verification import validate_saved_versions


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def checked(root: Path, name: str) -> Path:
    if (
        not name
        or "\\" in name
        or "\x00" in name
        or "\n" in name
        or "\r" in name
        or any(part in ("", ".", "..", ".git") for part in name.split("/"))
    ):
        raise ValueError("Invalid task-relative path")
    path = root
    for part in name.split("/"):
        path /= part
        if path.is_symlink():
            raise ValueError("Symbolic link in managed path")
    return path


def output_path(repo, output_dir, baseline) -> Path:
    home = Path(os.getenv("REPO2BOX_HOME") or Path.home() / ".repo2box").expanduser()
    path = Path(output_dir or home / "runs" / uuid4().hex).expanduser().resolve()
    for existing in (repo, baseline):
        if existing and "://" not in str(existing):
            parent = Path(existing).expanduser().resolve()
            if path.is_relative_to(parent):
                raise ValueError("Output must be outside the source and baseline")
    path.mkdir(mode=0o700, parents=True, exist_ok=False)
    return path


class Redactor:
    def __init__(self, inputs: dict[str, str], *, protected: tuple[str, ...] = ()):
        self._values = sorted(
            {v for v in (*inputs.values(), *protected) if v}, key=len, reverse=True
        )

    def mask(self, text: str) -> str:
        for value in self._values:
            text = text.replace(value, "[redacted]")
        return text

    def clean(self, value):
        if isinstance(value, BaseModel):
            value = value.model_dump(mode="json")
        if isinstance(value, str):
            return self.mask(value)
        if isinstance(value, (list, tuple)):
            return [self.clean(v) for v in value]
        if isinstance(value, dict):
            return {k: self.clean(v) for k, v in value.items()}
        return value


class Store(Redactor):
    def __init__(
        self,
        path: Path,
        inputs: dict[str, str],
        limits: LogLimits,
        *,
        protected: tuple[str, ...] = (),
    ):
        super().__init__(inputs, protected=protected)
        self.path = path
        self.reports: list[str] = []
        self.limits = limits
        self._started = time.monotonic()
        self._sequence = 0

    @contextmanager
    def span(self, stage: str, **fields):
        """Append before awaiting work, so an in-progress task is inspectable."""
        self._sequence += 1
        identity = {"id": self._sequence, "stage": stage, **fields}
        start = time.monotonic()

        def emit(event, **details):
            row = {
                **identity,
                **details,
                "event": event,
                "time": datetime.now(UTC).isoformat(timespec="milliseconds"),
                "elapsed_seconds": round(time.monotonic() - self._started, 4),
            }
            # Only engine-defined labels and counters, never commands or exceptions.
            with checked(self.path, "events.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")

        emit("start", status="running")
        outcome = {"status": "completed"}
        try:
            yield outcome
        except BaseException as exc:
            if isinstance(exc, TimeoutError):
                outcome["status"] = "timeout"
            elif isinstance(exc, asyncio.CancelledError):
                outcome["status"] = "cancelled"
            else:
                outcome["status"] = "failed"
            raise
        finally:
            emit("end", seconds=round(time.monotonic() - start, 4), **outcome)

    def excerpt(self, streams: dict, limit: int, *, by_bytes: bool = False) -> dict:
        """Share one output budget across stdout, stderr and adapter errors."""
        sizes = [len((v or "").encode()) if by_bytes else len(v or "") for v in streams.values()]
        budgets = split_budget(sizes, limit)
        return {
            key: clip(text, size, self.limits.head_percent, by_bytes=by_bytes) if text else text
            for (key, text), size in zip(streams.items(), budgets, strict=True)
        }

    def log_output(
        self, path: str, metadata: dict, output: CommandResult, *, sensitive: bool = False
    ) -> dict:
        """Persist one bounded log. Readers get independent views of the safe streams."""
        safe = {}
        for key in ("stdout", "stderr", "error"):
            text = getattr(output, key)
            if sensitive:
                # Injected inputs can be echoed in arbitrary transformed forms.
                safe[key] = "[sensitive step]" if key != "error" or text else None
            else:
                safe[key] = redact_probe_text(self.mask(text)) if text else text
        saved = self.excerpt(safe, self.limits.disk_bytes, by_bytes=True)
        self.save(path, {**metadata, **saved, "truncated": saved != safe}, validated=True)
        return safe

    def write(self, name: str, data: bytes):
        dest = checked(self.path, name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        temp = dest.parent / f".{uuid4().hex}.tmp"
        temp.write_bytes(data)
        temp.replace(dest)

    def save(self, name: str, data, *, validated: bool = False):
        # Mask free text at the boundary. Replacing substrings in an already
        # validated plan or result could corrupt image IDs, paths or enum values.
        if not validated:
            data = self.clean(data)
        text = (
            json.dumps(
                data, ensure_ascii=False, indent=2, default=lambda v: v.model_dump(mode="json")
            )
            + "\n"
        )
        self.write(name, text.encode())
        if name.startswith("reports/"):
            self.reports.append(name)

    def manifest(self, plan: Plan) -> dict[str, str]:
        names = ["plan.json", "targets.json", *plan.file_hashes, *self.reports]
        return {name: digest(checked(self.path, name).read_bytes()) for name in names}

    def save_experience(self, plan: Plan, image_id: str, text: str, source: str) -> str:
        # Advisory notes have their own digest. Losing them must not invalidate a baseline.
        record = {
            "commit": plan.commit,
            "version": plan.version,
            "image_id": image_id,
            "source": source,
            "experience": text,
        }
        data = json.dumps(record, ensure_ascii=False, indent=2).encode() + b"\n"
        self.write("experience.json", data)
        return digest(data)


class Baseline:
    def __init__(self, location: Path | str):
        root = Path(location).expanduser().resolve(strict=True)
        result = Result.model_validate_json(checked(root, "result.json").read_bytes())
        if not (
            result.status == "completed"
            and result.reusable
            and result.image
            and result.reports
            and result.verified_operations
        ):
            raise ValueError("Not a verified baseline")
        for name, checksum in result.manifest.items():
            if digest(checked(root, name).read_bytes()) != checksum:
                raise ValueError(f"Baseline has changed: {name}")
        self.plan = Plan.model_validate_json(checked(root, "plan.json").read_bytes())
        required = {"plan.json", "targets.json", *result.reports, *self.plan.file_hashes}
        if not required.issubset(result.manifest):
            raise ValueError("Incomplete baseline manifest")
        self.files = {name: checked(root, name).read_text() for name in self.plan.file_hashes}
        self.targets = [
            Check.model_validate(v) for v in json.loads(checked(root, "targets.json").read_bytes())
        ]
        self.image = result.image
        execution = next(
            (
                path
                for path in reversed(result.reports)
                if path.endswith(("-rebuild.json", "-baseline.json"))
            ),
            None,
        )
        if not execution:
            raise ValueError("Missing independent verification")
        self.report = Report.model_validate_json(checked(root, execution).read_bytes())
        if (
            not self.report.passed
            or self.report.sandbox_image != self.image
            or self.report.version != self.plan.version
            or self.report.operations != result.verified_operations
            or set(self.report.targets) != set(self.plan.target_refs)
        ):
            raise ValueError("Baseline report disagrees with the verified result")
        validate_saved_versions(self.plan.upgrade_spec, self.report)
        self.experience = self._experience(root, result.experience_digest)

    def _experience(self, root: Path, expected: str | None) -> str | None:
        if not expected:
            return None
        try:
            path = checked(root, "experience.json")
            if not path.is_file() or path.stat().st_size > 16384:
                return None
            data = path.read_bytes()
            if digest(data) != expected:
                return None
            record = json.loads(data)
            text = record["experience"]
            if (
                record["commit"] == self.plan.commit
                and record["version"] == self.plan.version
                and record["image_id"] == self.image.id
                and isinstance(text, str)
                and 0 < len(text) <= 1200
                and redact_probe_text(text) == text
            ):
                return text
        except (OSError, ValueError, KeyError, TypeError):
            pass  # Optional, never a source of verification evidence.
        return None
