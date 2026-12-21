"""Serializable contracts. Credentials only travel in the caller's inputs mapping."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .sandbox.runtime import ImageRef, ImageSpec

MAX_TEXT_CHARS = 16384
Text = Annotated[str, Field(min_length=1, max_length=MAX_TEXT_CHARS, pattern=r"\S")]
Stage = Literal["setup", "startup", "doctor", "verify"]
Verdict = Literal["block", "unknown", "pass"]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Input(Model):
    name: str = Field(pattern=r"^[A-Za-z_][A-Za-z_0-9]*$")
    description: Text
    required: bool = True
    secret: bool = True
    scope: Literal["user", "project"] = "project"
    stages: list[Stage] = Field(default_factory=lambda: ["setup"], min_length=1)


class Check(Model):
    run: Text
    expect_stdout: str | None = None
    # Diagnostic-only checks count towards readiness only when explicitly identified.
    service: str | None = None
    artifact: str | None = None
    source: str = ""


class Settings(Model):
    inputs: list[Input] = []
    doctor: list[Check] = []
    verify: list[Check] = []


class VersionCheck(Model):
    name: Text
    run: Text = Field(
        description=(
            "Measure the version actually used in each environment. Print the observed "
            "version and exit zero even on older versions. Do not assert the target here."
        )
    )
    evidence: Text = Field(description="How this command identifies the runtime used by the app")
    expected: Annotated[Text, StringConstraints(strip_whitespace=True)] | None = Field(
        description="Target version, ignoring surrounding whitespace. Null to keep baseline."
    )


class UpgradeSpec(Model):
    checks: list[VersionCheck] = Field(min_length=1)
    extra_targets: list[Check] = []

    @model_validator(mode="after")
    def validate_names(self):
        if len({c.name for c in self.checks}) != len(self.checks):
            raise ValueError("Duplicate component names")
        if all(c.expected is None for c in self.checks):
            raise ValueError("Specify at least one target version")
        return self


class TargetProposal(Model):
    targets: list[Check] = Field(min_length=1)
    files: dict[str, str] = {}


class PlanProposal(Model):
    config: dict
    files: dict[str, str] = {}


class FileUpdate(Model):
    path: Text
    content: str


class Delta(Model):
    base_version: int = Field(ge=1)
    updates: list[FileUpdate] = []
    deletes: list[str] = []
    reason: Text


class Gap(Model):
    reason: Text
    missing: list[Text] = Field(min_length=1)


class Plan(Model):
    repo: str
    commit: str
    version: int = 1
    image: ImageSpec
    cwd: str
    setup: str | None
    startup: str | None
    inputs: list[Input]
    doctor: list[Check]
    target_refs: list[str]
    file_hashes: dict[str, str]
    source_hashes: dict[str, str | None]
    locked_files: list[str] = []
    upgrade_spec: UpgradeSpec | None = None


class Step(Model):
    phase: str
    command: str
    passed: bool
    exit_code: int | None
    seconds: float
    stdout: str
    stderr: str
    error: str | None = None
    log_path: str | None = None
    truncated: bool = False


class Report(Model):
    mode: str
    version: int
    sandbox_image: ImageRef
    steps: list[Step]
    operations: list[str]
    versions: dict[str, str | None]
    targets: dict[str, Literal["passed", "failed", "not_run"]]

    @property
    def passed(self) -> bool:
        return all(s.passed for s in self.steps if s.phase != "version") and all(
            status == "passed" for status in self.targets.values()
        )


class Result(Model):
    status: Literal["completed", "needs_input", "failed"]
    summary: str
    output_dir: str
    reusable: bool = False
    verified_operations: list[str] = []
    missing: list[str] = []
    reports: list[str] = []
    repairs: int = 0
    recommendation: Verdict | None = None
    image: ImageRef | None = None
    manifest: dict[str, str] = {}
    experience_digest: str | None = None
    elapsed_seconds: float = 0


class NeedsInput(Exception):
    def __init__(self, reason: str, missing: list[str]):
        super().__init__(reason)
        self.missing = missing
