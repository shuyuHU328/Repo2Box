"""Describe an assessment after execution. Notes never participate in verification."""

import asyncio
import time

from pydantic import Field

from .agent.driver import Driver
from .artifacts import Baseline, Store
from .discovery import redact_probe_text
from .log_limits import clip
from .models import Model, Report, Result
from .planning import GENERATED, Candidate


class Notes(Model):
    summary: str = Field(max_length=300, pattern=r"\S")
    experience: str = Field(max_length=1200)


def _excerpt(store: Store, text: str, limit: int = 180) -> str:
    safe = redact_probe_text(store.mask(text))
    line = " ".join(clip(safe, limit, store.limits.head_percent).split())
    return "".join(ch for ch in line if ch.isprintable())


def upgrade_details(comparison: dict, store: Store) -> list[str]:
    parts = []
    versions = comparison.get("versions", {}).items()
    # Surface unmet requirements first even when many components were checked.
    for name, check in sorted(versions, key=lambda item: item[1]["state"] == "matched")[:4]:
        before, actual, expected = (check[k] for k in ("before", "actual", "expected"))
        if not actual:
            detail = f"未能测得 {name} 的实际版本"
        elif before == actual:
            detail = f"{name} 的版本仍为 {actual}"
        else:
            detail = f"{name} 的版本从 {before} 变为 {actual}"
        if check["state"] == "version_mismatch":
            detail += f"，与要求的 {expected} 不符"
        parts.append(_excerpt(store, detail))
    if regressions := comparison.get("new_failures"):
        parts.append("升级后新增失败项 " + _excerpt(store, "、".join(regressions)))
    return parts


def _outcome(result: Result, report: Report, comparison: dict, store: Store) -> str:
    headline = result.summary
    if result.recommendation == "pass" and report.mode == "baseline":
        headline = "原环境已满足升级要求，无需变更"
    parts = [headline, *upgrade_details(comparison, store)]
    if result.repairs:
        parts.append(f"已提交 {result.repairs} 轮修正")
    if report.targets:
        states = list(report.targets.values())
        total, passed = len(states), states.count("passed")
        if passed == total:
            parts.append(f"通过了 {total} 项验收操作")
        else:
            counts = [
                (passed, "通过"),
                (states.count("failed"), "失败"),
                (states.count("not_run"), "未完成"),
            ]
            parts.append("验收操作中，" + "，".join(f"{n} 项{state}" for n, state in counts if n))
    for prefix, label in (("service:", "已确认服务可用"), ("artifact:", "已确认生成产物")):
        checks = [op.removeprefix(prefix) for op in report.operations if op.startswith(prefix)]
        if checks:
            parts.append(f"{label}（{_excerpt(store, '、'.join(checks))}）")
    failed = next((s for s in report.steps if not s.passed and s.phase != "version"), None)
    if failed:
        stage = {
            "setup": "配置环境",
            "startup": "启动环境",
            "doctor": "环境检查",
            "integrity": "文件完整性检查",
            "verify": "执行验收操作",
        }.get(failed.phase, failed.phase)
        detail = f"{stage}时出错"
        if failed.exit_code:
            detail += f"，退出码为 {failed.exit_code}"
        if failed.log_path:
            detail += f"，详见 {failed.log_path}"
        parts.append(detail)
    return "。".join(parts) + "。"


