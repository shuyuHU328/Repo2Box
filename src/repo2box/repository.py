"""Build a temporary, commit-pinned source tree without invoking checkout filters."""

import asyncio
import base64
import os
import re
import signal
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from .discovery import credential_config, private_path


class SnapshotError(ValueError):
    """A source or revision cannot be safely materialized."""


class MissingSource(SnapshotError):
    """The commit references content outside Git's ordinary blob store."""

    def __init__(self, paths: list[str]):
        self.paths = paths
        super().__init__("Missing submodule or Git LFS content: " + ", ".join(paths))


@dataclass(frozen=True, kw_only=True)
class GitCredentials:
    """HTTPS Basic credentials bound to exactly one repository URL."""

    repo_url: str
    username: str = field(repr=False)
    token: str = field(repr=False)

    def __post_init__(self):
        url = self.repo_url.rstrip("/")
        if (
            not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?(?:/[a-zA-Z0-9._-]+)+", url)
            or any(part in {".", ".."} for part in url.split("/"))
            or urlsplit(url).port == 0
        ):
            raise ValueError("Git credentials require a credential-free HTTPS repository URL")
        for value in (self.username, self.token):
            if (
                not isinstance(value, str)
                or not value
                or any(c.isspace() or not c.isprintable() for c in value)
            ):
                raise ValueError("Invalid Git username or access token")
        if ":" in self.username:
            raise ValueError("Invalid Git username")
        object.__setattr__(self, "repo_url", url)

    def basic_auth(self) -> str:
        return base64.b64encode(f"{self.username}:{self.token}".encode()).decode("ascii")


@dataclass(frozen=True)
class Snapshot:
    root: Path
    repo: str
    commit: str
    changed_paths: list[str]


@asynccontextmanager
async def _process(
    cwd: Path, *args: str, git_credentials: GitCredentials | None = None
) -> AsyncIterator[asyncio.subprocess.Process]:
    auth = {}
    if git_credentials is not None:
        if args[:4] != ("clone", "--bare", "--", git_credentials.repo_url):
            raise SnapshotError("Git credentials do not match this clone request")
        # Per-process Git config, never clone -c, which writes config into the bare repository.
        auth = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"http.{git_credentials.repo_url}.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {git_credentials.basic_auth()}",
        }
    # No inherited Git overrides, credential helpers, prompts or checkout hooks.
    proc = await asyncio.create_subprocess_exec(
        "git",
        "--no-replace-objects",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "credential.helper=",
        "-c",
        "http.followRedirects=false",
        *args,
        cwd=cwd,
        env={
            **auth,
            # A private empty directory during clone prevents ambient ~/.netrc credentials.
            **({"HOME": str(cwd)} if args[0] == "clone" else {}),
            "PATH": os.environ.get("PATH", os.defpath),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_ALLOW_PROTOCOL": "https",
        },
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        yield proc
        if await proc.wait():
            if git_credentials is not None:
                raise SnapshotError("Git clone failed. Check repository URL and read access.")
            raise SnapshotError(
                f"Git {args[0]} failed. Check repository and revision availability."
            )
    finally:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.communicate()


async def _read(cwd: Path, *args: str, git_credentials: GitCredentials | None = None) -> bytes:
    async with _process(cwd, *args, git_credentials=git_credentials) as proc:
        output, _ = await proc.communicate()
        return output


async def _revision(source: Path, rev: str) -> str:
    if not rev or rev.startswith("-") or "\0" in rev:
        raise SnapshotError("Invalid Git revision")
    value = await _read(source, "rev-parse", "--verify", "--end-of-options", rev + "^{commit}")
    if not re.fullmatch(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})\n", value):
        raise SnapshotError("Expected one commit ID")
    return value.decode().strip()


async def _blob(proc: asyncio.subprocess.Process, oid: bytes, path: Path) -> int:
    """Stream one blob at a time, even when the repository contains large binaries."""
    assert proc.stdin and proc.stdout
    proc.stdin.write(oid + b"\n")
    await proc.stdin.drain()
    header = (await proc.stdout.readline()).split()
    if len(header) != 3 or header[:2] != [oid, b"blob"]:
        raise SnapshotError("Git blob unavailable")
    size = remaining = int(header[2])
    with path.open("xb") as handle:
        while remaining:
            chunk = await proc.stdout.readexactly(min(remaining, 1024 * 1024))
            handle.write(chunk)
            remaining -= len(chunk)
    if await proc.stdout.readexactly(1) != b"\n":
        raise SnapshotError("Incomplete Git blob")
    return size


