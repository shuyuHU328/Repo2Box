"""Render the active prompt templates and validate MCP tool descriptions."""

import json
from string import Template

from ..settings import load_toml, read_prompt
from .api import SUBMISSIONS, AgentTurn


def _resource(name: str) -> str:
    text = read_prompt(name).strip()
    if not text:
        raise ValueError(f"Empty prompt/{name}")
    return text


def _render(name: str, **values) -> str:
    template = Template(_resource(name))
    try:
        return template.substitute(values)
    except KeyError as exc:
        raise ValueError(f"Unknown placeholder in prompt/{name}: ${exc.args[0]}") from None
    except ValueError as exc:
        raise ValueError(f"Invalid template in prompt/{name}: {exc}") from None


def tool_descriptions() -> dict[str, str]:
    descriptions = load_toml("prompt/tools.toml")
    expected = {"submit", "report_needs_input", "create_exploration_sandbox", "run_probe_command"}
    if unexpected := descriptions.keys() - expected:
        raise ValueError(f"Unknown tool in prompt/tools.toml: {min(unexpected)}")
    for key in expected:
        value = descriptions.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Expected nonempty description for {key} in prompt/tools.toml")
    return descriptions


def _escape(path: str) -> str:
    # A filename containing a newline must not create a new line of instructions.
    return json.dumps(path, ensure_ascii=False)[1:-1]


def _repository(data: dict) -> str:
    tree = data["tree"]
    omitted = set(tree["omitted_in"])
    children: dict[str, list[str]] = {}
    for path in tree["entries"]:
        parent = path.rstrip("/").rpartition("/")[0]
        children.setdefault(parent + "/" if parent else ".", []).append(path)

    def render(parent: str, prefix: str = ""):
        items = children.get(parent, [])
        for i, path in enumerate(items):
            last = i == len(items) - 1
            name = path.removeprefix(parent) if parent != "." else path
            marker = " …" if path in omitted else ""
            yield prefix + ("└── " if last else "├── ") + _escape(name) + marker
            if path.endswith("/"):
                yield from render(path, prefix + ("    " if last else "│   "))

    root = ". …" if "." in omitted else "."
    keys = ["- " + _escape(path) for path in data["index"]]
    if data["truncated"]:
        keys.append("…")
    return _render(
        "repository.md",
        depth=tree["max_depth"],
        tree="\n".join([root, *render(".")]),
        keys="\n".join(keys),
    )


def prompt(turn: AgentTurn) -> str:
    submission = SUBMISSIONS[turn.phase]
    context = turn.context.copy()
    repository = context.pop("repository", None)
    if turn.phase == "summary":
        context.pop("needs_input_schema", None)
        return _render(
            "summary.md", submission=submission, context=json.dumps(context, ensure_ascii=False)
        )
    task = _resource(f"{turn.phase}.md")
    if turn.phase == "plan" and turn.can_probe:
        task += "\n\n" + _resource("exploration.md")
    return _render(
        "common.md",
        submission=submission,
        task=task,
        config="" if turn.phase == "targets" else _resource("devcontainer.md"),
        can_probe=json.dumps(turn.can_probe and turn.phase in {"plan", "repair"}),
        repository=_repository(repository) if repository else "",
        context=json.dumps(context, ensure_ascii=False),
    )
