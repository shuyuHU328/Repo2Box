"""Reconcile saved overlays with a different commit before attempting to reuse them."""

from pathlib import Path

from .artifacts import Baseline
from .models import NeedsInput
from .planning import CONFIG, Candidate, MissingBuildPath, compile_plan, source_hash


def restore(root: Path, baseline: Baseline, commit: str) -> Candidate:
    old = baseline.plan
    exact = commit == old.commit
    if not exact:
        conflicts = [
            name
            for name, original in old.source_hashes.items()
            if original != source_hash(root, name)
        ]
        if conflicts:
            raise NeedsInput("新提交已修改或新增原配置涉及的文件，请重新规划", conflicts)
    if CONFIG not in baseline.files:
        raise ValueError("Baseline is missing Dev Container config")
    try:
        result = compile_plan(
            root,
            old.repo,
            commit,
            baseline.files,
            baseline.targets,
            version=old.version,
            upgrade=old.upgrade_spec,
            locked=frozenset(old.locked_files),
        )
    except MissingBuildPath as exc:
        if exact:
            raise
        raise NeedsInput("新提交缺少原配置引用的路径，请重新规划", [exc.path]) from exc
    if exact and old != result.plan:
        raise ValueError("Saved plan and source no longer agree")
    return result
