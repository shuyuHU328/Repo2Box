"""Single-host Buildx and OpenSandbox adapters. No project commands run on the host."""

import asyncio
import math
import os
import re
import signal
import tarfile
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from datetime import timedelta
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO
from uuid import uuid4

from ..settings import load_runtime
from .runtime import CommandResult, ImageRef, ImageSpec

# Runtime instances can be shared between tasks. Capture only build/pull output
# for the current prepare call, never Docker inspect or OpenCode service data.
_image_log: ContextVar[list[CommandResult] | None] = ContextVar("image_log", default=None)


@contextmanager
def image_output():
    records = []
    token = _image_log.set(records)
    try:
        yield records
    finally:
        _image_log.reset(token)


_INFRA_ERROR = re.compile(
    r"timed? ?out|deadline exceeded|context canceled|no space left|connection refused",
    re.IGNORECASE,
)


class CandidateError(RuntimeError):
    """The candidate image or its build instructions need to change."""


def _candidate_failure(args: tuple[str, ...], detail: str) -> bool:
    # Docker uses the same exit code for daemon, registry and Dockerfile failures.
    # Only recognized configuration errors should consume a repair attempt.
    build = args[:2] == ("buildx", "build")
    if not build and args[0] != "pull":
        return False
    if _INFRA_ERROR.search(detail):
        return False
    if re.search(
        r"manifest unknown|manifest for .+ not found|no matching manifest|invalid reference format"
        r"|failed to resolve (?:reference|source metadata for) .+: not found",
        detail,
        re.IGNORECASE,
    ):
        return True
    return build and bool(
        re.search(
            r"dockerfile parse error|unknown instruction|failed to calculate checksum.+not found"
            r"|did not complete successfully: exit code:|(?:COPY|ADD) failed:",
            detail,
            re.IGNORECASE,
        )
    )


def _sdk():
    try:
        from opensandbox.config import ConnectionConfig
        from opensandbox.models.execd import RunCommandOpts
        from opensandbox.sandbox import Sandbox
    except ImportError as exc:
        raise RuntimeError("OpenSandbox Python SDK is required to create sandboxes") from exc
    return Sandbox, ConnectionConfig, RunCommandOpts


async def _docker(*args: str) -> str:
    # Do not pass CLI input secrets or model credentials to the Docker CLI or plugins.
    allowed = {
        "PATH",
        "HOME",
        "XDG_RUNTIME_DIR",
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "DOCKER_CONFIG",
        "DOCKER_CERT_PATH",
        "DOCKER_TLS_VERIFY",
        "BUILDX_BUILDER",
    }
    process = await asyncio.create_subprocess_exec(
        "docker",
        *args,
        env={key: os.environ[key] for key in allowed if key in os.environ},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = await process.communicate()
    except asyncio.CancelledError:
        # Buildx may leave child processes holding the CLI's output pipes.
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.communicate()
        raise
    text = stdout.decode(errors="replace")
    detail = stderr.decode(errors="replace")
    records = _image_log.get()
    if records is not None and (args[:2] == ("buildx", "build") or args[0] == "pull"):
        records.append(CommandResult(exit_code=process.returncode, stdout=text, stderr=detail))
    if process.returncode:
        error = CandidateError if _candidate_failure(args, detail[-4096:]) else RuntimeError
        raise error(f"docker {args[0]} failed ({process.returncode}): {detail.strip()}")
    return text.strip()


async def _inspect(name: str) -> ImageRef:
    if not name or name.startswith("-") or any(c.isspace() for c in name):
        raise ValueError("Invalid Docker image name")
    info = await _docker("image", "inspect", "--format", "{{.Id}} {{.Os}}/{{.Architecture}}", name)
    image_id, _, platform = info.partition(" ")
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id) or not platform.startswith("linux/"):
        raise RuntimeError("Docker did not return a Linux image identity")
    return ImageRef(name=name, id=image_id, platform=platform)


async def _check_pin(image: ImageRef) -> ImageRef:
    current = await _inspect(image.name)
    if (current.id, current.platform) != (image.id, image.platform):
        raise RuntimeError(f"Image identity changed for {image.name}")
    return current


