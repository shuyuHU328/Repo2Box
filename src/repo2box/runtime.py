"""Boundary for real and in-memory sandbox providers."""

from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field


class ImageSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    image: str | None = None
    dockerfile: str | None = None
    context: str | None = None


class ImageRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str = Field(min_length=1)
    id: str = Field(min_length=1)
    platform: str = Field(min_length=1)


class CommandResult(BaseModel):
    exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    error: str | None = None


class Box(Protocol):
    async def run(
        self, command: str, *, cwd: str, env: dict[str, str], timeout: float
    ) -> CommandResult: ...

    async def probe(self, command: str, *, cwd: str, timeout: float) -> CommandResult: ...


class Runtime(Protocol):
    async def prepare(
        self, spec: ImageSpec, root: Path, *, pinned: ImageRef | None = None
    ) -> ImageRef: ...

    def open(
        self, image: ImageRef, root: Path, *, timeout: float
    ) -> AbstractAsyncContextManager[Box]: ...
