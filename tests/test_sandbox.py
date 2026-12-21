"""Offline adapter checks. The SDK's models are real, its client and Docker are fakes."""

import asyncio
import io
import signal
import tarfile
from datetime import timedelta
from pathlib import PurePosixPath
from unittest.mock import AsyncMock, Mock

import pytest
from opensandbox.models.execd import Execution, ExecutionComplete, ExecutionError, OutputMessage
from opensandbox.sandbox import Sandbox

from repo2box.sandbox import OpenSandboxRuntime
from repo2box.sandbox import opensandbox as sandbox
from repo2box.sandbox.runtime import ImageRef, ImageSpec

IMAGE = ImageRef(name="repo2box:test", id="sha256:" + "a" * 64, platform="linux/amd64")
INSPECTED = f"{IMAGE.id} {IMAGE.platform}"
OK = Execution(complete=ExecutionComplete(timestamp=1, execution_time_in_millis=1), exit_code=0)
FAILED = Execution(
    error=ExecutionError(name="CommandExecError", value="nonzero", timestamp=1, exit_code=2),
    exit_code=2,
)


@pytest.fixture
def docker(monkeypatch):
    cli = AsyncMock(return_value=INSPECTED)
    monkeypatch.setattr(sandbox, "_docker", cli)
    return cli


@pytest.fixture
def remote(monkeypatch, docker):
    instance = AsyncMock()
    instance.commands.run.return_value = OK
    instance.commands.create_session.return_value = "probe"
    instance.commands.run_in_session.return_value = OK
    monkeypatch.setattr(Sandbox, "create", AsyncMock(return_value=instance))
    return instance