async def verify_image(image: ImageRef) -> ImageRef:
    """Check a local release without pulling, rebuilding or starting a container."""
    async with asyncio.timeout(10):
        return await _check_pin(image)


def _archive(root: Path, stream: BinaryIO) -> None:
    """Package the fixed snapshot with its approved overlays, retaining executable bits."""
    root = root.resolve(strict=True)

    def check(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
        path = PurePosixPath(member.name)
        if {".git", ".repo2box"}.intersection(path.parts):
            return None
        if not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
            raise ValueError(f"Unsupported workspace entry: {path}")
        if member.issym() or member.islnk():
            target = Path(member.linkname)
            destination = path.parent / target if member.issym() else target
            if (
                target.is_absolute()
                or ".." in Path(os.path.normpath(destination)).parts
                or not (root / destination).resolve().is_relative_to(root)
            ):
                raise ValueError(f"Link escapes workspace: {path}")
        member.uid = member.gid = 0
        member.uname = member.gname = ""
        member.mode &= 0o777
        return member

    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        for entry in sorted(root.iterdir()):
            archive.add(entry, arcname=entry.name, filter=check)
    stream.seek(0)


def _result(execution: Any) -> CommandResult:
    # Completed streams and nonzero exits carry different SDK terminal events.
    error = execution.error
    code = execution.exit_code
    if error is not None:
        message = f"{error.name}: {error.value}"
    elif execution.complete is None or code is None:
        message = "Incomplete OpenSandbox command result"
        code = None
    else:
        message = None
    return CommandResult(
        exit_code=code,
        stdout="".join(m.text for m in execution.logs.stdout),
        stderr="".join(m.text for m in execution.logs.stderr),
        error=message,
    )


class _Box:
    def __init__(self, sandbox: Any, opts: Any) -> None:
        self.sandbox = sandbox
        self._opts = opts
        self._session: str | None = None
        self._received_inputs = False
        self._lock = asyncio.Lock()

    @property
    def id(self) -> str:
        return self.sandbox.id

    @staticmethod
    def _check(cwd: str, timeout: float) -> None:
        path = PurePosixPath(cwd)
        if ".." in path.parts or not path.is_relative_to("/workspace"):
            raise ValueError("Command working directory outside /workspace")
        if not math.isfinite(timeout) or timeout <= 0:
            raise TimeoutError("No time left for sandbox command")

    async def run(
        self, command: str, *, cwd: str, env: dict[str, str], timeout: float
    ) -> CommandResult:
        self._check(cwd, timeout)
        async with asyncio.timeout(timeout), self._lock:
            if env and self._session is not None:
                raise RuntimeError("Cannot inject inputs into a sandbox opened for exploration")
            self._received_inputs |= bool(env)
            options = self._opts(
                working_directory=cwd, envs=env, timeout=timedelta(seconds=timeout)
            )
            return _result(await self.sandbox.commands.run(command, opts=options))

    async def probe(self, command: str, *, cwd: str, timeout: float) -> CommandResult:
        self._check(cwd, timeout)
        async with asyncio.timeout(timeout), self._lock:
            if self._received_inputs:
                raise RuntimeError("Cannot explore a sandbox which received inputs")
            commands = self.sandbox.commands
            if self._session is None:
                self._session = await commands.create_session(working_directory=cwd)
            return _result(
                await commands.run_in_session(
                    self._session,
                    command,
                    working_directory=cwd,
                    timeout=timedelta(seconds=timeout),
                )
            )

    async def stage(self, root: Path, timeout: float) -> None:
        # Fail closed on a nonempty workspace, even if it contains only dotfiles.
        path = f"/tmp/repo2box-{uuid4().hex}.tar.gz"
        with tempfile.TemporaryFile() as stream:
            await asyncio.to_thread(_archive, root, stream)
            await self.sandbox.files.write_file(path, stream, mode=600)
        command = f"""set -eu
test ! -L /workspace || {{ echo 'Unexpected /workspace symlink' >&2; exit 1; }}
mkdir -p /workspace
test -w /workspace || {{ echo 'Expected writable /workspace' >&2; exit 1; }}
for f in /workspace/* /workspace/.[!.]* /workspace/..?*; do
    if test -e "$f" || test -L "$f"; then
        echo 'Expected empty /workspace' >&2
        exit 1
    fi
done
tar -xzf {path} -C /workspace
rm -f {path}"""
        options = self._opts(working_directory="/", timeout=timedelta(seconds=timeout))
        result = _result(await self.sandbox.commands.run(command, opts=options))
        if result.exit_code != 0 or result.error:
            detail = result.stderr or result.error or f"exit code {result.exit_code}"
            # A missing terminal event, transport failure or timeout is not an image defect.
            repairable = result.exit_code in {1, 2, 126, 127} and not _INFRA_ERROR.search(detail)
            error = CandidateError if repairable else RuntimeError
            raise error(f"Workspace staging failed: {detail}")

    async def destroy(self) -> None:
        try:
            if self._session is not None:
                await self.sandbox.commands.delete_session(self._session)
        finally:
            await self.sandbox.destroy()


class OpenSandboxRuntime:
    """OpenSandbox Server and the CLI must use the same local Docker Engine."""

    def __init__(
        self, *, domain: str | None = None, api_key: str | None = None, protocol: str | None = None
    ) -> None:
        if domain is None or protocol is None:
            defaults = load_runtime().opensandbox
            domain = defaults.domain if domain is None else domain
            protocol = defaults.protocol if protocol is None else protocol
        self._domain = domain
        self._protocol = protocol
        self._api_key = api_key if api_key is not None else os.getenv("OPEN_SANDBOX_API_KEY")

    async def prepare(
        self, spec: ImageSpec, root: Path, *, pinned: ImageRef | None = None
    ) -> ImageRef:
        if pinned is not None:
            return await _check_pin(pinned)
        if spec.image:
            try:
                return await _inspect(spec.image)
            except RuntimeError as exc:
                if "no such image" not in str(exc).lower():
                    raise
            await _docker("pull", spec.image)
            return await _inspect(spec.image)
        if not spec.dockerfile:
            raise ValueError("Expected an image or Dockerfile")
        root = root.resolve(strict=True)
        dockerfile = (root / spec.dockerfile).resolve(strict=True)
        context = (root / (spec.context or ".")).resolve(strict=True)
        if not dockerfile.is_relative_to(root) or not context.is_relative_to(root):
            raise ValueError("Build inputs must stay inside the fixed snapshot")
        if not dockerfile.is_file() or not context.is_dir():
            raise ValueError("Invalid Dockerfile or build context")
        name = f"repo2box:{uuid4().hex}"
        await _docker(
            "buildx", "build", "--load", "--tag", name, "--file", str(dockerfile), str(context)
        )
        return await _inspect(name)

    @asynccontextmanager
    async def open(
        self, image: ImageRef, root: Path, *, timeout: float, keep_for: timedelta | None = None
    ) -> AsyncIterator[_Box]:
        """Destroy by default. A workspace is handed off only after a clean context exit."""
        if not math.isfinite(timeout) or timeout <= 0:
            raise TimeoutError("No time left for sandbox")
        if keep_for is not None and keep_for <= timedelta(0):
            raise ValueError("Workspace lifetime must be positive")
        sandbox_type, config_type, opts = _sdk()
        duration = timedelta(seconds=timeout)
        # Server 1.3.1 requires a lifetime of at least 60 seconds. Only the
        # expiry fallback gets this floor; it must not extend the task budget.
        lifetime = timedelta(seconds=max(60, math.ceil(timeout)))
        config = config_type(
            domain=self._domain,
            api_key=self._api_key,
            protocol=self._protocol,
            request_timeout=duration,
        )
        box = None
        try:
            async with asyncio.timeout(timeout):
                await _check_pin(image)
                # Address by ID so a concurrent retag cannot substitute another image.
                instance = await sandbox_type.create(
                    image.id, timeout=lifetime, ready_timeout=duration, connection_config=config
                )
                box = _Box(instance, opts)
                await box.stage(root, timeout)
            # Creation and cleanup may run in different MCP tasks. Keep the
            # task-local timer scoped to setup; each command uses the same deadline.
            yield box
            if keep_for is not None:
                await instance.renew(keep_for)
                await instance.close()
                box = None  # The caller now owns the running sandbox.
        finally:
            if box is not None:
                await box.destroy()
