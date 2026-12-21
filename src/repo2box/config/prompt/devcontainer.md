## Supported Dev Container configuration

The main file is .devcontainer/devcontainer.json. New auxiliary files must be
under .devcontainer/repo2box/. Invoke helper scripts through an interpreter.

- Choose exactly one of image or build. A build requires dockerfile and accepts
  context. Both paths are relative to .devcontainer/. Use context ".." for the
  repository root. Prefer a Dockerfile for repeatable tool and dependency
  installation. Copy only manifests and lockfiles, install outside /workspace
  (for example in /opt/venv) and make the result visible to the application.
  Leave /workspace empty for later source injection. Never copy an entire
  checkout, credentials, user data or database state into a shared image.
- Optional workspaceFolder must be /workspace or an existing directory below it.
- Omit postCreateCommand when nothing remains to initialize. Otherwise keep
  only instance-specific work there (such as linking local dependencies, or
  steps needing private inputs or the complete checkout). Never reinstall
  dependencies already in the image. Include a cheap doctor check confirming
  the project can access the installed dependencies from workspaceFolder.
  Use a postStartCommand string for per-instance startup. Startup must wait for readiness and return
  with services still running.
- Optional customizations.repo2box.doctor and customizations.repo2box.verify are
  arrays of checks. Each has a run command string and may include expect_stdout
  for an exact match. If the expectation omits the final newline, one trailing
  newline in actual output is optional. Use read-only doctor checks.
  In doctor, set service to a service name only for an independent connection
  check after postStartCommand. Use artifact for a nonempty build output file
  relative to workspaceFolder. Keep verification commands reproducible.
- Optional customizations.repo2box.inputs is an array. Each input needs a name
  and description. Optional fields are required and secret (booleans), scope
  ("user" or "project") and stages (a list drawn from "setup", "startup",
  "doctor", "verify"). Limit access to necessary stages. Never include values.
