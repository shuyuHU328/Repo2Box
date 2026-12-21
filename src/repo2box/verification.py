"""Evidence-based verdicts. No model session or sandbox required."""

from .models import Report, UpgradeSpec, Verdict


def validate_saved_versions(spec: UpgradeSpec | None, report: Report) -> None:
    """A past version observation is useful only if the original check actually passed."""
    probes = [s for s in report.steps if s.phase == "version"]
    checks = spec.checks if spec else []
    if (
        len(probes) != len(checks)
        or any(not step.passed for step in probes)
        or set(report.versions) != {check.name for check in checks}
        or (spec and compare(spec, report, report)[0] != "pass")
    ):
        raise ValueError("基线版本记录缺失或未通过原升级要求，无法复用")


def inherit_checks(previous: UpgradeSpec, requested: UpgradeSpec) -> UpgradeSpec:
    """Only an explicit target for the same component replaces a confirmed constraint."""
    checks = {c.name: c for c in previous.checks}
    for check in requested.checks:
        if check.name not in checks or check.expected is not None:
            checks[check.name] = check
    return requested.model_copy(update={"checks": list(checks.values())})


def validate_probe_revision(
    original: UpgradeSpec, revised: UpgradeSpec, failed: set[str]
) -> UpgradeSpec:
    """Only the measurement command and evidence of a failed probe may change."""
    if revised.extra_targets != original.extra_targets or len(revised.checks) != len(
        original.checks
    ):
        raise ValueError("Keep all original checks and extra_targets")
    for old, new in zip(original.checks, revised.checks, strict=True):
        if (old.name, old.expected) != (new.name, new.expected):
            raise ValueError("Keep check names, order and target versions unchanged")
        if old.name not in failed and old != new:
            raise ValueError(f"Cannot modify a successful version check: {old.name}")
    return revised


def compare(spec: UpgradeSpec, baseline: Report, candidate: Report) -> tuple[Verdict, dict]:
    changes = {}
    for check in spec.checks:
        old = baseline.versions.get(check.name)
        actual = candidate.versions.get(check.name)
        wanted = check.expected if check.expected is not None else old
        if not actual or not wanted:
            state = "unverified"
        else:
            state = "matched" if actual == wanted else "version_mismatch"
        changes[check.name] = {"before": old, "actual": actual, "expected": wanted, "state": state}
    added = [
        key
        for key, status in candidate.targets.items()
        if status == "failed" and baseline.targets.get(key) == "passed"
    ]
    report = {
        "versions": changes,
        "new_failures": added,
        "baseline_targets": baseline.targets,
        "candidate_targets": candidate.targets,
    }
    if (
        any(item["state"] == "version_mismatch" for item in changes.values())
        or "failed" in candidate.targets.values()
        or any(
            not s.passed and s.phase != "version" and s.exit_code is not None
            for s in candidate.steps
        )
    ):
        return "block", report
    if (
        not baseline.passed
        or not candidate.passed
        or not baseline.operations
        or not set(baseline.operations).issubset(candidate.operations)
        or any(v["state"] == "unverified" or not v["before"] for v in changes.values())
        or set(candidate.targets) != set(baseline.targets)
    ):
        return "unknown", report
    return "pass", report
