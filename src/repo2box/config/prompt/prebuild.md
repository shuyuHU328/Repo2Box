## Separate reusable installation from instance initialization

Review the supplied setup using repository evidence. The engine preserves the
existing image or Dockerfile, startup, inputs, checks and acceptance targets.
Return shared=null and explain why if no installation can safely move, the
installation requires credentials, or equivalence is uncertain.

Otherwise return shared with these fields:

- files: only non-sensitive dependency manifests and lockfiles. Each path must
  be an exact file relative to build_context. No directories, globs or links.
- run: a POSIX shell script for the build, starting in install_root. Files
  are copied there with relative paths intact. No workspace, services, secrets,
  user data, source tree or interactive session is available. Do not use Docker
  instructions. Preserve all relevant version pins and leave /workspace empty.
- env: optional path variables set before installation, e.g. PATH with
  /opt/venv/bin:$PATH. Never put secrets in env.
- post_create: remaining per-instance shell command in workspaceFolder, or null.
  Preserve local initialization. A local dependency directory may be linked
  from install_root if the project supports it. Never repeat the installation.
- doctor: a quick read-only shell command run from the project directory that
  fails when the installed tool or library is unavailable to the project.

Explain the split in reason. If the source already contains a Dockerfile, only
propose work that can be safely appended to its final stage.
