"""Compilation of installations shared by all workspaces of one release."""

import json

import pytest

from repo2box.planning import CONFIG, compile_plan
from repo2box.prebuild import RECIPE, PrebuildProposal, eligible, promote


@pytest.fixture
def project(tmp_path):
    config = {
        "postCreateCommand": "pip install -r requirements.txt && mkdir state",
        "postStartCommand": "start",
        "customizations": {
            "repo2box": {
                "doctor": [{"run": "ready"}],
                "verify": [{"run": "python -m unittest"}],
            }
        },
    }
    (tmp_path / "requirements.txt").write_text("example==1.0")
    (tmp_path / CONFIG).parent.mkdir()

    def build(**updates):
        if "build" not in updates:
            updates["image"] = "python:3.12-slim"
        (tmp_path / CONFIG).write_text(json.dumps({**config, **updates}))
        return compile_plan(tmp_path, "repo", "abc", {}, None)

    return build


def split(**updates):
    return PrebuildProposal(
        shared={
            "files": ["requirements.txt"],
            "run": "pip install -r requirements.txt",
            "env": {"PATH": "/opt/tools/bin:$PATH"},
            "post_create": "mkdir state",
            "doctor": 'python -c "import example"',
            **updates,
        },
        reason="Keep project data private to each workspace",
    )


def test_promote_preserves_original_checks_and_only_copies_inputs(tmp_path, project):
    old = project()
    new = promote(tmp_path, old, split())
    assert new.plan.setup == "mkdir state"
    assert new.plan.startup == old.plan.startup
    assert new.targets == old.targets and new.plan.doctor[:-1] == old.plan.doctor
    assert new.plan.doctor[-1].run == 'python -c "import example"'
    assert old.files[CONFIG] == (tmp_path / CONFIG).read_text()
    assert not (tmp_path / RECIPE).exists()
    assert new.plan.image.dockerfile == RECIPE and new.plan.image.context == "."
    lines = new.files[RECIPE].splitlines()
    assert lines[:3] == [
        "FROM python:3.12-slim",
        'COPY ["requirements.txt", "/opt/repo2box/deps/requirements.txt"]',
        "ENV PATH=/opt/tools/bin:$PATH",
    ]
    assert json.loads(lines[3].removeprefix("RUN "))[2].endswith("pip install -r requirements.txt")
    assert "mkdir state" not in new.files[RECIPE]
    assert "/workspace" not in new.files[RECIPE]


def test_extend_existing_dockerfile_in_its_own_context(tmp_path, project):
    (tmp_path / ".devcontainer/Dockerfile").write_text("FROM python:3.12\nUSER 0\n")
    old = project(build={"dockerfile": "Dockerfile"})
    with pytest.raises(ValueError, match="ordinary"):
        promote(tmp_path, old, split())
    (tmp_path / ".devcontainer/requirements.txt").write_text("example==1.0")
    updated = promote(tmp_path, old, split(post_create=None))
    assert updated.files[".devcontainer/Dockerfile"].startswith("FROM python:3.12\nUSER 0\nCOPY ")
    assert updated.plan.setup is None
    assert "postCreateCommand" not in json.loads(updated.files[CONFIG])


@pytest.mark.parametrize(
    "name",
    [
        ".",
        "..",
        "/absolute",
        "../outside",
        "requirements*.txt",
        ".env",
        "link",
        "sensitive",
        "ok\nRUN bad",
        "empty-dir",
        ".git/config",
    ],
)
def test_unshareable_inputs_are_rejected(tmp_path, project, name):
    (tmp_path / "link").symlink_to("requirements.txt")
    (tmp_path / ".env").write_text("data")
    (tmp_path / "empty-dir").mkdir()
    (tmp_path / "sensitive").write_text("api_key = confidential")
    with pytest.raises(ValueError):
        promote(tmp_path, project(), split(files=[name]))


def test_opt_out_private_setup_and_generated_file_collision(tmp_path, project):
    old = project()
    assert promote(tmp_path, old, PrebuildProposal(shared=None, reason="private state")) is old
    assert not eligible(
        tmp_path,
        project(
            customizations={
                "repo2box": {
                    "inputs": [{"name": "REGISTRY", "description": "private package credentials"}]
                }
            }
        ),
    )
    assert not eligible(tmp_path, project(postCreateCommand="export SECRET=privatevalue"))
    (tmp_path / RECIPE).parent.mkdir()
    (tmp_path / RECIPE).write_text("existing project file")
    assert not eligible(tmp_path, old)


def test_cannot_leave_same_install_or_inject_an_instruction(tmp_path, project):
    old = project()
    with pytest.raises(ValueError, match="Remove"):
        promote(tmp_path, old, split(post_create=old.plan.setup))
    with pytest.raises(ValueError):
        promote(tmp_path, old, split(env={"PATH": "/usr/bin\nCOPY . /workspace"}))
