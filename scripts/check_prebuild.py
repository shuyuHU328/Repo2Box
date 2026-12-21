"""Live integration check for a Linux Docker host running OpenSandbox.

Run with the project's virtualenv: python scripts/check_prebuild.py --image python:3.12
The selected image must already be local and include sh, tar and basic Unix utilities.
No model, registry credentials, source repositories or package downloads are needed.
"""

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

from opensandbox.config import ConnectionConfig
from opensandbox.manager import SandboxManager
from opensandbox.models.execd import RunCommandOpts
from opensandbox.sandbox import Sandbox

from repo2box import Baseline, Engine, provision_workspace
from repo2box.settings import load_runtime

LABEL = "org.repo2box.prebuild-check"
TOOL = "/opt/repo2box-check"
INSTALL = (
    f"mkdir {TOOL}; cp add.sh {TOOL}/add; chmod 755 {TOOL}/add; "
    f"cat /proc/sys/kernel/random/uuid >> {TOOL}/installations"
)
INITIALIZE = "test ! -e .instance && cat /proc/sys/kernel/random/uuid > .instance"
DOCTOR = (
    'set -eu; test -s .instance; test "$(cat .instance)" = "$(cat .ready)"; '
    f"{TOOL}/add 19 23; cat {TOOL}/installations .instance"
)


def docker(*args: str) -> str:
    allowed = {
        "PATH",
        "HOME",
        "XDG_RUNTIME_DIR",
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "DOCKER_CONFIG",
        "DOCKER_CERT_PATH",
        "DOCKER_TLS_VERIFY",
    }
    return subprocess.check_output(
        ["docker", *args],
        env={k: os.environ[k] for k in allowed if k in os.environ},
        text=True,
        timeout=20,
    ).strip()


def project(root: Path, image: str, nonce: str) -> None:
    folder = root / ".devcontainer"
    folder.mkdir(parents=True)
    # Invalidate COPY even on a warm builder so this test actually exercises RUN.
    (folder / "add.sh").write_text(f'#!/bin/sh\n# {nonce}\nset -eu\necho "$(($1 + $2))"\n')
    (folder / "Dockerfile").write_text(f"""FROM {image}
USER 0
LABEL {LABEL}="{nonce}"
""")
    config = {
        "build": {"dockerfile": "Dockerfile", "context": "."},
        "postCreateCommand": f"(cd .devcontainer && {INSTALL}) && {INITIALIZE}",
        "postStartCommand": "cp .instance .ready",
        "customizations": {
            "repo2box": {
                "doctor": [{"run": DOCTOR}],
                "verify": [{"run": f"touch .verified && {TOOL}/add 40 2", "expect_stdout": "42"}],
            }
        },
    }
    (folder / "devcontainer.json").write_text(json.dumps(config))
    for args in (["init", "-q"], ["add", ".devcontainer"], ["commit", "-qm", "fixture"]):
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Repo2Box",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "core.hooksPath=/dev/null",
                *args,
            ],
            cwd=root,
            check=True,
            timeout=15,
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(root),
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        )


def cleanup_image(nonce: str) -> None:
    # A failed build can leave a Docker image even if Engine returned no ImageRef.
    tags = docker(
        "image", "ls", "--filter", f"label={LABEL}={nonce}", "--format", "{{.Repository}}:{{.Tag}}"
    )
    for tag in tags.splitlines():
        if not re.fullmatch(r"repo2box:[a-f0-9]{32}", tag):
            continue
        for attempt in range(5):
            marker = docker(
                "image", "inspect", "--format", '{{index .Config.Labels "' + LABEL + '"}}', tag
            )
            if marker != nonce:
                raise RuntimeError("测试镜像标签已变化，停止清理")
            try:
                docker("image", "rm", "--no-prune", tag)
                break
            except subprocess.CalledProcessError:
                if attempt == 4:
                    raise
                time.sleep(1)  # A just-released sandbox may still be stopping.


def check_containers(image_id: str) -> None:
    for _ in range(10):
        ids = docker("ps", "--filter", f"ancestor={image_id}", "--quiet").splitlines()
        if len(ids) == 2:
            break
        time.sleep(0.5)  # Trial and rebuild containers may still be stopping.
    if len(ids) != 2 or any(
        docker("container", "inspect", "--format", "{{.Image}}", cid) != image_id for cid in ids
    ):
        raise RuntimeError("两个运行中的工作区未使用同一已验证镜像")


def identity(output: str) -> tuple[UUID, UUID]:
    fields = output.split()
    if len(fields) != 3 or fields[0] != "42":
        raise RuntimeError("工具输出异常，或安装、初始化次数不为一次")
    return UUID(fields[1]), UUID(fields[2])


