"""Operator settings. Never discover overrides in a target repository."""

import os
import re
import tomllib
from collections.abc import Iterator
from importlib.resources import files
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator


class ConfigError(ValueError):
    """An operator-supplied configuration could not be read or validated."""


def user_dir() -> Path:
    return Path.home() / ".config" / "repo2box"


def _defaults():
    return files(__package__).joinpath("config")


def toml_layers(name: str, env: str | None = None) -> Iterator[tuple[str, dict]]:
    """Yield each layer separately so schema-specific errors retain their source."""
    paths = [_defaults().joinpath(*name.split("/"))]
    local = user_dir() / name
    if local.exists():
        paths.append(local)
    if env and (override := os.getenv(env)):
        paths.append(Path(override).expanduser())
    for source in paths:
        try:
            data = tomllib.loads(source.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConfigError(f"Cannot read {source}: {exc}") from exc
        yield str(source), data


def load_toml(name: str, env: str | None = None) -> dict:
    """Override individual settings inside a section. Lists replace the entire list."""
    merged = {}
    for source, data in toml_layers(name, env):
        for key, value in data.items():
            if key in merged and isinstance(merged[key], dict):
                if not isinstance(value, dict):
                    raise ConfigError(f"Expected [{key}] in {source}")
                merged[key].update(value)
            else:
                merged[key] = value
    return merged


def read_prompt(name: str) -> str:
    if not re.fullmatch(r"[a-z_]+\.md", name):
        raise ConfigError("Invalid prompt filename")
    local = user_dir() / "prompt" / name
    source = local if local.exists() else _defaults().joinpath("prompt", name)
    try:
        return source.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        raise ConfigError(f"Cannot read {source}: {exc}") from exc


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


class _Engine(_Section):
    timeout_seconds: float = Field(gt=0)
    max_repairs: int = Field(ge=0)
    summary_timeout_seconds: float = Field(ge=0)


class _OpenCode(_Section):
    image: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:/@-]*$")


class _OpenSandbox(_Section):
    domain: str = Field(pattern=r"^[^\s/@?#]+$")
    protocol: Literal["http", "https"]


class _Exploration(_Section):
    images: list[str]

    @field_validator("images")
    @classmethod
    def require_tag_or_digest(cls, images: list[str]) -> list[str]:
        for image in images:
            if not re.fullmatch(
                r"[a-zA-Z0-9][a-zA-Z0-9._:/-]*(?::\w[\w.-]{0,127}|@sha256:[0-9a-f]{64})",
                image,
                re.ASCII,
            ):
                raise ValueError("Expected tagged images or sha256 digests")
        return list(dict.fromkeys(images))


class RuntimeSettings(_Section):
    engine: _Engine
    opencode: _OpenCode
    opensandbox: _OpenSandbox
    exploration: _Exploration


def load_runtime(*, timeout: float | None = None) -> RuntimeSettings:
    data = load_toml("runtime.toml", "REPO2BOX_RUNTIME_CONFIG")
    if timeout is not None:
        data["engine"]["timeout_seconds"] = timeout
    elif "REPO2BOX_TIMEOUT_SECONDS" in os.environ:
        try:
            data["engine"]["timeout_seconds"] = float(os.environ["REPO2BOX_TIMEOUT_SECONDS"])
        except ValueError:
            raise ConfigError("Invalid REPO2BOX_TIMEOUT_SECONDS") from None
    for env, section, field, parse in (
        ("REPO2BOX_MAX_REPAIRS", "engine", "max_repairs", int),
        ("REPO2BOX_OPENCODE_IMAGE", "opencode", "image", str),
        ("OPEN_SANDBOX_DOMAIN", "opensandbox", "domain", str),
        ("OPEN_SANDBOX_PROTOCOL", "opensandbox", "protocol", str),
    ):
        if env in os.environ:
            try:
                data[section][field] = parse(os.environ[env])
            except ValueError:
                raise ConfigError(f"Invalid {env}") from None
    if (raw := os.getenv("REPO2BOX_EXPLORATION_IMAGES")) is not None:
        data["exploration"]["images"] = [s.strip() for s in raw.split(",") if s.strip()]
    try:
        return RuntimeSettings.model_validate(data)
    except ValidationError as exc:
        problem = exc.errors(include_input=False, include_context=False)[0]
        key = ".".join(map(str, problem["loc"]))
        raise ConfigError(f"runtime.toml / environment: {key}: {problem['msg']}") from None
