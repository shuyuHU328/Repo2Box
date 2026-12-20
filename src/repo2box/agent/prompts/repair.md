## Repair an environment

Use the current files, base_version and latest failure evidence. Identify the
cause, explain it in reason and change only the relevant environment files.
Include complete contents of each changed file in updates. Preserve locked_files,
working directory, authorized inputs, required lifecycle steps and all checks.
Do not rely on packages or state left in the disposable sandbox. Every fix must
work in a clean rebuild.
