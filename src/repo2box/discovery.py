"""Build a shallow directory tree and an independent full-depth index of key files."""

import codecs
import os
import re
import shutil
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

_PRIVATE = {
    ".git",
    ".repo2box",
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".netrc",
    ".git-credentials",
    ".pypirc",
    "credentials.json",
    "secrets.json",
    "secrets.yml",
    "secrets.yaml",
    "id_rsa",
    "id_dsa",
    "id_ed25519",
    "id_ecdsa",
    "auth.json",
}
_AGENT_CONFIG = {
    ".opencode",
    ".claude",
    ".agents",
    ".codex",
    "opencode.json",
    "opencode.jsonc",
    ".mcp.json",
    "agents.md",
    "claude.md",
}
_NOISE = {
    "node_modules",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".gradle",
    ".cache",
    ".tox",
    "target",
    "dist",
    "build",
}
_SENSITIVE = re.compile(
    rb"-----BEGIN [A-Z ]*PRIVATE KEY-----|https?://[^\s/]+@"
    rb"|(?:password|passwd|token|secret|api[_-]?key|_auth)[\w-]{0,64}"
    rb"[\"']?\s*[:=]\s*[\"']?(?!\$)[a-z0-9_./+~-]{6,}"
    rb"|(?:gh[pousr]_|github_pat_|sk-)[a-z0-9_-]{16,}",
    re.IGNORECASE,
)


def redact_probe_text(text: str) -> str:
    """Drop a whole stream on a credential match, including multiline key material."""
    return "[redacted]" if _SENSITIVE.search(text.encode(errors="replace")) else text


def credential_config(path: Path) -> bool:
    """Keep registry placeholders (e.g. ${NPM_TOKEN}) but omit literal credentials."""
    if path.name.casefold() not in {".npmrc", ".yarnrc.yml", "pip.conf", "pip.ini"}:
        return False
    return path.stat().st_size > 1024 * 1024 or bool(_SENSITIVE.search(path.read_bytes()))


def private_path(relative: Path) -> bool:
    """Paths never placed in either the source workspace or the analysis copy."""
    if relative.parent.name.casefold() == ".docker" and relative.name.casefold() == "config.json":
        return True
    for part in relative.parts:
        name = part.casefold()
        if name in _PRIVATE or name.endswith((".p12", ".pfx", ".key", ".pem")):
            return True
        if name == ".env" or (
            name.startswith(".env.") and not name.endswith((".example", ".sample", ".template"))
        ):
            return True
    return False


def _files(root: Path) -> Iterator[Path]:
    def visible(path: Path) -> bool:
        return (
            path.name.casefold() not in _NOISE | _AGENT_CONFIG
            and not path.is_symlink()
            and not private_path(path.relative_to(root))
        )

    for directory, folders, filenames in os.walk(root):
        parent = Path(directory)
        folders[:] = sorted(name for name in folders if visible(parent / name))
        for name in sorted(filenames):
            path = parent / name
            if visible(path) and path.is_file():
                yield path


@dataclass(frozen=True)
class _Rules:
    depth: int
    tree_limit: int
    key_limit: int
    patterns: list[re.Pattern[str]]


def _rules() -> _Rules:
    """Read defaults and optional engine-side overrides once per task."""
    source = files(__package__).joinpath("discovery.toml")
    config = tomllib.loads(source.read_text(encoding="utf-8"))
    override = os.getenv("REPO2BOX_DISCOVERY_CONFIG")
    if override:
        source = Path(override).expanduser()
        try:
            changes = tomllib.loads(source.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"Cannot read discovery rules from {source}: {exc}") from exc
        # Also accept the original single top-level patterns array.
        if "patterns" in changes:
            if "key_files" in changes:
                raise ValueError(f"{source}: move patterns into [key_files]")
            changes["key_files"] = {"patterns": changes.pop("patterns")}
        for section, values in changes.items():
            if section not in config or not isinstance(values, dict):
                raise ValueError(f"{source}: invalid discovery section {section}")
            unknown = values.keys() - config[section].keys()
            if unknown:
                raise ValueError(f"{source}: unknown discovery setting {section}.{min(unknown)}")
            config[section].update(values)

    def limit(section: str, name: str) -> int:
        value = config[section][name]
        if type(value) is not int or value <= 0:
            raise ValueError(f"{source}: {section}.{name} must be a positive integer")
        return value

    patterns = config["key_files"]["patterns"]
    if not isinstance(patterns, list) or not patterns:
        raise ValueError(f"{source}: patterns must be a nonempty list of regular expressions")
    compiled = []
    for i, pattern in enumerate(patterns):
        if not isinstance(pattern, str) or not pattern.strip():
            raise ValueError(f"{source}: patterns[{i}] must be a nonempty string")
        try:
            compiled.append(re.compile(pattern, re.IGNORECASE))
        except re.error as exc:
            raise ValueError(f"{source}: invalid regex in patterns[{i}]: {exc}") from exc
    return _Rules(
        limit("tree", "max_depth"),
        limit("tree", "max_entries"),
        limit("key_files", "max_entries"),
        compiled,
    )


