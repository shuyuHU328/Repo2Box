"""Public SDK. A single call owns its directory, resources and task deadline."""

import asyncio
import shutil
import time
from collections.abc import Callable
from contextlib import AsyncExitStack
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from .agent.api import Agent
from .agent.driver import Driver
from .agent.model_config import ModelConfig
from .artifacts import Baseline, Store, checked, output_path
from .discovery import discover, redact_probe_text
from .execution import execute, remaining, tracked_hashes, validate_inputs
from .log_limits import clip, load_limits
from .maintenance import restore
from .models import (
    Check,
    Delta,
    NeedsInput,
    PlanProposal,
    Report,
    Result,
    TargetProposal,
    UpgradeSpec,
    Verdict,
)
from .planning import (
    CONFIG,
    GENERATED,
    Candidate,
    apply_delta,
    compile_plan,
    from_proposal,
    with_upgrade,
)
from .prebuild import INSTALL_ROOT, PrebuildProposal, eligible, promote
from .repository import GitCredentials, MissingSource, Snapshot, checkout
from .sandbox import CandidateError, OpenSandboxRuntime, image_output
from .sandbox.runtime import Box, ImageRef, ImageSpec, Runtime
from .settings import load_runtime
from .summaries import summarize, upgrade_details
from .verification import compare, inherit_checks, validate_probe_revision


