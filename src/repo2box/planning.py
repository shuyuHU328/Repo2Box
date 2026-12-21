"""Compile the supported Dev Container subset, without running repository code."""

import difflib
import json
import posixpath
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

import rapidjson

from .artifacts import checked, digest
from .models import Check, Delta, Plan, PlanProposal, Settings, UpgradeSpec
from .sandbox.runtime import ImageSpec

CONFIG = ".devcontainer/devcontainer.json"
GENERATED = ".devcontainer/repo2box/"


class MissingBuildPath(ValueError):
    """A valid configuration refers to a path absent from the current snapshot."""

    def __init__(self, field: str, path: str):
        super().__init__(f"Missing {field}: {path}")
        self.path = path


def read_config(text: str) -> dict:
    obj = rapidjson.loads(
        text, parse_mode=rapidjson.PM_COMMENTS | rapidjson.PM_TRAILING_COMMAS, allow_nan=False
    )
    if not isinstance(obj, dict):
        raise ValueError("Dev Container configuration must be an object")  # noqa: TRY004
    return obj


def _path(value: str) -> str:
    if not isinstance(value, str) or not value or value.startswith(("/", "-")) or "$" in value:
        raise ValueError("Expected relative build input")
    name = posixpath.normpath(posixpath.join(".devcontainer", value))
    if ".." in PurePosixPath(name).parts or "\\" in name:
        raise ValueError("Build path leaves project")
    return name