def _facts(result: Result, c: Candidate, report: Report, changes: list[str], store: Store) -> dict:
    plan = c.plan
    sensitive = {stage for item in plan.inputs for stage in item.stages}
    facts = {
        "status": result.status,
        "reusable": result.reusable,
        "recommendation": result.recommendation,
        "outcome": result.summary,
        "image": _excerpt(store, plan.image.image or plan.image.dockerfile or ""),
        "directory": _excerpt(store, plan.cwd),
        "proposed_changes": [_excerpt(store, text) for text in changes[-3:]],
        "versions": [_excerpt(store, f"{k} {v}") for k, v in report.versions.items() if v][:8],
    }
    # Only include bounded excerpts of generated build inputs. Do not read the checkout.
    if plan.image.dockerfile in c.files:
        facts["dockerfile"] = _excerpt(store, c.files[plan.image.dockerfile], 1200)
    scripts = {}
    for phase in ("setup", "startup"):
        command = getattr(plan, phase)
        if command and phase not in sensitive:
            facts[phase] = _excerpt(store, command, 320)
            for path, body in c.files.items():
                if path.startswith(GENERATED) and path in command and len(scripts) < 3:
                    scripts[_excerpt(store, path)] = _excerpt(store, body, 600)
    if scripts:
        facts["scripts"] = scripts
    checks = []
    for step in report.steps:
        if step.phase in sensitive or step.phase == "integrity":
            continue
        if not step.passed and "failure" not in facts:
            facts["failure"] = {
                "phase": step.phase,
                "exit_code": step.exit_code,
                "detail": _excerpt(store, step.error or step.stderr or step.stdout, 480),
            }
        if step.phase in {"verify", "version", "doctor"}:
            checks.append(
                {
                    "phase": step.phase,
                    "command": _excerpt(store, step.command),
                    "passed": step.passed,
                    "output": _excerpt(store, step.stdout, 320),
                    "log": step.log_path,
                }
            )
    facts["checks"] = checks[-8:]
    return facts


def _local_experience(facts: dict) -> str:
    lines = [f"环境来源为 {facts['image']}，工作目录为 {facts['directory']}。"]
    if facts["versions"]:
        lines.append("实测版本为 " + "、".join(facts["versions"]) + "。")
    for key, label in (("setup", "初始化"), ("startup", "启动")):
        if key in facts:
            lines.append(f"{label}使用 {facts[key]}。")
    for step in facts["checks"][-4:]:
        if step["passed"] and step["phase"] != "version":
            lines.append(f"已通过检查 {step['command']}。")
    if facts["proposed_changes"]:
        lines.append("历次配置提议的理由包括 " + "、".join(facts["proposed_changes"]) + "。")
    return clip("".join(lines), 1200, 65)


async def _notes(driver: Driver, facts: dict, timeout: float) -> Notes | None:
    # Never start a model just to write a report. Leave time for container cleanup.
    budget = min(timeout, driver.deadline - time.monotonic() - 5)
    if driver.session is None or budget <= 0:
        return None

    def validate(notes: Notes) -> Notes:
        if not notes.summary.isprintable():
            raise ValueError("Expected a single line of plain text")
        for text in (notes.summary, notes.experience):
            if redact_probe_text(text) != text or driver.store.mask(text) != text:
                raise ValueError("Sensitive summary")
        if not facts["reusable"] and notes.experience.strip():
            raise ValueError("An unverified environment cannot publish experience")
        return notes

    try:
        async with asyncio.timeout(budget):
            return await driver.ask("summary", Notes, validate, {"facts": facts})
    except Exception:  # noqa: BLE001 - an optional turn must not invalidate verification
        return None


async def summarize(
    result: Result,
    driver: Driver,
    candidate: Candidate,
    report: Report,
    comparison: dict,
    changes: list[str],
    *,
    baseline: Baseline | None,
    timeout: float,
) -> Result:
    store = driver.store
    outcome = _outcome(result, report, comparison, store)
    result = result.model_copy(update={"summary": outcome})
    facts = _facts(result, candidate, report, changes, store)
    notes = await _notes(driver, facts, timeout)
    if notes:
        result = result.model_copy(update={"summary": outcome + notes.summary.strip()})
    if not result.reusable:
        return result

    plan = candidate.plan
    if notes and notes.experience.strip():
        text, source = notes.experience.strip(), "opencode"
    elif (
        baseline
        and baseline.experience
        and baseline.plan == plan
        and baseline.targets == candidate.targets
    ):
        text, source = baseline.experience, "baseline"
    else:
        text, source = _local_experience(facts), "engine"
    try:
        checksum = store.save_experience(
            plan, report.sandbox_image.id, _excerpt(store, text, 1200), source
        )
    except (OSError, ValueError):
        return result
    return result.model_copy(update={"experience_digest": checksum})