class Engine:
    def __init__(
        self,
        *,
        runtime: Runtime | None = None,
        agent: Agent | None = None,
        use_agent: bool = True,
        model: ModelConfig | None = None,
        prebuild: bool = False,
        timeout: float | None = None,
        on_progress: Callable[[str], None] | None = None,
    ):
        settings = load_runtime(timeout=timeout)
        self.runtime = runtime or OpenSandboxRuntime(
            domain=settings.opensandbox.domain, protocol=settings.opensandbox.protocol
        )
        self.max_repairs = settings.engine.max_repairs
        self.prebuild = prebuild and use_agent
        self.exploration_images = settings.exploration.images
        if agent is not None and model is not None:
            raise ValueError("Pass either an OpenCode model or a custom agent")
        self._model = model if use_agent else None
        if use_agent and agent is None:
            from .agent import OpenCodeAgent

            agent = OpenCodeAgent(image=settings.opencode.image, model=self._model)
        self.agent = agent if use_agent else None
        self.timeout = settings.engine.timeout_seconds
        self.summary_timeout = settings.engine.summary_timeout_seconds
        self.notify = on_progress or (lambda _: None)

    async def build(
        self,
        repo: str | Path,
        rev: str = "HEAD",
        *,
        goal: str | None = None,
        targets: list[Check | dict] | None = None,
        baseline: str | Path | None = None,
        output_dir: str | Path | None = None,
        inputs: dict[str, str] | None = None,
        git_credentials: GitCredentials | None = None,
    ) -> Result:
        if goal is not None and not goal.strip():
            raise ValueError("Provide a nonempty goal")
        if targets is not None:
            if goal is not None:
                raise ValueError("Provide a goal or explicit targets, not both")
            targets = TargetProposal(targets=targets).targets
        return await self._run(
            repo=repo,
            rev=rev,
            goal=goal,
            targets=targets,
            baseline=baseline,
            output_dir=output_dir,
            inputs=inputs,
            git_credentials=git_credentials,
        )

    async def upgrade(
        self,
        baseline: str | Path,
        instruction: str = "",
        *,
        spec: dict | UpgradeSpec | None = None,
        output_dir: str | Path | None = None,
        inputs: dict[str, str] | None = None,
        git_credentials: GitCredentials | None = None,
    ) -> Result:
        if not instruction.strip() and not spec:
            raise ValueError("Provide an upgrade instruction or version checks")
        return await self._run(
            baseline=baseline,
            instruction=instruction,
            spec=spec,
            output_dir=output_dir,
            inputs=inputs,
            git_credentials=git_credentials,
        )

    async def _run(
        self,
        *,
        baseline,
        output_dir,
        inputs,
        git_credentials: GitCredentials | None,
        repo=None,
        rev=None,
        goal=None,
        targets=None,
        instruction=None,
        spec=None,
    ) -> Result:
        start = time.monotonic()
        base = Baseline(baseline) if baseline else None
        if repo is None:
            if not base:
                raise ValueError("Upgrade requires a baseline")
            repo, rev = base.plan.repo, base.plan.commit
        values = dict(inputs or {})
        limits = load_limits()
        # Protect service credentials in reports, but never inject them as project inputs.
        protected = (self._model.api_key,) if self._model else ()
        if git_credentials:
            protected += (git_credentials.token, git_credentials.basic_auth())
        store = Store(output_path(repo, output_dir, baseline), values, limits, protected=protected)
        task = _Task(self, store, values, start + self.timeout)
        with store.span("task", mode="upgrade" if instruction is not None else "build") as event:
            task.notify(f"任务目录  {store.path}")
            timer = asyncio.timeout(max(0, task.deadline - time.monotonic()))
            try:
                async with timer, AsyncExitStack() as stack:
                    task.notify("固定提交并采集仓库信息")
                    with store.span("discovery"):
                        source = await stack.enter_async_context(
                            checkout(
                                repo,
                                rev,
                                baseline_commit=base.plan.commit if base else None,
                                git_credentials=git_credentials,
                            )
                        )
                        if base and source.repo != base.plan.repo:
                            raise ValueError("基线属于其他仓库")
                        task.snapshot = source
                        if instruction is not None or (base and base.plan.upgrade_spec):
                            task.tracked = await asyncio.to_thread(tracked_hashes, source.root)
                        evidence = await asyncio.to_thread(discover, source.root)
                        store.save(
                            "evidence.json",
                            {
                                "repo": source.repo,
                                "commit": source.commit,
                                "changed_paths": source.changed_paths,
                                **evidence,
                            },
                        )
                    task.driver = Driver(
                        self.agent,
                        source.root,
                        stack,
                        store,
                        task.deadline,
                        evidence,
                        self.exploration_images,
                        baseline_experience=base.experience if base else None,
                    )
                    if instruction is not None:
                        result = await task.upgrade(base, instruction, spec)
                    else:
                        result = await task.build(base, goal, targets)
                    remaining(task.deadline)
                    if task.assessed:
                        result = await summarize(
                            result,
                            task.driver,
                            *task.assessed,
                            task.changes,
                            baseline=base,
                            timeout=self.summary_timeout,
                        )
            except (MissingSource, NeedsInput) as exc:
                names = exc.paths if isinstance(exc, MissingSource) else exc.missing
                result = task.result(str(exc), status="needs_input", missing=names)
            except TimeoutError:
                event["status"] = "timeout"
                result = task.result("任务总时限已到，停止执行", status="failed")
            except asyncio.CancelledError:
                cancelled = task.result(
                    "任务已取消",
                    status="failed",
                    elapsed_seconds=round(time.monotonic() - start, 4),
                )
                store.save("result.json", cancelled, validated=True)
                raise
            except Exception as exc:  # noqa: BLE001 - keep a terminal result for adapter errors
                message = redact_probe_text(store.mask(str(exc)))
                detail = clip(message, 1800, store.limits.head_percent)
                # An expiring sandbox can raise again while unwinding a timed-out command.
                if timer.expired():
                    event["status"] = "timeout"
                    detail = f"任务总时限已到，退出时遇到 {type(exc).__name__}  {detail}"
                else:
                    detail = f"{type(exc).__name__}: {detail}"
                result = task.result(detail, status="failed")
            result = result.model_copy(
                update={
                    "elapsed_seconds": round(time.monotonic() - start, 4),
                    "output_dir": str(store.path),
                    "reports": list(store.reports),
                    "repairs": task.repairs,
                }
            )
            store.save("result.json", result, validated=True)
            if event["status"] != "timeout":
                event["status"] = result.status
            event.update(repairs=task.repairs, reusable=result.reusable)
            return result