def test_connection_settings_resolve_per_field(tmp_path, remote, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("REPO2BOX_RUNTIME_CONFIG", raising=False)
    monkeypatch.delenv("OPEN_SANDBOX_DOMAIN", raising=False)
    monkeypatch.delenv("OPEN_SANDBOX_PROTOCOL", raising=False)
    monkeypatch.setenv("OPEN_SANDBOX_API_KEY", "env-key")
    config = tmp_path / ".config" / "repo2box" / "runtime.toml"
    config.parent.mkdir(parents=True)
    config.write_text('[opensandbox]\ndomain = "file.example:8443"\nprotocol = "https"\n')
    repo = tmp_path / "repo"
    repo.mkdir()

    async def connection(**kwargs):
        async with OpenSandboxRuntime(**kwargs).open(IMAGE, repo, timeout=10):
            settings = Sandbox.create.await_args.kwargs["connection_config"]
            return settings.domain, settings.protocol, settings.api_key

    assert asyncio.run(connection()) == ("file.example:8443", "https", "env-key")
    monkeypatch.setenv("OPEN_SANDBOX_DOMAIN", "env.example:8080")
    assert asyncio.run(connection()) == ("env.example:8080", "https", "env-key")
    monkeypatch.setenv("OPEN_SANDBOX_PROTOCOL", "http")
    assert asyncio.run(connection(domain="sdk.example:8080")) == (
        "sdk.example:8080",
        "http",
        "env-key",
    )
    assert asyncio.run(connection(protocol="https", api_key="sdk-key")) == (
        "env.example:8080",
        "https",
        "sdk-key",
    )


def test_cancel_docker_command_does_not_pass_task_secrets(monkeypatch):
    process = Mock(pid=51234)
    process.communicate = AsyncMock(side_effect=[asyncio.CancelledError, (b"", b"")])
    spawn = AsyncMock(return_value=process)
    killpg = Mock()
    monkeypatch.setattr(sandbox.os, "killpg", killpg)
    monkeypatch.setenv("EXAMPLE_PRIVATE_TOKEN", "fake")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(sandbox._docker("image", "inspect", IMAGE.name))
    assert spawn.await_args.args == ("docker", "image", "inspect", IMAGE.name)
    assert "EXAMPLE_PRIVATE_TOKEN" not in spawn.await_args.kwargs["env"]
    assert spawn.await_args.kwargs["start_new_session"] is True
    killpg.assert_called_once_with(process.pid, signal.SIGKILL)
    assert process.communicate.await_count == 2


@pytest.mark.parametrize(
    ("args", "detail", "expected"),
    [
        (("buildx", "build"), "Dockerfile parse error on line 2", sandbox.CandidateError),
        (
            ("buildx", "build"),
            "did not complete successfully: exit code: 1",
            sandbox.CandidateError,
        ),
        (("buildx", "build"), "cannot connect to the Docker daemon", RuntimeError),
        (("buildx", "build"), "no space left on device", RuntimeError),
        (("pull", "bad:tag"), "manifest for bad:tag not found", sandbox.CandidateError),
        (
            ("pull", "bad:tag"),
            "failed to resolve reference bad:tag: not found",
            sandbox.CandidateError,
        ),
        (("pull", "bad:tag"), "network timeout", RuntimeError),
        (("pull", "bad:tag"), "unauthorized: authentication required", RuntimeError),
        (("image", "inspect"), "invalid reference format", RuntimeError),
    ],
)
def test_docker_repair_boundary(monkeypatch, args, detail, expected):
    process = Mock(returncode=1, communicate=AsyncMock(return_value=(b"", detail.encode())))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    with pytest.raises(RuntimeError) as exc:
        asyncio.run(sandbox._docker(*args))
    assert type(exc.value) is expected
    assert detail in str(exc.value)


def test_build_and_pin(tmp_path, docker):
    runtime = sandbox.OpenSandboxRuntime()
    root = tmp_path.resolve()
    (root / "Dockerfile").write_text("FROM alpine")
    spec = ImageSpec(dockerfile="Dockerfile", context=".")
    image = asyncio.run(runtime.prepare(spec, root))
    assert image.id == IMAGE.id
    assert image.platform == IMAGE.platform
    assert docker.await_args_list[0].args == (
        "buildx",
        "build",
        "--load",
        "--tag",
        image.name,
        "--file",
        str(root / "Dockerfile"),
        str(root),
    )
    docker.reset_mock()
    assert asyncio.run(runtime.prepare(spec, root, pinned=image)) == image
    assert docker.await_count == 1
    assert docker.await_args.args[:2] == ("image", "inspect")


def test_noncached_image_and_retag(tmp_path, docker, remote):
    runtime = sandbox.OpenSandboxRuntime()
    spec = ImageSpec(image=IMAGE.name)
    docker.side_effect = [RuntimeError("No such image"), "", INSPECTED]
    assert asyncio.run(runtime.prepare(spec, tmp_path)) == IMAGE
    assert docker.await_args_list[1].args == ("pull", IMAGE.name)
    docker.side_effect = None
    docker.return_value = "sha256:" + "b" * 64 + " linux/amd64"

    async def replay():
        async with runtime.open(IMAGE, tmp_path, timeout=10):
            pytest.fail("unverified image")

    with pytest.raises(RuntimeError, match="identity changed") as exc:
        asyncio.run(replay())
    assert not isinstance(exc.value, sandbox.CandidateError)
    Sandbox.create.assert_not_called()


def test_block_snapshot_escape_and_unsafe_links(tmp_path, docker):
    runtime = sandbox.OpenSandboxRuntime()
    root = tmp_path / "project"
    root.mkdir()
    (tmp_path / "outside").write_text("private")
    (root / "Dockerfile").symlink_to("../outside")
    with pytest.raises(ValueError, match="snapshot"):
        asyncio.run(runtime.prepare(ImageSpec(dockerfile="Dockerfile"), root))
    docker.assert_not_called()
    with pytest.raises(ValueError, match="escapes"):
        sandbox._archive(root, io.BytesIO())


def test_archive_keeps_safe_links_and_rejects_paths_outside_the_copy(tmp_path):
    root = tmp_path / "checkout"
    (root / "src").mkdir(parents=True)
    (root / "LICENSE").write_text("sample")
    (root / "src" / "LICENSE").symlink_to("../LICENSE")
    stream = io.BytesIO()
    sandbox._archive(root, stream)
    with tarfile.open(fileobj=stream, mode="r:gz") as archive:
        assert archive.getmember("src/LICENSE").linkname == "../LICENSE"
    # Resolves inside checkout on the host but would leave /workspace after transfer.
    (root / "unsafe").symlink_to("../checkout/LICENSE")
    with pytest.raises(ValueError, match="escapes"):
        sandbox._archive(root, io.BytesIO())


def test_archive_and_foreground_results(tmp_path, remote):
    runtime = sandbox.OpenSandboxRuntime()
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "token").write_text("not part of snapshot")
    script = tmp_path / "check.sh"
    script.write_bytes(b"echo ok")
    script.chmod(0o755)
    seen = {}

    async def upload(path, stream, *, mode):
        assert path.startswith("/tmp/") and mode == 600
        with tarfile.open(fileobj=stream, mode="r:gz") as archive:
            assert archive.getnames() == ["check.sh"]
            member = archive.getmember("check.sh")
            assert not PurePosixPath(member.name).is_absolute()
            assert member.mode == 0o755
            seen["script"] = archive.extractfile(member).read()

    remote.files.write_file.side_effect = upload
    output = OK.model_copy(deep=True)
    output.logs.stdout = [OutputMessage(timestamp=1, text="ok\n")]
    remote.commands.run.side_effect = [OK, output, FAILED, Execution(exit_code=0)]

    async def execute():
        async with runtime.open(IMAGE, tmp_path, timeout=15) as box:
            result = await box.run("check.sh", cwd="/workspace", env={"KEY": "fake"}, timeout=7)
            assert result.exit_code == 0 and result.stdout == "ok\n"
            opts = remote.commands.run.await_args.kwargs["opts"]
            assert opts.envs == {"KEY": "fake"} and opts.working_directory == "/workspace"
            assert opts.timeout.total_seconds() == 7
            with pytest.raises(RuntimeError, match="received inputs"):
                await box.probe("pwd", cwd="/workspace", timeout=3)
            bad = await box.run("bad", cwd="/workspace", env={}, timeout=3)
            assert bad.exit_code == 2 and bad.error
            partial = await box.run("partial", cwd="/workspace", env={}, timeout=3)
            assert partial.error and partial.exit_code is None

    asyncio.run(execute())
    assert seen["script"] == b"echo ok"
    assert Sandbox.create.await_args.args[0] == IMAGE.id
    remote.commands.create_session.assert_not_called()
    remote.destroy.assert_awaited_once()


