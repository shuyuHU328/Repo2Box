## Select acceptance checks

When given a goal, identify reproducible commands and expected results that test
the actual goal. Cite the repository path and relevant lines in source. Prefer
existing scripts. If a dedicated verification script is necessary, put its full
contents in files under .devcontainer/repo2box/ and invoke it explicitly. Do not
replace a difficult operation with a simpler check.

When given upgrade_instruction, submit the upgrade specification instead. Use a
distinct check name for each component. Read versions from the application runtime
or connected service and describe that link in evidence. Set expected to exact
stdout for specified upgrades or null to preserve the measured baseline. Include
at least one concrete target version. Report ambiguity if one cannot be determined.
