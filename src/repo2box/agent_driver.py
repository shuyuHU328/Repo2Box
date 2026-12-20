"""Validate each model turn before applying any proposal."""

import asyncio
import os
import re
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from pathlib import Path, PurePosixPath
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from .agent_api import SUBMISSIONS, Agent, AgentTurn, Session, conversation_key
from .artifacts import Store
from .discovery import analysis_copy, redact_probe_text
from .execution import remaining
from .models import Gap, NeedsInput
from .runtime import Box, CommandResult, ImageRef

T = TypeVar("T")
OpenExploration = Callable[[AsyncExitStack, str], Awaitable[tuple[Box, ImageRef]]]


def exploration_images() -> list[str]:
    """Only the operator can extend the set of images available before submission."""
    raw = os.getenv(
        "REPO2BOX_EXPLORATION_IMAGES",
        "ubuntu:24.04,debian:bookworm,python:3.12,node:22,golang:1.23,"
        "maven:3.9-eclipse-temurin-21,rust:1",
    )
    images = list(dict.fromkeys(s.strip() for s in raw.split(",") if s.strip()))
    if any(
        not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9._:/-]*(?::\w[\w.-]{0,127}|@sha256:[0-9a-f]{64})",
            image,
            re.ASCII,
        )
        for image in images
    ):
        raise ValueError("REPO2BOX_EXPLORATION_IMAGES requires tagged images or sha256 digests")
    return images


