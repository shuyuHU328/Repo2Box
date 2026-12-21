"""Only validated tool submissions can advance a task."""

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

SUBMISSIONS = {
    "targets": "submit_targets",
    "plan": "submit_plan",
    "prebuild": "submit_prebuild",
    "repair": "submit_repair_delta",
    "upgrade": "submit_repair_delta",
    "summary": "submit_summary",
}


def conversation_key(phase: str) -> str:
    """Keep discovery and reporting separate from the shared planning and repair history."""
    return phase if phase in {"targets", "summary"} else "build"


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