def _string(value, key: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError(f"Expected nonempty string for {key}")
    return value


def _parse(config: dict) -> tuple[ImageSpec, str, Settings]:
    allowed = {
        "name",
        "image",
        "build",
        "workspaceFolder",
        "postCreateCommand",
        "postStartCommand",
        "customizations",
        "$schema",
        "forwardPorts",
        "portsAttributes",
    }
    unsupported = config.keys() - allowed
    if unsupported:
        raise ValueError("Unsupported Dev Container features: " + ", ".join(sorted(unsupported)))
    if ("image" in config) == ("build" in config):
        raise ValueError("Choose exactly one image or Dockerfile")
    if "image" in config:
        image = ImageSpec(image=_string(config["image"], "image"))
    else:
        build = config["build"]
        if not isinstance(build, dict) or set(build) - {"dockerfile", "context"}:
            raise ValueError("Only build.dockerfile and build.context are supported")
        image = ImageSpec(
            dockerfile=_path(build.get("dockerfile")), context=_path(build.get("context", "."))
        )
    cwd = _string(config.get("workspaceFolder", "/workspace"), "workspaceFolder")
    if (
        "$" in cwd
        or "\\" in cwd
        or ".." in PurePosixPath(cwd).parts
        or not PurePosixPath(cwd).is_relative_to("/workspace")
    ):
        raise ValueError("workspaceFolder must be within /workspace")
    for key in ("postCreateCommand", "postStartCommand"):
        if key in config:
            _string(config[key], key)
    custom = config.get("customizations", {})
    if not isinstance(custom, dict):
        raise ValueError("Invalid customizations")  # noqa: TRY004
    settings = Settings.model_validate(custom.get("repo2box", {}))
    if len({i.name for i in settings.inputs}) != len(settings.inputs):
        raise ValueError("Duplicate input declarations")
    return image, str(PurePosixPath(cwd)), settings


def _managed(root: Path, name: str, allowed: set[str]):
    path = checked(root, name)
    if name == CONFIG or name in allowed:
        return
    if not name.startswith(GENERATED) or path.exists():
        raise ValueError(f"Cannot overwrite repository path {name}")


def _protected(
    name: str, targets: list[Check], settings: Settings, upgrade: UpgradeSpec | None
) -> bool:
    rules = [*targets, *settings.doctor, *settings.verify]
    if upgrade:
        rules.extend(upgrade.checks)
    return any(PurePosixPath(name).name in c.run for c in rules)


def source_hash(root: Path, name: str) -> str | None:
    path = checked(root, name)
    return digest(path.read_bytes()) if path.exists() else None


@dataclass(frozen=True)
class Candidate:
    plan: Plan
    files: dict[str, str]
    targets: list[Check]
    locked: frozenset[str]

    def materialize(self, root: Path):
        for name, content in self.files.items():
            dest = checked(root, name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content)

    def diff(self, newer: "Candidate") -> str:
        return "".join(
            line
            for name in sorted(self.files.keys() | newer.files.keys())
            for line in difflib.unified_diff(
                self.files.get(name, "").splitlines(True),
                newer.files.get(name, "").splitlines(True),
                fromfile=f"a/{name}",
                tofile=f"b/{name}",
            )
        )


def from_proposal(proposal: PlanProposal, locked: dict[str, str]) -> dict[str, str]:
    if CONFIG in proposal.files or proposal.files.keys() & locked.keys():
        raise ValueError("Duplicate configuration or protected target script")
    return {
        CONFIG: json.dumps(proposal.config, indent=2, ensure_ascii=False) + "\n",
        **locked,
        **proposal.files,
    }


def compile_plan(
    root: Path,
    repo: str,
    commit: str,
    files: dict[str, str],
    targets: list[Check] | None,
    *,
    version: int = 1,
    upgrade: UpgradeSpec | None = None,
    locked: frozenset[str] = frozenset(),
) -> Candidate:
    files = dict(files)
    if CONFIG not in files:
        files[CONFIG] = checked(root, CONFIG).read_text()
    config = read_config(files[CONFIG])
    image, cwd, settings = _parse(config)
    sub = PurePosixPath(cwd).relative_to("/workspace").as_posix()
    if sub != "." and not checked(root, sub).is_dir():
        raise MissingBuildPath("workspaceFolder", sub)
    if (
        image.context
        and image.context != "."
        and not checked(root, image.context).is_dir()
        and not any(name.startswith(image.context + "/") for name in files)
    ):
        raise MissingBuildPath("Docker build context", image.context)
    if (
        image.dockerfile
        and image.dockerfile not in files
        and not checked(root, image.dockerfile).is_file()
    ):
        raise MissingBuildPath("Dockerfile", image.dockerfile)
    targets = list(settings.verify if targets is None else targets)
    allowed = set()
    original = checked(root, CONFIG)
    if original.is_file():
        try:
            old = read_config(original.read_text())
            original_build = old.get("build")
            if isinstance(original_build, dict):
                old_file = _path(original_build.get("dockerfile"))
                if old_file.startswith(".devcontainer/") and old_file == image.dockerfile:
                    allowed.add(old_file)
        except ValueError:
            pass
    for name in files:
        _managed(root, name, allowed)
        for parent in PurePosixPath(name).parents:
            if str(parent) == ".":
                break
            if str(parent) in files or (root / parent).is_file():
                raise ValueError(f"File cannot be used as a directory: {parent}")
    locked = locked | {
        name for name in files if name != CONFIG and _protected(name, targets, settings, upgrade)
    }
    if not locked.issubset(files):
        raise ValueError("Missing fixed target script")
    plan = Plan(
        repo=repo,
        commit=commit,
        version=version,
        image=image,
        cwd=cwd,
        setup=config.get("postCreateCommand"),
        startup=config.get("postStartCommand"),
        inputs=settings.inputs,
        doctor=settings.doctor,
        target_refs=[f"target-{i}" for i in range(1, len(targets) + 1)],
        file_hashes={name: digest(text.encode()) for name, text in files.items()},
        source_hashes={name: source_hash(root, name) for name in files},
        locked_files=sorted(locked),
        upgrade_spec=upgrade,
    )
    return Candidate(plan, files, targets, frozenset(locked))


def apply_delta(root: Path, previous: Candidate, change: Delta) -> Candidate:
    plan = previous.plan
    if change.base_version != plan.version:
        raise ValueError("Stale base_version")
    for name, expected in plan.source_hashes.items():
        if source_hash(root, name) != expected:
            raise ValueError(f"Source changed since planning: {name}")
    updates = {u.path: u.content for u in change.updates}
    names = set(updates) | set(change.deletes)
    if len(names) != len(change.updates) + len(change.deletes) or names & previous.locked:
        raise ValueError("Duplicate or protected path")
    files = {**previous.files, **updates}
    for name in change.deletes:
        if name not in files or not name.startswith(GENERATED) or checked(root, name).exists():
            raise ValueError("Only generated files may be removed")
        del files[name]
    if files == previous.files:
        raise ValueError("Empty repair")
    newer = compile_plan(
        root,
        plan.repo,
        plan.commit,
        files,
        previous.targets,
        version=plan.version + 1,
        upgrade=plan.upgrade_spec,
        locked=previous.locked,
    )
    new = newer.plan
    old_config, new_config = (read_config(c.files[CONFIG]) for c in (previous, newer))
    old_checks = _parse(old_config)[2].verify
    if any(c not in _parse(new_config)[2].verify for c in old_checks):
        raise ValueError("Cannot change verification commands")
    if plan.cwd != new.cwd or any(c not in new.doctor for c in plan.doctor):
        raise ValueError("Cannot relax diagnostics or change working directory")
    if (plan.setup and not new.setup) or (plan.startup and not new.startup):
        raise ValueError("Cannot remove required lifecycle steps")
    if plan.inputs != new.inputs:
        raise ValueError("Changing input authorizations requires a new task")
    return newer


def with_upgrade(candidate: Candidate, spec: UpgradeSpec) -> Candidate:
    targets = list(candidate.targets)
    for target in spec.extra_targets:
        if target not in targets:
            targets.append(target)
    locked = candidate.locked | {
        name
        for name in candidate.files
        if name != CONFIG and _protected(name, targets, Settings(), spec)
    }
    return replace(
        candidate,
        locked=locked,
        plan=candidate.plan.model_copy(
            update={
                "upgrade_spec": spec,
                "locked_files": sorted(locked),
                "target_refs": [f"target-{i}" for i in range(1, len(targets) + 1)],
            }
        ),
        targets=targets,
    )