def _tree(directories: set[Path], leaves: list[Path], rules: _Rules) -> dict:
    """Reserve space for shallow directories first. Only label visible parents."""

    def order(path: Path):
        return len(path.parts), path.as_posix()

    def label(path: Path):
        return path.as_posix() + ("/" if path in directories else "")

    ranked = sorted(directories, key=order) + sorted(leaves, key=order)
    selected = ranked[: rules.tree_limit]
    visible = set(selected)
    omitted = {p for p in selected if p in directories and len(p.parts) == rules.depth}
    for path in ranked[rules.tree_limit :]:
        if path.parent == Path(".") or path.parent in visible:
            omitted.add(path.parent)
    return {
        "entries": [label(p) for p in selected],
        "max_depth": rules.depth,
        "truncated": bool(omitted),
        "omitted_in": sorted(label(p) for p in omitted),
    }


def discover(root: Path) -> dict:
    """Both views use the same walk. Neither one limits the agent's read access."""
    rules = _rules()
    matches = []
    directories: set[Path] = set()
    leaves = []
    # Reuse the text check for files present in both views.
    readable: dict[Path, bool] = {}

    def allowed(path: Path) -> bool:
        if path not in readable:
            readable[path] = _readable_text(root / path)
        return readable[path]

    for path in _files(root):
        relative = path.relative_to(root)
        name = relative.as_posix()
        depth = len(relative.parts)
        for rank, pattern in enumerate(rules.patterns):
            if pattern.fullmatch(path.name) or pattern.fullmatch(name):
                matches.append((rank, depth, name))
                break

        # Derive directories only from files that can exist in the analysis copy.
        if depth > rules.depth:
            parent = Path(*relative.parts[: rules.depth])
            if parent in directories or not allowed(relative):
                continue
        else:
            if not allowed(relative):
                continue
            leaves.append(relative)
            parent = relative.parent
        while parent != Path(".") and parent not in directories:
            directories.add(parent)
            parent = parent.parent

    index = []
    for _, _, name in sorted(matches):
        if not allowed(Path(name)):
            continue
        index.append(name)
        if len(index) > rules.key_limit:
            break
    return {
        "tree": _tree(directories, leaves, rules),
        "index": index[: rules.key_limit],
        "truncated": len(index) > rules.key_limit,
    }


def _readable_text(path: Path) -> bool:
    """Apply the same binary and credential filters to the index and analysis copy."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    with path.open("rb") as handle:
        tail = b""
        try:
            while chunk := handle.read(65536):
                if b"\0" in chunk or _SENSITIVE.search(tail + chunk):
                    return False
                decoder.decode(chunk)
                tail = chunk[-256:]
            decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            return False
    return True


def analysis_copy(root: Path, destination: Path) -> None:
    """Prepare a separate, link-free tree for a read-only analysis-container mount."""
    if destination.resolve().is_relative_to(root.resolve()) or destination.is_symlink():
        raise ValueError("Analysis directory must be outside the source")
    destination.mkdir(parents=True, exist_ok=True)
    if any(destination.iterdir()):
        raise ValueError("Analysis directory must be empty")
    for path in _files(root):
        if not _readable_text(path):
            continue
        target = destination / path.relative_to(root)
        target.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(path, target)
        target.chmod(0o444)
