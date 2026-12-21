"""Start a persistent OpenSandbox workspace from independently verified artifacts."""

import asyncio
import time
from contextlib import AsyncExitStack
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from .artifacts import Baseline, Store
from .execution import execute, remaining, validate_inputs
from .log_limits import load_limits
from .maintenance import restore
from .repository import GitCredentials, checkout
from .sandbox import OpenSandboxRuntime
from .settings import load_runtime


async def provision_workspace(
    base: Baseline,
    *,
    lifetime: timedelta,
    timeout: float | None = None,
    git_credentials: GitCredentials | None = None,
) -> str:
    """Return a live sandbox ID. The caller owns renewal and release after success.

    The startup budget includes checkout and health checks. The requested lifetime
    starts at handoff. No model is invoked, and verification targets are not replayed.
    """
    validate_inputs(base.plan, {}, include_verify=False)
    settings = load_runtime(timeout=timeout)
    budget = settings.engine.timeout_seconds
    deadline = time.monotonic() + budget
    runtime = OpenSandboxRuntime(
        domain=settings.opensandbox.domain, protocol=settings.opensandbox.protocol
    )
    # Unwind the checkout and temporary logs before handing off a running sandbox.
    async with asyncio.timeout(budget), AsyncExitStack() as stack:
        async with checkout(
            base.plan.repo, base.plan.commit, git_credentials=git_credentials
        ) as source:
            if source.repo != base.plan.repo or source.commit != base.plan.commit:
                raise ValueError("Repository or commit differs from the verified baseline")
            candidate = restore(source.root, base, source.commit)
            candidate.materialize(source.root)
            box = await stack.enter_async_context(
                runtime.open(
                    base.image, source.root, timeout=remaining(deadline), keep_for=lifetime
                )
            )
        with TemporaryDirectory(prefix="repo2box-workspace-") as scratch:
            report = await execute(
                box,
                candidate,
                base.image,
                "workspace",
                {},
                deadline,
                Store(Path(scratch), {}, load_limits()),
                lambda _: None,
            )
        if not all(step.passed for step in report.steps) or report.versions != base.report.versions:
            raise ValueError("Workspace health or component versions differ from the baseline")
        return box.id
