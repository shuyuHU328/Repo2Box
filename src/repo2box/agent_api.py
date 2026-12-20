"""Only validated tool submissions can advance a task."""

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

SUBMISSIONS = {
    "targets": "submit_targets",
    "plan": "submit_plan",
    "repair": "submit_repair_delta",
    "upgrade": "submit_repair_delta",
}


def conversation_key(phase: str) -> str:
    """Target discovery has its own history. Planning, upgrades and repairs share one."""
    return "targets" if phase == "targets" else "build"


@dataclass(frozen=True)
class AgentTurn:
    phase: str
    context: dict
    can_probe: bool
    call: Callable[[str, dict], Awaitable[dict]]


class Session(Protocol):
    async def turn(self, turn: AgentTurn) -> None: ...


class Agent(Protocol):
    def open(self, source: Path) -> AbstractAsyncContextManager[Session]: ...