@pytest.mark.parametrize(("remaining", "lifetime"), [(8, 60), (60.5, 61), (600, 600)])
def test_sandbox_lifetime_does_not_extend_task_deadline(tmp_path, remote, remaining, lifetime):
    async def run():
        async with sandbox.OpenSandboxRuntime().open(IMAGE, tmp_path, timeout=remaining):
            opts = Sandbox.create.await_args.kwargs
            assert opts["timeout"].total_seconds() == lifetime
            assert opts["ready_timeout"].total_seconds() == remaining
            assert opts["connection_config"].request_timeout.total_seconds() == remaining

    asyncio.run(run())
    remote.destroy.assert_awaited_once()


@pytest.mark.parametrize("failure", ["cancelled", "renew", None])
def test_workspace_handoff_requires_a_clean_exit(tmp_path, remote, failure):
    lifetime = timedelta(hours=1)
    remote.id = "workspace-1"

    async def run():
        async with OpenSandboxRuntime().open(IMAGE, tmp_path, timeout=10, keep_for=lifetime) as box:
            if failure == "cancelled":
                raise asyncio.CancelledError
            if failure == "renew":
                remote.renew.side_effect = TimeoutError
            return box.id

    if failure:
        with pytest.raises(asyncio.CancelledError if failure == "cancelled" else TimeoutError):
            asyncio.run(run())
        remote.destroy.assert_awaited_once()
    else:
        assert asyncio.run(run()) == remote.id
        remote.destroy.assert_not_awaited()
        remote.close.assert_awaited_once()
    if failure == "cancelled":
        remote.renew.assert_not_awaited()
    else:
        remote.renew.assert_awaited_once_with(lifetime)


def test_probe_session_separated_from_inputs(tmp_path, remote):
    async def explore():
        async with sandbox.OpenSandboxRuntime().open(IMAGE, tmp_path, timeout=10) as box:
            for _ in range(4):
                result = await box.probe("pwd", cwd="/workspace", timeout=5)
                assert result.exit_code == 0
            with pytest.raises(ValueError, match="working directory"):
                await box.probe("pwd", cwd="/workspace/../tmp", timeout=5)
            with pytest.raises(RuntimeError, match="inject inputs"):
                await box.run("test", cwd="/workspace", env={"KEY": "fake"}, timeout=5)

    asyncio.run(explore())
    remote.commands.create_session.assert_awaited_once()
    assert remote.commands.run_in_session.await_count == 4
    remote.commands.delete_session.assert_awaited_once_with("probe")
    remote.destroy.assert_awaited_once()


def test_session_cleanup_failure_does_not_prevent_destroy(tmp_path, remote):
    remote.commands.delete_session.side_effect = RuntimeError("session cleanup failed")

    async def explore():
        async with sandbox.OpenSandboxRuntime().open(IMAGE, tmp_path, timeout=10) as box:
            await box.probe("pwd", cwd="/workspace", timeout=5)

    with pytest.raises(RuntimeError, match="session cleanup"):
        asyncio.run(explore())
    remote.destroy.assert_awaited_once()


@pytest.mark.parametrize(
    ("output", "expected"),
    [(FAILED, sandbox.CandidateError), (Execution(exit_code=0), RuntimeError)],
)
def test_staging_failure_releases_sandbox(tmp_path, remote, output, expected):
    remote.commands.run.return_value = output

    async def deploy():
        async with sandbox.OpenSandboxRuntime().open(IMAGE, tmp_path, timeout=5):
            pytest.fail("staging failed")

    with pytest.raises(RuntimeError, match="staging failed") as exc:
        asyncio.run(deploy())
    assert type(exc.value) is expected
    assert "Expected empty /workspace" in remote.commands.run.await_args.args[0]
    remote.destroy.assert_awaited_once()


@pytest.mark.parametrize("failure", [asyncio.CancelledError, TimeoutError])
def test_abort_during_probe_still_destroys(tmp_path, remote, failure):
    remote.commands.run_in_session.side_effect = failure

    async def explore():
        async with sandbox.OpenSandboxRuntime().open(IMAGE, tmp_path, timeout=10) as box:
            await box.probe("long", cwd="/workspace", timeout=5)

    with pytest.raises(failure):
        asyncio.run(explore())
    remote.commands.delete_session.assert_awaited_once_with("probe")
    remote.destroy.assert_awaited_once()