async def _export(source: Path, commit: str, root: Path) -> None:
    # ls-tree + cat-file preserve files marked export-ignore and never run smudge filters.
    tree = await _read(source, "ls-tree", "-rz", commit)
    missing, links = [], []
    async with _process(source, "cat-file", "--batch") as proc:
        for entry in tree.split(b"\0"):
            if not entry:
                continue
            meta, raw = entry.split(b"\t", 1)
            mode, _, oid = meta.split()
            name = raw.decode("utf-8")
            if "\\" in name or any(p in {"", ".", ".."} for p in name.split("/")):
                raise SnapshotError("Unsafe Git tree path")
            if private_path(Path(name)):
                continue
            if mode == b"160000":
                missing.append(name)
                continue
            if mode not in {b"100644", b"100755", b"120000"}:
                raise SnapshotError(f"Unsupported mode at {name}")
            path = root / name
            path.parent.mkdir(exist_ok=True, parents=True)
            size = await _blob(proc, oid, path)
            if mode == b"120000":
                if size > 4096:
                    raise SnapshotError(f"Invalid symlink at {name}")
                target = path.read_bytes().decode()
                if not target or Path(target).is_absolute() or "\0" in target or "\\" in target:
                    raise SnapshotError(f"Unsafe symlink at {name}")
                # A target that leaves and re-enters this named directory may escape
                # when the snapshot is moved to the sandbox's /workspace.
                depth = len(Path(name).parent.parts)
                for part in Path(target).parts:
                    depth += -1 if part == ".." else 1
                    if depth < 0:
                        raise SnapshotError(f"Escaping symlink at {name}")
                links.append((path, target))
            elif size <= 1024 and path.read_bytes().startswith(
                b"version https://git-lfs.github.com/spec/v1"
            ):
                missing.append(name)
            elif credential_config(path):
                path.unlink()
            else:
                path.chmod(0o755 if mode == b"100755" else 0o644)
        assert proc.stdin
        proc.stdin.close()
    if missing:
        raise MissingSource(missing)

    # Create links last so no write can follow a link from the commit.
    for path, target in links:
        path.unlink()
        path.symlink_to(target)
    for path, _ in links:
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise SnapshotError(f"Unresolved symlink at {path.relative_to(root)}") from exc
        if not resolved.is_relative_to(root):
            raise SnapshotError(f"Escaping symlink at {path.relative_to(root)}")


@asynccontextmanager
async def checkout(
    repo: str | Path,
    rev: str,
    *,
    baseline_commit: str | None = None,
    git_credentials: GitCredentials | None = None,
) -> AsyncIterator[Snapshot]:
    """Yield a disposable source copy. Local uncommitted edits are never included."""
    with TemporaryDirectory(prefix="repo2box-") as temp:
        parent = Path(temp).resolve()
        location = str(repo)
        if git_credentials is not None and location.rstrip("/") != git_credentials.repo_url:
            raise SnapshotError("Git credentials do not match this repository")
        if "://" in location:
            url = urlsplit(location)
            if (
                url.scheme != "https"
                or not url.hostname
                or url.username is not None
                or url.query
                or url.fragment
                or any(c.isspace() for c in location)
            ):
                raise SnapshotError("Use a local Git directory or a credential-free HTTPS URL")
            location = location.rstrip("/")
            source = parent / "git"
            await _read(
                parent,
                "clone",
                "--bare",
                "--",
                location,
                str(source),
                git_credentials=git_credentials,
            )
        else:
            source = Path(repo).expanduser().resolve()
            if not (source / ".git").exists() and not (
                (source / "HEAD").is_file() and (source / "objects").is_dir()
            ):
                raise SnapshotError("Expected the root directory of a local Git repository")
            location = str(source)

        commit = await _revision(source, rev)
        changed = []
        if baseline_commit is not None:
            old = await _revision(source, baseline_commit)
            diff = await _read(
                source,
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--name-only",
                "-z",
                old,
                commit,
                "--",
            )
            changed = [entry.decode() for entry in diff.split(b"\0") if entry]

        root = parent / "source"
        root.mkdir()
        await _export(source, commit, root)
        yield Snapshot(root, location, commit, changed)
