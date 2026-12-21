## Select acceptance checks

When given a goal, identify reproducible commands and expected results that test
the actual goal. Cite the repository path and relevant lines in source. Prefer
existing scripts. If a dedicated verification script is necessary, put its full
contents in files under .devcontainer/repo2box/ and invoke it explicitly. Do not
replace a difficult operation with a simpler check.

When given upgrade_instruction, submit an upgrade specification. Use a distinct
check name for each component. The engine runs the same command on the original
and upgraded environments, then compares the two observations.

- When baseline_checks are provided, reuse the exact component name for any
  new target of the same component. Leave unrelated checks out of the request.
  The engine carries them forward with their previously verified constraints.
- Measure the runtime used by the application, the connected service, or the
  compiler selected by the build system. Explain that link in evidence.
- Print only the observed version at the requested precision and exit zero on
  every successful measurement, including older versions. For a major upgrade,
  an old installation might print 13 and the new one 14. Never hard-code the
  answer, filter for the target, or fail because the observed version differs.
- Put the desired version only in expected, without a trailing newline. Use null
  to preserve a component's measured version. Specify at least one target.

If version_failures is provided, resubmit the full previous_spec with corrected
run and evidence fields for the failed measurements only. Keep all check names,
order, expected values, extra_targets and successful checks unchanged. Report
missing information if the version cannot be measured reliably.