def connection() -> ConnectionConfig:
    cfg = load_runtime().opensandbox
    return ConnectionConfig(domain=cfg.domain, protocol=cfg.protocol)


async def run(box: Sandbox, command: str) -> str:
    opts = RunCommandOpts(working_directory="/workspace", timeout=timedelta(seconds=15))
    result = await box.commands.run(command, opts=opts)
    if result.error is not None or result.complete is None or result.exit_code != 0:
        raise RuntimeError("工作区内断言失败，请检查工具安装、验收标记和实例隔离")
    return "".join(message.text for message in result.logs.stdout).strip()


class FixtureAgent:
    """Only the model response is simulated. The engine compiles the actual Dockerfile."""

    @asynccontextmanager
    async def open(self, source):
        yield self

    async def turn(self, turn):
        if turn.phase == "summary":
            return
        if turn.phase != "prebuild":
            raise RuntimeError(f"Unexpected phase: {turn.phase}")
        await turn.call(
            "submit_prebuild",
            {
                "reason": "Install the test tool once and initialize a separate instance marker",
                "shared": {
                    "files": ["add.sh"],
                    "run": INSTALL,
                    "post_create": INITIALIZE,
                    "doctor": f"test -x {TOOL}/add",
                },
            },
        )


async def check(root: Path, timeout: int) -> None:
    out = root / "run"
    engine = Engine(agent=FixtureAgent(), prebuild=True, timeout=timeout)
    result = await engine.build(root / "repo", output_dir=out)
    if not result.reusable:
        raise RuntimeError(f"首次构建未通过。{result.summary}")
    base = Baseline(out)
    if base.plan.setup != INITIALIZE or INSTALL not in base.files[".devcontainer/Dockerfile"]:
        raise RuntimeError("安装步骤未迁移到镜像")
    trial = next(out / p for p in result.reports if p.endswith("-trial.json"))
    steps = json.loads(trial.read_text())["steps"]
    install, first = identity(next(s["stdout"] for s in steps if s["phase"] == "doctor"))
    rebuilt, second = identity(next(s.stdout for s in base.report.steps if s.phase == "doctor"))
    if install != rebuilt or first == second:
        raise RuntimeError("试跑与独立重建未复用安装结果，或实例状态重复")
    print(
        f"已验证镜像 {base.image.id}\n安装 ID {install}\n试跑 {first}\n独立重建 {second}",
        flush=True,
    )
    instances = {first, second}
    boxes = {}
    async with AsyncExitStack() as cleanup:
        manager = await SandboxManager.create(connection_config=connection())
        cleanup.push_async_callback(manager.close)
        for owner in ("A", "B"):
            sid = await provision_workspace(
                base, lifetime=timedelta(seconds=timeout + 120), timeout=timeout
            )
            cleanup.push_async_callback(manager.kill_sandbox, sid)
            box = await Sandbox.connect(sid, connection_config=connection())
            cleanup.push_async_callback(box.close)
            output = await run(
                box,
                f"set -eu; test ! -e .verified; test ! -e .owner; echo {owner} > .owner; {DOCTOR}",
            )
            marker, instance = identity(output)
            if marker != install or instance in instances or sid in boxes:
                raise RuntimeError("安装 ID 不一致，或实例未独立初始化")
            instances.add(instance)
            boxes[sid] = (owner, box)
            print(f"工作区 {owner} {sid}  安装 {marker}  实例 {instance}", flush=True)
        for owner, box in boxes.values():
            if await run(box, "cat .owner") != owner:
                raise RuntimeError("工作区状态串写")
        await asyncio.to_thread(check_containers, base.image.id)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="验证预构建工具及独立工作区（需要本机 Docker 和 OpenSandbox）"
    )
    parser.add_argument(
        "--image", "--base-image", default="python:3.12", help="已有的 Linux 基础镜像"
    )
    parser.add_argument("--timeout", default=180, type=int, help="每次构建或启动限时，单位秒")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./:@-]*", args.image) or args.timeout <= 0:
        parser.error("请填写有效的镜像名称和正整数超时")
    if docker("image", "inspect", "--format", "{{.Os}}", args.image) != "linux":
        raise RuntimeError("请指定本机已有的 Linux 镜像")
    nonce = uuid4().hex
    with tempfile.TemporaryDirectory(prefix="repo2box-prebuild-") as folder:
        root = Path(folder)
        project(root / "repo", args.image, nonce)
        try:
            asyncio.run(check(root, args.timeout))
        finally:
            cleanup_image(nonce)
    print("通过。四个实例共用一次安装，两个工作区独立初始化，已回收测试资源。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"预构建检查失败。{exc}", file=sys.stderr)
        sys.exit(1)
