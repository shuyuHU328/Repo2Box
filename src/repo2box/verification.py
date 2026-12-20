"""Evidence-based verdicts. No model session or sandbox required."""

from .models import Report, UpgradeSpec, Verdict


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
