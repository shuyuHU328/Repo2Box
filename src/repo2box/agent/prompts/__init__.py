"""Load the model instructions and MCP descriptions from the packaged resources."""

import json
import tomllib
from importlib.resources import files
from string import Template

from ...agent_api import SUBMISSIONS, AgentTurn


def _resource(name: str) -> str:
    return files(__package__).joinpath(name).read_text(encoding="utf-8").strip()


def tool_descriptions() -> dict[str, str]:
    return tomllib.loads(_resource("tools.toml"))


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
    return Template(_resource("repository.md")).substitute(
        depth=tree["max_depth"], tree="\n".join([root, *render(".")]), keys="\n".join(keys)
    )


def prompt(turn: AgentTurn) -> str:
    submission = SUBMISSIONS[turn.phase]
    context = turn.context.copy()
    repository = context.pop("repository", None)
    task = _resource(f"{turn.phase}.md")
    if turn.phase == "plan" and turn.can_probe:
        task += "\n\n" + _resource("exploration.md")
    return Template(_resource("common.md")).substitute(
        submission=submission,
        task=task,
        config="" if turn.phase == "targets" else _resource("devcontainer.md"),
        can_probe=json.dumps(turn.can_probe and turn.phase in {"plan", "repair"}),
        repository=_repository(repository) if repository else "",
        context=json.dumps(context, ensure_ascii=False),
    )
