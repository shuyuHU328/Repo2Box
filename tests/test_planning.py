"""Pure planning tests. No command in a fixture is ever executed."""

import json
from pathlib import Path

import pytest

from repo2box.artifacts import digest
from repo2box.models import Check, Delta, PlanProposal, UpgradeSpec, VersionCheck
from repo2box.planning import (
    CONFIG,
    GENERATED,
    apply_delta,
    compile_plan,
    from_proposal,
    read_config,
    with_upgrade,
)

START = GENERATED + "start.sh"
VERIFY = GENERATED + "verify.sh"
DOCTOR = GENERATED + "doctor.sh"


def _candidate(root: Path, config: dict, **kwargs):
    return compile_plan(root, "repo", "abc", {CONFIG: json.dumps(config)}, **kwargs)


def _delta(*updates: tuple[str, str], version=1, deletes=()) -> Delta:
    return Delta(
        base_version=version,
        updates=[{"path": path, "content": text} for path, text in updates],
        deletes=list(deletes),
        reason="Fix environment setup",
    )


def _existing(root: Path, name: str, text: str):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_jsonc_preserves_source_and_compiles_stages(tmp_path: Path):
    text = """{
      // Project workspace
      "image": "node:22", "workspaceFolder": "/workspace/backend",
      "postCreateCommand": "npm ci", "postStartCommand": "bash start.sh",
      "customizations": {
        "vscode": {"settings": {}},
        "repo2box": {
          "inputs": [{"name":"TOKEN","description":"Private dependencies","scope":"user"}],
          "doctor": [{"run":"curl http://localhost/health","service":"api"}],
          "verify": [{"run":"node check.js","expect_stdout":"ok"},],
        },
      },
    }"""
    _existing(tmp_path, CONFIG, text)
    (tmp_path / "backend").mkdir()
    candidate = compile_plan(tmp_path, "repo", "sha", {}, None)
    plan = candidate.plan
    assert candidate.files[CONFIG] == text
    assert plan.file_hashes == plan.source_hashes == {CONFIG: digest(text.encode())}
    assert (plan.image.image, plan.cwd) == ("node:22", "/workspace/backend")
    assert (plan.setup, plan.startup) == ("npm ci", "bash start.sh")
    assert plan.inputs[0].name == "TOKEN"
    assert plan.inputs[0].stages == ["setup"]
    assert plan.doctor[0].service == "api"
    assert plan.target_refs == ["target-1"]
    assert candidate.targets == [Check(run="node check.js", expect_stdout="ok")]
    # An explicit user goal supersedes suggested verification commands.
    explicit = [Check(run="npm test")]
    assert compile_plan(tmp_path, "repo", "sha", {}, explicit).targets == explicit


def test_generated_dockerfile_and_project_context(tmp_path: Path):
    dockerfile = GENERATED + "Dockerfile"
    files = from_proposal(
        PlanProposal(
            config={"build": {"dockerfile": "repo2box/Dockerfile", "context": ".."}},
            files={dockerfile: "FROM ubuntu\n"},
        ),
        {},
    )
    candidate = compile_plan(tmp_path, "repo", "sha", files, None)
    assert candidate.plan.image.dockerfile == dockerfile
    assert candidate.plan.image.context == "."
    assert candidate.plan.cwd == "/workspace"
    assert candidate.plan.target_refs == []
    assert candidate.plan.source_hashes == {CONFIG: None, dockerfile: None}
    assert not list(tmp_path.iterdir())
    copy = tmp_path / "writable-copy"
    candidate.materialize(copy)
    assert (copy / dockerfile).read_text() == "FROM ubuntu\n"


@pytest.mark.parametrize("text", ["[]", "null", "{", '{"n":NaN}'])
def test_invalid_jsonc(text: str):
    with pytest.raises(ValueError):
        read_config(text)


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"image": "node", "build": {"dockerfile": "Dockerfile"}},
        {"image": "node", "initializeCommand": "do-not-run"},
        {"image": "node", "features": {"example": {}}},
        {"image": "node", "postCreateCommand": ["npm", "ci"]},
        {"image": "node", "postStartCommand": {"api": "server"}},
        {"image": "node", "workspaceFolder": "/workspace/../host"},
        {"image": "node", "workspaceFolder": "/workspace/missing"},
        {"image": "node", "workspaceFolder": "/workspace-other"},
        {"build": {"dockerfile": "Dockerfile", "context": "../.."}},
        {"build": {"dockerfile": "/outside"}},
        {"build": {"dockerfile": "../../outside"}},
        {"build": {"dockerfile": "missing"}},
        {"build": {"dockerfile": "Dockerfile", "args": {"SECRET": "abc"}}},
        {
            "image": "node",
            "customizations": {
                "repo2box": {
                    "inputs": [
                        {"name": "KEY", "description": "a"},
                        {"name": "KEY", "description": "b"},
                    ]
                }
            },
        },
    ],
)
def test_reject_invalid_or_unsupported_config(tmp_path: Path, config: dict):
    _existing(tmp_path, ".devcontainer/Dockerfile", "FROM node")
    with pytest.raises(ValueError):
        _candidate(tmp_path, config, targets=[])