class _Task:
    snapshot: Snapshot
    driver: Driver

    def __init__(self, engine: Engine, store: Store, inputs: dict[str, str], deadline: float):
        self.engine, self.store, self.inputs, self.deadline = engine, store, inputs, deadline
        self.repairs = 0
        self.preparations = 0
        self.tracked: dict[str, str] = {}
        self.required_versions: dict[str, str | None] = {}
        self._repair_assessment: tuple[Verdict, dict] | None = None
        self.assessed: tuple[Candidate, Report, dict] | None = None
        self.changes: list[str] = []

    def notify(self, text: str):
        self.engine.notify(self.store.mask(text))

    def result(self, summary: str, *, status="completed", **fields) -> Result:
        if "missing" in fields:
            fields["missing"] = self.store.clean(fields["missing"])
        if self._repair_assessment:
            verdict, comparison = self._repair_assessment
            fields.setdefault("recommendation", verdict)
            if status != "completed":
                advice = "建议暂缓升级" if verdict == "block" else "升级证据不足"
                details = upgrade_details(comparison, self.store)
                summary = "。".join([advice, *details, f"修复未完成。{summary}"])
        return Result(
            status=status,
            summary=self.store.mask(summary),
            output_dir=str(self.store.path),
            reports=self.store.reports,
            repairs=self.repairs,
            **fields,
        )

    def save(self, c: Candidate):
        content = [
            c.files,
            [t.model_dump() for t in c.targets],
            c.plan.upgrade_spec.model_dump() if c.plan.upgrade_spec else None,
        ]
        if self.store.clean(content) != content:
            raise ValueError("Configuration contains a supplied input value")
        for name, text in c.files.items():
            self.store.write(name, text.encode())
        self.store.save("plan.json", c.plan, validated=True)
        self.store.save("targets.json", c.targets, validated=True)

    def finish(self, c: Candidate, report: Report, *, verdict=None, comparison=None) -> Result:
        self.assessed = (c, report, comparison or {})
        if self.required_versions and any(
            not expected or report.versions.get(name) != expected
            for name, expected in self.required_versions.items()
        ):
            return self.result("未能复现基线中已核实的组件版本，请检查版本证据", status="failed")
        if not report.passed and verdict is None:
            return self.result("构建失败", status="failed")
        usable = report.passed and bool(report.operations) and verdict in (None, "pass")
        if verdict:
            summary = {"pass": "升级验证通过", "block": "建议暂缓升级", "unknown": "升级证据不足"}[
                verdict
            ]
        elif usable:
            summary = "独立重建通过，环境可复用"
        else:
            summary = "已完成环境检查，缺少项目运行或构建产物证据，未验证可复用性"
        return self.result(
            summary,
            reusable=usable,
            verified_operations=report.operations,
            recommendation=verdict,
            image=report.sandbox_image,
            manifest=self.store.manifest(c.plan) if usable else {},
        )

    async def build(
        self, base: Baseline | None, goal: str | None, targets: list[Check] | None
    ) -> Result:
        repo, commit, root = self.snapshot.repo, self.snapshot.commit, self.snapshot.root
        locked = {}
        if goal:

            def accept(p: TargetProposal):
                for path in p.files:
                    if not path.startswith(GENERATED) or checked(root, path).exists():
                        raise ValueError("New target scripts must use the generated directory")
                return p

            selection = await self.driver.ask("targets", TargetProposal, accept, {"goal": goal})
            targets, locked = selection.targets, selection.files
        pinned = None
        issue = ""
        candidate = None
        if base:
            if base.plan.upgrade_spec:
                self.required_versions = {
                    check.name: base.report.versions.get(check.name)
                    for check in base.plan.upgrade_spec.checks
                }
            try:
                candidate = restore(root, base, commit)
            except NeedsInput as exc:
                if not self.engine.agent:
                    raise
                issue = f"{exc}: {exc.missing}"
                if targets is None:
                    targets = base.targets
                    for name in base.plan.locked_files:
                        if checked(root, name).exists():
                            raise NeedsInput(
                                "已固定的验收文件进入仓库，请重新确认目标", [name]
                            ) from exc
                        locked[name] = base.files[name]
            if candidate and commit == base.plan.commit and targets is None:
                self.notify("从固定基线独立重建")
                self.save(candidate)
                report = await self.run_once(candidate, "rebuild", base.image)
                return self.finish(candidate, report)
            if candidate:
                if targets is not None:
                    if locked.keys() & candidate.files.keys():
                        raise ValueError("Target script conflicts with baseline file")
                    candidate = compile_plan(
                        root,
                        repo,
                        commit,
                        {**candidate.files, **locked},
                        targets,
                        version=candidate.plan.version,
                        upgrade=candidate.plan.upgrade_spec,
                        locked=candidate.locked | frozenset(locked),
                    )
                if candidate.plan.image.image:
                    pinned = base.image
        if candidate is None and not issue and checked(root, CONFIG).is_file():
            try:
                candidate = compile_plan(
                    root, repo, commit, locked, targets, locked=frozenset(locked)
                )
            except (ValueError, OSError) as exc:
                issue = str(exc)
        if candidate is None:
            if not self.engine.agent:
                raise NeedsInput(issue or "未找到可用的 Dev Container 配置", [CONFIG])
            self.notify("生成候选环境配置")

            def propose(proposal: PlanProposal):
                return compile_plan(
                    root,
                    repo,
                    commit,
                    from_proposal(proposal, locked),
                    targets,
                    upgrade=base.plan.upgrade_spec if base else None,
                    locked=frozenset(locked),
                )

            candidate = await self.driver.ask(
                "plan",
                PlanProposal,
                propose,
                {
                    "goal": goal,
                    "targets": targets,
                    "target_files": locked,
                    "prior_error": issue,
                    "changes": self.snapshot.changed_paths[:128],
                },
                open_exploration=self.open_exploration,
            )
        if self.engine.prebuild and not base and eligible(root, candidate):
            self.notify("提取可共享的安装步骤，保留实例初始化")
            candidate = await self.prebuild(candidate)
        if base:
            self.store.save(
                "reports/reuse.json",
                {
                    "from_commit": base.plan.commit,
                    "to_commit": commit,
                    "changed_paths": self.snapshot.changed_paths,
                    "configuration": "replanned" if issue else "reused",
                    "image": "pinned" if pinned else "prepare",
                    "reason": issue,
                },
            )
        return await self.build_candidate(candidate, pinned)

    async def prebuild(self, candidate: Candidate) -> Candidate:
        plan = candidate.plan
        root = self.snapshot.root

        def accept(proposal: PrebuildProposal):
            return promote(root, candidate, proposal), proposal.reason

        try:
            updated, reason = await self.driver.ask(
                "prebuild",
                PrebuildProposal,
                accept,
                {
                    "setup": plan.setup,
                    "workspace": plan.cwd,
                    "base": plan.image,
                    "build_context": plan.image.context or ".",
                    "install_root": INSTALL_ROOT,
                    "files": candidate.files,
                    "targets": candidate.targets,
                },
            )
        except NeedsInput:
            # An optional optimization cannot turn a runnable configuration into a gap.
            updated, reason = candidate, "缺少预构建依据，保留原始初始化命令"
        self.store.save(
            "reports/prebuild.json",
            {
                "promoted": updated is not candidate,
                "reason": reason,
                "setup_on_create": bool(updated.plan.setup),
            },
        )
        if updated is not candidate:
            self.changes.append(reason)
        return updated

    async def run_once(self, candidate: Candidate, mode: str, pinned: ImageRef | None) -> Report:
        async with AsyncExitStack() as stack:
            box, image = await self.open_box(stack, candidate, pinned, mode)
            return await execute(
                box,
                candidate,
                image,
                mode,
                self.inputs,
                self.deadline,
                self.store,
                self.notify,
                self.tracked,
            )

    def workspace(self, stack: AsyncExitStack) -> Path:
        temp = stack.enter_context(TemporaryDirectory(prefix="repo2box-work-"))
        root = Path(temp) / "source"
        shutil.copytree(self.snapshot.root, root, symlinks=True)
        return root

    async def open_exploration(self, stack: AsyncExitStack, name: str) -> tuple[Box, ImageRef]:
        self.notify(f"按需探索项目环境 {name}")
        root = self.workspace(stack)
        return await self._open(stack, ImageSpec(image=name), root, None, "explore")

    async def open_box(
        self, stack: AsyncExitStack, c: Candidate, pinned: ImageRef | None, mode: str
    ) -> tuple[Box, ImageRef]:
        validate_inputs(c.plan, self.inputs)
        root = self.workspace(stack)
        c.materialize(root)
        return await self._open(stack, c.plan.image, root, pinned, mode)

    async def _open(
        self,
        stack: AsyncExitStack,
        spec: ImageSpec,
        root: Path,
        pinned: ImageRef | None,
        mode: str,
    ) -> tuple[Box, ImageRef]:
        runtime = self.engine.runtime
        self.preparations += 1
        with self.store.span("prepare", mode=mode) as event, image_output() as records:
            try:
                image = await runtime.prepare(spec, root, pinned=pinned)
            finally:
                for i, record in enumerate(records, 1):
                    path = f"logs/image-{self.preparations:03}-{i}.json"
                    self.store.log_output(
                        path, {"mode": mode, "exit_code": record.exit_code}, record
                    )
                    event.update(log_path=path, exit_code=record.exit_code)
            if pinned and (pinned.id != image.id or pinned.platform != image.platform):
                raise RuntimeError("Pinned image mismatch")
        with self.store.span("create", mode=mode):
            manager = runtime.open(image, root, timeout=remaining(self.deadline))
            box = await manager.__aenter__()

            async def release(*exc):
                with self.store.span("destroy", mode=mode):
                    return await manager.__aexit__(*exc)

            stack.push_async_exit(release)
        return box, image

    async def revise(
        self, c: Candidate, context: dict, box: Box | None = None, *, upgrade=False
    ) -> Candidate:
        phase = "upgrade" if upgrade else "repair"
        self.notify(
            "提出升级配置" if upgrade else f"配置修复 {self.repairs + 1}/{self.engine.max_repairs}"
        )

        def accept(delta: Delta):
            updated = apply_delta(self.snapshot.root, c, delta)
            return updated, delta.reason

        new, reason = await self.driver.ask(
            phase,
            Delta,
            accept,
            {
                "base_version": c.plan.version,
                "files": c.files,
                "targets": c.targets,
                "upgrade_spec": c.plan.upgrade_spec,
                "locked_files": sorted(c.locked),
                **context,
            },
            box=box,
        )
        self.store.save(
            f"repairs/v{new.plan.version}.json",
            {
                "phase": phase,
                "base_version": c.plan.version,
                "reason": reason,
                "diff": c.diff(new),
                "previous": c.files,
            },
        )
        if not upgrade:
            self.repairs += 1
        self.changes.append(reason)
        for removed in c.files.keys() - new.files.keys():
            checked(self.store.path, removed).unlink(missing_ok=True)
        return new

    def _compare_candidate(
        self, spec: UpgradeSpec, baseline: Report, candidate: Report
    ) -> tuple[Verdict, dict]:
        verdict, comparison = compare(spec, baseline, candidate)
        self.store.save(f"reports/compare-v{candidate.version}.json", comparison)
        # Repair may stop for user input. Only a completed assessment may recommend release.
        if verdict != "pass":
            self._repair_assessment = (verdict, comparison)
        return verdict, comparison

    async def build_candidate(
        self,
        c: Candidate,
        pinned: ImageRef | None,
        baseline_report: Report | None = None,
    ) -> Result:
        while True:
            self._repair_assessment = None  # A revised candidate needs its own assessment.
            self.save(c)
            can_fix = self.engine.agent is not None and self.repairs < self.engine.max_repairs
            try:
                async with AsyncExitStack() as stack:
                    box, image = await self.open_box(stack, c, pinned, "trial")
                    trial = await execute(
                        box,
                        c,
                        image,
                        "trial",
                        self.inputs,
                        self.deadline,
                        self.store,
                        self.notify,
                        self.tracked,
                    )
                    if not trial.passed and can_fix:
                        context: dict = {"failure": trial}
                        if baseline_report is not None:
                            _, context["comparison"] = self._compare_candidate(
                                c.plan.upgrade_spec, baseline_report, trial
                            )
                        has_inputs = any(i.name in self.inputs for i in c.plan.inputs)
                        c = await self.revise(
                            c,
                            context,
                            None if has_inputs else box,
                        )
                        pinned = None
                        continue
                # The trial box (including its exploration session) has been destroyed.
                last = trial
                if trial.passed:
                    last = await self.run_once(c, "rebuild", image)
            except CandidateError as exc:
                limits = self.store.limits
                detail = redact_probe_text(self.store.mask(str(exc)))
                failure = {
                    "phase": "prepare",
                    "version": c.plan.version,
                    "error": clip(detail, limits.repair_chars, limits.head_percent),
                }
                self.store.save(
                    f"reports/prepare-v{c.plan.version}.json",
                    {**failure, "error": clip(detail, limits.report_chars, limits.head_percent)},
                )
                if baseline_report is not None:
                    self._repair_assessment = ("block", {})
                if not can_fix:
                    if baseline_report is not None:
                        return self.result("升级环境准备失败，建议暂缓升级")
                    raise
                c = await self.revise(c, {"failure": failure})
                pinned = None
                continue
            if baseline_report is not None:
                verdict, comparison = self._compare_candidate(
                    c.plan.upgrade_spec, baseline_report, last
                )
                if can_fix and verdict == "block":
                    c = await self.revise(c, {"failure": last, "comparison": comparison})
                    pinned = None
                    continue
                return self.finish(c, last, verdict=verdict, comparison=comparison)
            if not last.passed and can_fix:
                c = await self.revise(c, {"failure": last})
                pinned = None
                continue
            return self.finish(c, last)

    async def upgrade(
        self, base: Baseline, instruction: str, spec: dict | UpgradeSpec | None
    ) -> Result:
        original = restore(self.snapshot.root, base, self.snapshot.commit)
        request = {
            "upgrade_instruction": instruction,
            "files": original.files,
            "targets": original.targets,
        }
        previous = original.plan.upgrade_spec
        if previous:
            request["baseline_checks"] = previous.checks
            request["baseline_versions"] = base.report.versions
        can_correct = spec is None and self.engine.max_repairs > 0
        if spec is None:
            spec = await self.driver.ask("targets", UpgradeSpec, lambda s: s, request)
        else:
            spec = UpgradeSpec.model_validate(spec)

        prior_runs = {}
        if previous:
            spec = inherit_checks(previous, spec)
            prior_runs = {check.name: check.run for check in previous.checks}
            # A new probe may use different precision. Reproduce the stored measurements
            # separately in that case; otherwise share the baseline run below.
            if any(c.name in prior_runs and c.run != prior_runs[c.name] for c in spec.checks):
                previous_run = await self.run_once(original, "baseline", base.image)
                if not previous_run.passed or previous_run.versions != base.report.versions:
                    return self.result(
                        "原环境未能复现基线版本，无法确定升级影响", recommendation="unknown"
                    )

        # A missing baseline measurement cannot be repaired by changing the candidate.
        while True:
            c = with_upgrade(original, spec)
            self.save(c)
            self.notify("复验原环境")
            old = await self.run_once(c, "baseline", base.image)
            if not old.passed or not old.operations:
                return self.result("原环境未通过复验，无法确定升级影响", recommendation="unknown")
            drift = [
                check.name
                for check in spec.checks
                if prior_runs.get(check.name) == check.run
                and old.versions.get(check.name) != base.report.versions[check.name]
            ]
            if drift:
                return self.result(
                    "原环境未能复现基线版本：" + "、".join(drift), recommendation="unknown"
                )
            steps = (s for s in old.steps if s.phase == "version")
            failures = {
                check.name: step
                for check, step in zip(spec.checks, steps, strict=True)
                if not old.versions.get(check.name)
            }
            if not failures:
                break
            if not can_correct:
                return self.result(
                    "未能读取原环境版本，请检查版本探测命令：" + "、".join(failures),
                    recommendation="unknown",
                )
            can_correct = False
            self.notify("原环境版本取证失败，修正探测命令后重新复验")
            self.store.save("repairs/version-checks.json", {"previous": spec, "failures": failures})
            spec = await self.driver.ask(
                "targets",
                UpgradeSpec,
                partial(validate_probe_revision, spec, failed=set(failures)),
                {**request, "previous_spec": spec, "version_failures": failures},
            )
            self.repairs += 1

        verdict, comparison = compare(spec, old, old)
        if verdict == "pass":
            self.store.save("reports/unchanged.json", comparison)
            return self.finish(c, old, verdict="pass", comparison=comparison)
        if not self.engine.agent:
            return self.result(
                "当前环境未满足升级要求，需要候选配置",
                status="needs_input",
                missing=["upgrade"],
                recommendation="unknown",
            )
        c = await self.revise(c, {"instruction": instruction, "baseline": old}, upgrade=True)
        return await self.build_candidate(c, None, old)