class Driver:
    def __init__(
        self,
        agent: Agent | None,
        source: Path,
        stack: AsyncExitStack,
        store: Store,
        deadline: float,
        evidence: dict,
    ):
        self.agent = agent
        self.source = source
        self.stack = stack
        self.store = store
        self.deadline = deadline
        self.evidence = evidence
        self.session: Session | None = None
        self._initialized: set[str] = set()
        self.probes = 0
        self.explorations = 0

    def _tool_error(self, exc: Exception) -> str:
        # SDK exceptions can include transport details unrelated to the project.
        if isinstance(exc, (RuntimeError, ValueError, OSError)):
            return redact_probe_text(self.store.mask(str(exc)))[:1024]
        return type(exc).__name__

    async def _probe(self, box: Box, phase: str, args: dict) -> dict:
        relative = args.get("working_directory", ".")
        command = args.get("command")
        if (
            args.keys() - {"command", "working_directory"}
            or not isinstance(relative, str)
            or PurePosixPath(relative).is_absolute()
            or ".." in PurePosixPath(relative).parts
            or not isinstance(command, str)
            or not command.strip()
        ):
            raise ValueError("Invalid probe")
        cwd = str(PurePosixPath("/workspace") / relative)
        self.probes += 1
        path = f"logs/probe-{self.probes:04}.json"
        with self.store.span("probe", mode=phase) as event:
            start = time.monotonic()
            try:
                output = await box.probe(command, cwd=cwd, timeout=remaining(self.deadline))
            except TimeoutError:
                raise
            except Exception as exc:  # noqa: BLE001 - never return raw adapter errors via MCP
                output = CommandResult(exit_code=None, error=self._tool_error(exc))
            seconds = round(time.monotonic() - start, 4)
            metadata = {
                "phase": phase,
                "command": redact_probe_text(command),
                "cwd": cwd,
                "seconds": seconds,
                "exit_code": output.exit_code,
            }
            if phase == "plan":
                metadata["exploration"] = self.explorations
            safe = self.store.log_output(path, metadata, output)
            if output.exit_code != 0 or output.error:
                event["status"] = "failed"
            event.update(log_path=path, exit_code=output.exit_code)
            return {
                **self.store.excerpt(safe, self.store.limits.probe_chars),
                "seconds": seconds,
                "exit_code": output.exit_code,
            }

    async def ask(
        self,
        phase: str,
        schema: type[BaseModel],
        validate: Callable[..., T],
        context: dict,
        box: Box | None = None,
        *,
        open_exploration: OpenExploration | None = None,
    ) -> T:
        if not self.agent:
            raise NeedsInput(f"需要人工补充 {phase} 或启用 OpenCode", [phase])
        if self.session is None:
            with self.store.span("agent.start"):
                dest = self.source.parent / "analysis"
                await asyncio.to_thread(analysis_copy, self.source, dest)
                self.session = await self.stack.enter_async_context(self.agent.open(dest))

        accepted: list[T | Gap] = []
        closed = False
        lock = asyncio.Lock()
        images = exploration_images() if phase == "plan" and open_exploration else []
        exploration = AsyncExitStack()  # The caller owns any borrowed repair box.
        can_probe = bool(images) or (phase == "repair" and box is not None)
        cleanup_error = None

        async def release():
            nonlocal cleanup_error
            try:
                await exploration.aclose()
            except Exception as exc:  # noqa: BLE001 - MCP may consume a tool exception
                cleanup_error = f"Exploration cleanup failed: {self._tool_error(exc)}"
                raise RuntimeError(cleanup_error) from None

        async def submit(name: str, args: dict) -> dict:
            nonlocal box
            async with lock:
                if closed or accepted or cleanup_error:
                    raise ValueError("Turn already closed")
                remaining(self.deadline)
                if not isinstance(args, dict) or self.store.clean(args) != args:
                    raise ValueError("Invalid or sensitive submission")
                if name == "create_exploration_sandbox" and images and open_exploration:
                    image, reason = args.get("image"), args.get("reason")
                    if (
                        args.keys() != {"image", "reason"}
                        or image not in images
                        or not isinstance(reason, str)
                        or not reason.strip()
                    ):
                        raise ValueError(
                            "Choose an image from exploration_images and give a reason"
                        )
                    box = None
                    await release()
                    self.explorations += 1
                    path = f"logs/exploration-{self.explorations:04}.json"
                    log = {"phase": phase, "image": image, "reason": redact_probe_text(reason)}
                    try:
                        async with asyncio.timeout(remaining(self.deadline)):
                            box, ref = await open_exploration(exploration, image)
                    except Exception as exc:
                        await release()
                        error = self._tool_error(exc)
                        self.store.save(path, {**log, "ready": False, "error": error})
                        if isinstance(exc, TimeoutError):
                            raise
                        raise ValueError(f"Exploration unavailable: {error}") from None
                    self.store.save(path, {**log, "ready": True, "resolved": ref})
                    return {"image": image, "ready": True}
                if name == "run_probe_command" and can_probe:
                    if box is None:
                        raise ValueError("Create an exploration sandbox first")
                    return await self._probe(box, phase, args)
                try:
                    if name == "report_needs_input":
                        accepted.append(Gap.model_validate(args))
                    elif name == SUBMISSIONS[phase]:
                        result = validate(schema.model_validate(args))
                        accepted.append(result)
                    else:
                        raise ValueError("Tool unavailable for this phase")
                except ValidationError as exc:
                    raise ValueError(
                        str(exc.errors(include_input=False, include_context=False))
                    ) from None
                except (ValueError, OSError, TypeError) as exc:
                    raise ValueError(self.store.mask(str(exc))[:1024]) from None
                return {"accepted": True}

        body = {
            "phase": phase,
            "schema": schema.model_json_schema(),
            "needs_input_schema": Gap.model_json_schema(),
            **self.store.clean(context),
        }
        if phase == "plan":
            body["exploration_images"] = self.store.clean(images)
        # An existing configuration may send us straight to repair or upgrade.
        key = conversation_key(phase)
        if key not in self._initialized:
            body["repository"] = self.store.clean(self.evidence)
        try:
            with self.store.span(f"agent.{phase}") as event:
                await self.session.turn(AgentTurn(phase, body, can_probe, submit))
                self._initialized.add(key)
                if not accepted or cleanup_error:
                    event["status"] = "failed"
                elif isinstance(accepted[0], Gap):
                    event["status"] = "needs_input"
        finally:
            closed = True
            async with lock:
                await release()
        if cleanup_error:
            raise RuntimeError(cleanup_error)
        if not accepted:
            raise RuntimeError("OpenCode ended without a validated tool submission")
        value = accepted[0]
        if isinstance(value, Gap):
            raise NeedsInput(value.reason, value.missing)
        return value