def test_only_authorized_environment_copy_can_change(tmp_path: Path):
    name = ".devcontainer/Dockerfile"
    _existing(tmp_path, CONFIG, '{"build":{"dockerfile":"Dockerfile"}}')
    _existing(tmp_path, name, "FROM node:20\n")
    before = compile_plan(tmp_path, "repo", "sha", {}, [])
    after = apply_delta(tmp_path, before, _delta((name, "FROM node:22\n")))
    assert after.plan.version == 2
    assert after.files[name] == "FROM node:22\n"
    assert (tmp_path / name).read_text() == "FROM node:20\n"
    assert before.plan.version == 1 and name not in before.files
    assert after.plan.source_hashes[name] == digest(b"FROM node:20\n")
    with pytest.raises(ValueError):
        apply_delta(tmp_path, after, _delta(version=2, deletes=[name]))


@pytest.mark.parametrize("original", [None, '{"image":"node:20"}'])
def test_repair_rejects_changed_source(tmp_path: Path, original: str | None):
    if original is not None:
        _existing(tmp_path, CONFIG, original)
    previous = _candidate(tmp_path, {"image": "node:20"}, targets=[])
    _existing(tmp_path, CONFIG, '{"image":"node:21"}')
    with pytest.raises(ValueError, match="Source changed"):
        apply_delta(tmp_path, previous, _delta((CONFIG, '{"image":"node:22"}')))
    assert (tmp_path / CONFIG).read_text() == '{"image":"node:21"}'


@pytest.mark.parametrize("parent_first", [True, False])
def test_reject_overlapping_generated_paths(tmp_path: Path, candidate, parent_first: bool):
    parent = GENERATED + "scripts"
    changes = [(parent, "file"), (parent + "/script.sh", "npm ci")]
    if not parent_first:
        changes.reverse()
    with pytest.raises(ValueError, match="directory"):
        apply_delta(tmp_path, candidate, _delta(*changes))
    assert not list(tmp_path.iterdir())


def test_generated_directory_is_already_a_repository_file(tmp_path: Path):
    parent = GENERATED + "scripts"
    _existing(tmp_path, parent, "file")
    files = {CONFIG: '{"image":"node"}', parent + "/script.sh": "npm ci"}
    with pytest.raises(ValueError, match="directory"):
        compile_plan(tmp_path, "repo", "sha", files, [])


@pytest.fixture
def candidate(tmp_path: Path):
    config = {
        "image": "node",
        "postCreateCommand": "npm ci",
        "postStartCommand": f"bash {START}",
        "customizations": {
            "repo2box": {
                "inputs": [{"name": "TOKEN", "description": "Private dependencies"}],
                "doctor": [{"run": f"bash {DOCTOR}"}],
                "verify": [{"run": f"bash {VERIFY}"}],
            }
        },
    }
    return compile_plan(
        tmp_path,
        "repo",
        "sha",
        {
            CONFIG: json.dumps(config),
            START: "start\n",
            VERIFY: "test\n",
            DOCTOR: "health\n",
        },
        None,
    )


def test_file_repair_is_versioned_and_non_destructive(tmp_path: Path, candidate):
    new = apply_delta(tmp_path, candidate, _delta((START, "migrate\nstart\n")))
    assert new.plan.version == 2 and candidate.plan.version == 1
    assert candidate.files[START] == "start\n"
    assert new.plan.file_hashes[START] == digest(b"migrate\nstart\n")
    assert "+migrate" in candidate.diff(new)
    assert new.locked == candidate.locked == {VERIFY, DOCTOR}
    assert new.targets == candidate.targets
    assert not list(tmp_path.iterdir())
    with pytest.raises(ValueError, match="Stale"):
        apply_delta(tmp_path, new, _delta((START, "stale")))


def test_can_add_then_remove_a_generated_helper(tmp_path: Path, candidate):
    helper = GENERATED + "install.sh"
    config = read_config(candidate.files[CONFIG])
    config["postCreateCommand"] = f"bash {helper}"
    patch = _delta((CONFIG, json.dumps(config)), (helper, "npm ci"))
    added = apply_delta(tmp_path, candidate, patch)
    assert added.plan.source_hashes[helper] is None
    assert added.plan.setup == f"bash {helper}"
    restore = _delta((CONFIG, candidate.files[CONFIG]), version=2, deletes=[helper])
    removed = apply_delta(tmp_path, added, restore)
    assert removed.plan.version == 3
    assert removed.files == candidate.files
    assert removed.plan.file_hashes == candidate.plan.file_hashes
    assert helper in added.files


