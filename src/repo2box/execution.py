"""Four-phase execution, shared by trial, clean rebuild and upgrade."""

import hashlib
import shlex
import time
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from .artifacts import Store
from .discovery import redact_probe_text
from .models import MAX_TEXT_CHARS, Check, NeedsInput, Plan, Report, Step
from .planning import Candidate
from .sandbox.runtime import Box, CommandResult, ImageRef


def tracked_hashes(root: Path) -> dict[str, str]:
    """Hash regular files from the pinned snapshot once, before any setup command."""
    hashes = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        name = path.relative_to(root).as_posix()
        if "\n" in name or "\r" in name:
            raise ValueError("Cannot verify a filename containing a newline")
        with path.open("rb") as stream:
            hashes[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    return hashes


def _integrity_batches(hashes: dict[str, str]):
    # Bound each command independently of the number of tracked files.
    batch = ""
    for path, checksum in hashes.items():
        if "\n" in path or "\r" in path:
            raise ValueError("Invalid checksum path")
        line = f"{checksum}  /workspace/{path}\n"
        if batch and len(batch) + len(line) > 12000:
            yield batch
            batch = ""
        batch += line
    if batch:
        yield batch


def remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("Task deadline reached")
    return seconds


def validate_inputs(plan: Plan, inputs: dict[str, str], *, include_verify: bool = True):
    missing = [
        i
        for i in plan.inputs
        if i.required
        and not inputs.get(i.name)
        and (include_verify or any(stage != "verify" for stage in i.stages))
    ]
    if missing:
        raise NeedsInput(
            "缺少必要输入 "
            + ", ".join(
                f"{i.name} ({i.scope}, {'/'.join(i.stages)}, {i.description})" for i in missing
            ),
            [i.name for i in missing],
        )


async def _run_check(
    box: Box, item: Check, *, cwd: str, env: dict[str, str], deadline: float, version_probe: bool
) -> CommandResult:
    """Evaluate the original command output before any log redaction or truncation."""
    output = await box.run(item.run, cwd=cwd, env=env, timeout=remaining(deadline))
    error = output.error
    if output.exit_code is None:
        error = error or "Command returned no terminal status"
    if version_probe and output.exit_code == 0:
        value = output.stdout.strip()
        if not value:
            error = error or "Version command returned no value"
        elif len(value) > MAX_TEXT_CHARS:
            error = error or "Version command returned an oversized value"
    expected = item.expect_stdout
    if expected is not None:
        # An explicit final newline is significant. Otherwise accept a
        # single line terminator from tools such as print() and echo.
        actual = output.stdout if expected.endswith("\n") else output.stdout.removesuffix("\n")
        if actual != expected:
            error = error or "Standard output did not match"
    if item.artifact:
        dest = PurePosixPath(item.artifact)
        if dest.is_absolute() or ".." in dest.parts or not dest.parts:
            raise ValueError("Artifact must be a project-relative file")
        evidence = await box.run(
            f"test -s {shlex.quote(str(dest))}",
            cwd=cwd,
            env={},
            timeout=remaining(deadline),
        )
        if evidence.exit_code != 0 or evidence.error:
            error = error or "Expected artifact is missing or empty"
    return output.model_copy(update={"error": error})


async def execute(
    box: Box,
    candidate: Candidate,
    image: ImageRef,
    mode: str,
    inputs: dict[str, str],
    deadline: float,
    store: Store,
    notify: Callable[[str], None],
    tracked: dict[str, str] | None = None,
) -> Report:
    plan = candidate.plan
    steps = []
    summaries = []
    operations = []
    targets = dict.fromkeys(plan.target_refs, "not_run")
    versions = {}
    number = len(store.reports) + 1
    # A user's workspace must never replay acceptance commands (e.g. creating orders).
    # Leave those targets explicitly not_run so this report cannot certify a new build.
    include_verify = mode != "workspace"
    validate_inputs(plan, inputs, include_verify=include_verify)

    async def run(
        phase: str, item: Check, *, label: str | None = None, version_name: str | None = None
    ) -> Step:
        env = {
            i.name: inputs[i.name] for i in plan.inputs if phase in i.stages and i.name in inputs
        }
        notify(f"{mode} · {phase}")
        log_path = f"logs/{number:03}-{mode}-{len(steps) + 1:03}.json"
        with store.span(phase, mode=mode, version=plan.version) as event:
            start = time.monotonic()
            output = await _run_check(
                box,
                item,
                cwd=plan.cwd,
                env=env,
                deadline=deadline,
                version_probe=version_name is not None,
            )
            passed = output.exit_code == 0 and not output.error
            metadata = {
                "phase": phase,
                "command": redact_probe_text(store.mask(label or item.run)),
                "passed": passed,
                "exit_code": output.exit_code,
                "seconds": round(time.monotonic() - start, 4),
                "log_path": log_path,
            }
            safe = store.log_output(log_path, metadata, output, sensitive=bool(env))
            event.update(
                status="completed" if passed else "failed",
                exit_code=output.exit_code,
                log_path=log_path,
            )

        # Neither the report limit nor the disk limit can change an acceptance decision.
        if version_name is not None:
            value = (safe["stdout"] or "").strip()
            versions[version_name] = value if passed and value and value != "[redacted]" else None
        summary = store.excerpt(safe, store.limits.report_chars)
        step = Step(**metadata, **summary, truncated=summary != safe)
        summaries.append(step)
        # Only failed commands need a larger diagnostic view for a subsequent repair.
        if not passed:
            details = store.excerpt(safe, store.limits.repair_chars)
            step = Step(**metadata, **details, truncated=details != safe)
        steps.append(step)
        return step

    protected = {k: v for k, v in (tracked or {}).items() if k not in candidate.files}
    protected.update({name: plan.file_hashes[name] for name in sorted(candidate.locked)})

    async def intact() -> bool:
        for batch in _integrity_batches(protected):
            # Keep failing paths in the report, not thousands of successful checks.
            command = f"printf %s {shlex.quote(batch)} | sha256sum -c - >/dev/null"
            step = await run(
                "integrity",
                Check(run=command),
                label=f"sha256sum -c ({batch.count(chr(10))} files)",
            )
            if not step.passed:
                return False
        return True

    ready = True
    for stage in ("setup", "startup"):
        command = getattr(plan, stage)
        if command and not (await run(stage, Check(run=command))).passed:
            ready = False
            break
    # A replacement of a generated assertion script must not become a passing result.
    if ready:
        ready = await intact()
    if ready:
        for item in plan.doctor:
            step = await run("doctor", item)
            if not step.passed:
                ready = False
            elif item.artifact:
                operations.append(f"artifact:{item.artifact}")
            elif item.service and plan.startup:
                operations.append(f"service:{item.service}")
        if plan.upgrade_spec:
            for check in plan.upgrade_spec.checks:
                await run("version", Check(run=check.run), version_name=check.name)
    if ready and (plan.doctor or plan.upgrade_spec):
        ready = await intact()
    if ready and include_verify:
        for ref, target in zip(plan.target_refs, candidate.targets, strict=True):
            step = await run("verify", target)
            if step.passed:
                targets[ref] = "passed"
                operations.append(ref)
            elif step.exit_code is not None:
                targets[ref] = "failed"
            if not await intact():
                break
    report = Report(
        mode=mode,
        version=plan.version,
        sandbox_image=image,
        steps=steps,
        operations=operations,
        versions=versions,
        targets=targets,
    )
    store.save(
        f"reports/{number:03}-{mode}.json",
        report.model_copy(update={"steps": summaries}),
        validated=True,
    )
    return report
