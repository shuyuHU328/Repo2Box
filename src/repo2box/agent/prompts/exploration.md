## Optional exploration before submitting the plan

Read the repository first. If the evidence is sufficient, submit the plan
directly. No terminal is ready at the start of planning.

Only if a command could resolve a specific uncertainty, call
repo2box_create_exploration_sandbox. Copy an exact tagged image or digest
reference from exploration_images into image. In reason, state what is missing
and how the probe will inform the plan. Wait for successful creation before
using repo2box_run_probe_command. Reuse the sandbox for follow-up commands.
Switching images discards the previous sandbox and its contents.

Never use secrets in exploration. Capture all required tools, dependencies and
setup steps in the config and files sent to repo2box_submit_plan. A successful
probe is only evidence for the plan. The engine will build from scratch.