def test_explicit_lock_preserves_indirectly_used_helper(tmp_path: Path, candidate):
    indirect = GENERATED + "assertions.sh"
    frozen = compile_plan(
        tmp_path,
        "repo",
        "sha",
        {**candidate.files, indirect: "assert"},
        candidate.targets,
        locked=frozenset({indirect}),
    )
    new = apply_delta(tmp_path, frozen, _delta((START, "migrate")))
    assert new.locked == {DOCTOR, VERIFY, indirect}
    assert new.plan.locked_files == sorted(new.locked)
    with pytest.raises(ValueError):
        apply_delta(tmp_path, new, _delta((indirect, "skip"), version=2))


@pytest.mark.parametrize(
    "name",
    [
        "package.json",
        "scripts/original.sh",
        GENERATED + "../config.json",
        "/outside",
        GENERATED + "existing.sh",
        VERIFY,
        DOCTOR,
    ],
)
def test_forbidden_file_rejects_whole_delta(tmp_path: Path, candidate, name: str):
    _existing(tmp_path, GENERATED + "existing.sh", "original")
    _existing(tmp_path, "scripts/original.sh", "original")
    with pytest.raises(ValueError):
        apply_delta(tmp_path, candidate, _delta((START, "allowed"), (name, "denied")))
    assert candidate.files[START] == "start\n"
    assert candidate.plan.version == 1
    assert (tmp_path / "scripts/original.sh").read_text() == "original"


def test_managed_path_cannot_follow_links(tmp_path: Path, candidate):
    dest = tmp_path / "other"
    dest.mkdir()
    (tmp_path / ".devcontainer").symlink_to(dest, target_is_directory=True)
    with pytest.raises(ValueError):
        apply_delta(tmp_path, candidate, _delta((START, "write")))
    assert not list(dest.iterdir())


@pytest.mark.parametrize(
    "delta",
    [
        _delta(),
        _delta((START, "start\n")),
        _delta((START, "a"), (START, "b")),
        _delta((START, "a"), deletes=[START]),
        _delta(deletes=[DOCTOR]),
        _delta(deletes=[VERIFY]),
        _delta(deletes=[CONFIG]),
        _delta(deletes=[GENERATED + "missing"]),
    ],
)
def test_reject_ambiguous_or_protected_updates(tmp_path: Path, candidate, delta: Delta):
    with pytest.raises(ValueError):
        apply_delta(tmp_path, candidate, delta)


@pytest.mark.parametrize(
    "key", ["doctor", "verify", "inputs", "postCreateCommand", "postStartCommand"]
)
def test_cannot_remove_checks_inputs_or_mandatory_steps(tmp_path: Path, candidate, key: str):
    config = read_config(candidate.files[CONFIG])
    section = config if key in config else config["customizations"]["repo2box"]
    del section[key]
    with pytest.raises(ValueError):
        apply_delta(tmp_path, candidate, _delta((CONFIG, json.dumps(config))))


def test_no_goals_still_preserves_doctor(tmp_path: Path):
    c = _candidate(
        tmp_path,
        {
            "image": "node",
            "customizations": {"repo2box": {"doctor": [{"run": "curl -fsS localhost/health"}]}},
        },
        targets=[],
    )
    assert not c.targets
    with pytest.raises(ValueError):
        apply_delta(tmp_path, c, _delta((CONFIG, '{"image":"node"}')))


def test_proposal_cannot_replace_frozen_target_or_config():
    for name in [VERIFY, CONFIG]:
        proposal = PlanProposal(config={"image": "node"}, files={name: "conflict"})
        with pytest.raises(ValueError):
            from_proposal(proposal, {VERIFY: "fixed"})


@pytest.mark.parametrize("as_runtime_check", [True, False])
def test_upgrade_locks_new_checks_before_first_repair(tmp_path: Path, candidate, as_runtime_check):
    helper = GENERATED + "probe.sh"
    candidate = compile_plan(
        tmp_path, "repo", "sha", {**candidate.files, helper: "node -v"}, candidate.targets
    )
    cmd = f"bash {helper}"
    spec = UpgradeSpec(
        checks=[
            VersionCheck(
                name="node",
                run=cmd if as_runtime_check else "node -v",
                evidence="runtime path",
                expected="22",
            )
        ],
        extra_targets=[Check(run="npm test" if as_runtime_check else cmd)],
    )
    upgraded = with_upgrade(candidate, spec)
    assert candidate.plan.upgrade_spec is None
    assert upgraded.plan.upgrade_spec == spec
    assert upgraded.plan.target_refs == ["target-1", "target-2"]
    assert upgraded.targets == candidate.targets + spec.extra_targets
    assert helper not in candidate.locked
    assert upgraded.locked == candidate.locked | {helper}
    assert upgraded.plan.locked_files == sorted(upgraded.locked)
    with pytest.raises(ValueError, match="protected"):
        apply_delta(tmp_path, upgraded, _delta((helper, "changed assertion")))
    with pytest.raises(ValueError, match="protected"):
        apply_delta(tmp_path, upgraded, _delta(deletes=[helper]))
