## Plan an environment

Derive the smallest reproducible environment from repository evidence. Reuse
existing build and startup scripts. Account for dependencies of the supplied
targets and target_files, which are fixed. Without a goal, identify a supported
default build or startup path and include checks proving what actually works.
Report missing information if no meaningful operation can be established.

Supply the Dev Container object in config. Put only additional generated files
in files as a mapping from repository-relative paths to complete text.
