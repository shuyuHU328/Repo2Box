"""Move explicitly selected shared installs into an ordinary Dev Container Dockerfile."""

import json
import re
from pathlib import Path, PurePosixPath

from pydantic import Field

from .artifacts import checked
from .discovery import private_path, readable_text, redact_probe_text
from .models import Model, Text
from .planning import CONFIG, GENERATED, Candidate, compile_plan, read_config

RECIPE = GENERATED + "prebuild.Dockerfile"
INSTALL_ROOT = "/opt/repo2box/deps"


class SharedInstall(Model):
    files: list[Text]
    run: Text
    doctor: Text
    post_create: Text | None
    env: dict[str, str] = Field(default_factory=dict)


class PrebuildProposal(Model):
    shared: SharedInstall | None
    reason: Text


def eligible(root: Path, candidate: Candidate) -> bool:
    plan = candidate.plan
    if not plan.setup or any("setup" in item.stages for item in plan.inputs):
        return False
    if redact_probe_text(plan.setup) != plan.setup:
        return False
    recipe = plan.image.dockerfile
    if recipe:
        # Only overlay a Dockerfile the normal planner may already edit.
        return recipe not in candidate.locked and (
            recipe in candidate.files or recipe.startswith(".devcontainer/")
        )
    return RECIPE not in candidate.files and not checked(root, RECIPE).exists()


def _layer(root: Path, context: str, install: SharedInstall) -> str:
    """Only copy named, readable inputs. Never copy a checkout or a live instance."""
    lines = []
    for name in sorted(set(install.files)):
        if not re.fullmatch(r"[\w@+./-]+", name) or name.startswith(("-", "/")):
            raise ValueError("Expected a literal file path within the Docker build context")
        relative = PurePosixPath(context) / name
        if private_path(relative) or name != str(PurePosixPath(name)):
            raise ValueError("Invalid or private prebuild input")
        path = checked(root, str(relative))
        if not path.is_file() or not readable_text(path):
            raise ValueError("Prebuild inputs must be ordinary, non-sensitive text files")
        lines.append("COPY " + json.dumps([name, f"{INSTALL_ROOT}/{name}"], ensure_ascii=False))
    for key, value in install.env.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or not re.fullmatch(
            r"[a-zA-Z0-9_./:+$-]+", value
        ):
            raise ValueError(
                "Only plain environment names and non-secret path values are supported"
            )
        lines.append(f"ENV {key}={value}")
    script = f"set -e\nmkdir -p {INSTALL_ROOT}\ncd {INSTALL_ROOT}\n{install.run}"
    lines.append("RUN " + json.dumps(["/bin/sh", "-c", script], ensure_ascii=False))
    return "\n".join(lines) + "\n"


def promote(root: Path, candidate: Candidate, proposal: PrebuildProposal) -> Candidate:
    install = proposal.shared
    if install is None:
        return candidate
    plan = candidate.plan
    if (
        not eligible(root, candidate)
        or redact_probe_text(install.model_dump_json()) == "[redacted]"
    ):
        raise ValueError("Keep sensitive or instance-specific setup in postCreateCommand")
    if install.post_create and install.post_create.strip() == plan.setup.strip():
        raise ValueError("Remove the promoted installation from post_create")
    config = read_config(candidate.files[CONFIG])
    recipe = plan.image.dockerfile
    if recipe:
        prefix = candidate.files.get(recipe)
        if prefix is None:
            path = checked(root, recipe)
            if not readable_text(path):
                raise ValueError("Cannot extend a binary or sensitive Dockerfile")
            prefix = path.read_text()
    else:
        image = config.pop("image")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./:@-]*", image):
            raise ValueError("Expected a literal base image name")
        recipe = RECIPE
        prefix = f"FROM {image}"
        config["build"] = {"dockerfile": recipe.removeprefix(".devcontainer/"), "context": ".."}
    dockerfile = prefix.rstrip("\n") + "\n" + _layer(root, plan.image.context or ".", install)
    config.pop("postCreateCommand")
    if install.post_create:
        config["postCreateCommand"] = install.post_create
    settings = config.setdefault("customizations", {}).setdefault("repo2box", {})
    settings.setdefault("doctor", []).append({"run": install.doctor})
    files = {
        **candidate.files,
        CONFIG: json.dumps(config, indent=2, ensure_ascii=False) + "\n",
        recipe: dockerfile,
    }
    return compile_plan(
        root,
        plan.repo,
        plan.commit,
        files,
        candidate.targets,
        version=plan.version,
        upgrade=plan.upgrade_spec,
        locked=candidate.locked,
    )
