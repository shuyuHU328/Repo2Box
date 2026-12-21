import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from repo2box.repository import MissingSource, SnapshotError, checkout


def _git(cwd: Path, *args: str, data: bytes = b"") -> str:
    """Write only fixture objects/refs, independent of the developer's Git settings."""
    return (
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
            cwd=cwd,
            env={
                "PATH": os.environ["PATH"],
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
            },
            input=data,
            stdout=subprocess.PIPE,
            check=True,
        )
        .stdout.decode()
        .strip()
    )


def _commit(root: Path, changes: dict[str, tuple[str, str]], parent: str | None = None) -> str:
    for name, (mode, content) in changes.items():
        oid = (
            content
            if mode == "160000"
            else _git(root, "hash-object", "-w", "--stdin", data=content.encode())
        )
        _git(root, "update-index", "--add", "--cacheinfo", mode, oid, name)
    tree = _git(root, "write-tree")
    args = ["-p", parent] if parent else []
    sha = _git(root, "commit-tree", tree, *args, "-m", "test")
    _git(root, "update-ref", "refs/heads/main", sha)
    return sha


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    return tmp_path


def test_fixed_source_and_full_baseline_diff(repo: Path):
    a = _commit(
        repo,
        {
            "src/main.go": ("100644", "source"),
            "go.mod": ("100644", "module old"),
            "scripts/check": ("100755", "#!/bin/sh\n"),
            "scripts/source": ("120000", "../src/main.go"),
            ".env": ("100644", "secret"),
            ".gitattributes": ("100644", "go.mod export-ignore\n"),
        },
    )
    b = _commit(repo, {"go.mod": ("100644", "module updated")}, a)
    c = _commit(repo, {"docs/a b.md": ("100644", "docs")}, b)
    (repo / "go.mod").write_text("user edits")
    (repo / "untracked").touch()

    async def check():
        async with checkout(repo, "main", baseline_commit=a) as snap:
            assert snap.repo == str(repo.resolve())
            assert snap.commit == c
            assert snap.changed_paths == ["docs/a b.md", "go.mod"]
            assert (snap.root / "go.mod").read_text() == "module updated"
            assert (snap.root / "scripts/source").read_text() == "source"
            assert os.access(snap.root / "scripts/check", os.X_OK)
            for name in [".git", "untracked", ".env"]:
                assert not (snap.root / name).exists()
        assert not snap.root.exists()
        async with checkout(str(repo), a) as pinned:
            assert pinned.commit == a
            assert (pinned.root / "go.mod").read_text() == "module old"
            assert pinned.changed_paths == []

    asyncio.run(check())
    assert (repo / "go.mod").read_text() == "user edits"


@pytest.mark.parametrize("target", ["/etc/passwd", "../../outside", "link", "../source/README"])
def test_reject_unsafe_links(repo: Path, target: str):
    _commit(repo, {"link": ("120000", target), "README": ("100644", "ok")})

    async def check():
        with pytest.raises(SnapshotError, match="symlink"):
            async with checkout(repo, "HEAD"):
                pytest.fail("unsafe tree exported")

    asyncio.run(check())


def test_keep_registry_placeholders_and_remove_embedded_keys(repo: Path):
    _commit(
        repo,
        {
            ".npmrc": ("100644", "//example.org/:_authToken=${NPM_TOKEN}"),
            "frontend/.npmrc": ("100644", "//example.org/:_authToken=test-fixture-123"),
        },
    )

    async def check():
        async with checkout(repo, "main") as snap:
            assert "${NPM_TOKEN}" in (snap.root / ".npmrc").read_text()
            assert not (snap.root / "frontend/.npmrc").exists()

    asyncio.run(check())


@pytest.mark.parametrize("rev", ["--help", "not-a-branch"])
def test_invalid_revision_does_not_execute_or_fall_back_to_head(repo: Path, rev: str):
    _commit(repo, {"README": ("100644", "ok")})

    async def check():
        with pytest.raises(SnapshotError):
            async with checkout(repo, rev):
                pytest.fail("unexpected fallback")

    asyncio.run(check())


def test_missing_git_objects_name_specific_paths(repo: Path):
    sha = _commit(repo, {"README": ("100644", "ok")})
    _commit(
        repo,
        {
            "lib/other": ("160000", sha),
            "model.bin": ("100644", "version https://git-lfs.github.com/spec/v1\noid sha256:123\n"),
        },
        sha,
    )

    async def check():
        with pytest.raises(MissingSource) as err:
            async with checkout(repo, "HEAD"):
                pytest.fail("incomplete checkout")
        assert err.value.paths == ["lib/other", "model.bin"]

    asyncio.run(check())


@pytest.mark.parametrize(
    "repo",
    [
        "ssh://example.org/repo",
        "https://user:secret@example.org/repo",
        "https://example.org/r?token=secret",
    ],
)
def test_reject_remote_credentials_without_io(repo: str):
    async def check():
        with pytest.raises(SnapshotError) as err:
            async with checkout(repo, "HEAD"):
                pytest.fail("unexpected checkout")
        assert "secret" not in str(err.value)

    asyncio.run(check())


def test_clean_up_interrupted_task(repo: Path):
    _commit(repo, {"main.c": ("100644", "x")})

    async def check():
        with pytest.raises(asyncio.CancelledError):
            async with checkout(repo, "HEAD") as snap:
                raise asyncio.CancelledError
        assert not snap.root.exists()

    asyncio.run(check())


@pytest.mark.parametrize(
    "target",
    [
        "http://git.example/team/repo",
        "https://other.example/team/repo",
        "https://git.example/team/repo-suffix",
        "https://git.example/team/repo?x=1",
        "/tmp/repo",
    ],
)
def test_private_clone_is_scoped_to_one_repo(target, monkeypatch):
    from repo2box import GitCredentials

    credentials = GitCredentials(
        repo_url="https://git.example/team/repo", username="reader", token="fixture-value"
    )
    assert credentials.token not in repr(credentials)

    async def unexpected(*args, **kwargs):
        pytest.fail("mismatched clone must not start a subprocess")

    async def check():
        with pytest.raises(SnapshotError, match="do not match"):
            async with checkout(target, "main", git_credentials=credentials):
                pytest.fail("mismatched checkout")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", unexpected)
    asyncio.run(check())


@pytest.mark.parametrize(
    "url, user, token",
    [
        ("http://git.example/org/x", "reader", "fixture"),
        ("https://reader:fixture@git.example/org/x", "reader", "fixture"),
        ("https://git.example/org/x?key=fixture", "reader", "fixture"),
        ("https://git.example/org/../x", "reader", "fixture"),
        ("https://git.example/org/x", "reader:other", "fixture"),
        ("https://git.example/org/x", "reader", "fixture\n"),
        ("https://git.example/org/x", "reader", ""),
    ],
)
def test_reject_invalid_git_auth(url, user, token):
    from repo2box import GitCredentials

    with pytest.raises(ValueError) as err:
        GitCredentials(repo_url=url, username=user, token=token)
    assert "fixture" not in str(err.value)
