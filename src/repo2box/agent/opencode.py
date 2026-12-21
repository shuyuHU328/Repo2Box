"""Linux Docker adapter for a single isolated OpenCode V2 server per task."""

import asyncio
import json
import os
import re
import secrets
import tempfile
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import httpx

from ..settings import load_runtime
from .api import SUBMISSIONS, AgentTurn, conversation_key
from .model_config import ModelConfig, load_model
from .prompts import prompt
from .tools import serve_tools

_TOOLS = ("read", "glob", "grep", "repo2box_*")
_MCP_PATH = "/api/experimental/mcp/repo2box"
_LOCATION = {"directory": "/workspace"}


def _config(model: str, base_url: str | None = None) -> dict:
    if base_url is None:
        provider = model.partition("/")[0]
        options = {"settings": {"apiKey": "{env:REPO2BOX_MODEL_KEY}"}}
    else:
        # An independent provider avoids built-in catalog and Responses API defaults.
        provider = "repo2box"
        options = {
            "name": "Repo2Box",
            "env": ["REPO2BOX_MODEL_KEY"],
            "package": "@opencode/ai/providers/openai-compatible",
            "settings": {"baseURL": base_url},
            "models": {"agent": {"name": model, "modelID": model}},
        }
        model = f"{provider}/agent"
    # System policy caps what a project or an agent profile can enable.
    return {
        "model": model,
        "providers": {provider: options},
        "policies": [
            {"action": "provider.use", "resource": "*", "effect": "deny"},
            {"action": "provider.use", "resource": provider, "effect": "allow"},
            {"action": "plugin.use", "resource": "*", "effect": "deny"},
            {"action": "mcp.use", "resource": "*", "effect": "deny"},
            {"action": "mcp.use", "resource": "repo2box", "effect": "allow"},
            {"action": "tool.use", "resource": "*", "effect": "deny"},
            *[{"action": "tool.use", "resource": f"{t}:*", "effect": "allow"} for t in _TOOLS],
        ],
    }


class _Session:
    def __init__(self, client: httpx.AsyncClient, gateway: str, peer: str):
        self.client = client
        self.gateway = gateway
        self.peer = peer
        self._sessions: dict[str, str] = {}

    async def _session_id(self, phase: str) -> str:
        key = conversation_key(phase)
        if key not in self._sessions:
            tools = (f"repo2box_{SUBMISSIONS[phase]}",) if phase == "summary" else _TOOLS
            body = {
                "location": _LOCATION,
                "permissions": [
                    {"action": "*", "resource": "*", "effect": "deny"},
                    *[{"action": t, "resource": "*", "effect": "allow"} for t in tools],
                ],
            }
            response = await self.client.post("/api/session", json=body)
            session_id = response.raise_for_status().json()["data"]["id"]
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", session_id):
                raise RuntimeError("Unexpected OpenCode session identifier")
            self._sessions[key] = session_id
        return self._sessions[key]

    async def turn(self, turn: AgentTurn) -> None:
        async with serve_tools(turn, self.gateway, self.peer) as connection:
            # A new endpoint and bearer token replace the previous round's credentials.
            response = await self.client.put(_MCP_PATH, json={"config": connection})
            response.raise_for_status()
            sid = await self._session_id(turn.phase)
            queued = await self.client.post(
                f"/api/session/{sid}/prompt", json={"text": prompt(turn)}
            )
            queued.raise_for_status()
            # Acknowledging a prompt only enqueues it. The engine independently requires
            # a validated submission through AgentTurn.call, never text from the model.
            finished = await self.client.post(f"/api/experimental/session/{sid}/wait")
            finished.raise_for_status()
            if finished.status_code != 204:
                raise RuntimeError("Incompatible OpenCode V2 wait response")
            (await self.client.delete(_MCP_PATH)).raise_for_status()


async def _docker(*args: str, extra_env: dict[str, str] | None = None) -> str:
    allowed = {
        "PATH",
        "HOME",
        "XDG_RUNTIME_DIR",
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "DOCKER_CONFIG",
        "DOCKER_CERT_PATH",
        "DOCKER_TLS_VERIFY",
    }
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    child = await asyncio.create_subprocess_exec(
        "docker",
        *args,
        env=env | (extra_env or {}),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _ = await child.communicate()
    except asyncio.CancelledError:
        with suppress(ProcessLookupError):
            child.kill()
        await child.communicate()
        raise
    if child.returncode:
        raise RuntimeError(f"OpenCode docker {args[0]} exited with status {child.returncode}")
    return stdout.decode().strip()


@asynccontextmanager
async def _cleanup(*args: str):
    try:
        yield
    except BaseException:
        # A failed or interrupted create may leave no resource to remove.
        with suppress(Exception):
            await _docker(*args)
        raise
    else:
        await _docker(*args)


async def _ready(client: httpx.AsyncClient) -> None:
    # The caller's task deadline covers startup, analysis, probes and repairs.
    while True:
        try:
            response = await client.get("/api/info")
        except httpx.TransportError:
            pass
        else:
            # The V2 HTTP listener can come up before the server is ready.
            if response.status_code != 503:
                response.raise_for_status()
                return
        await asyncio.sleep(0.2)


class OpenCodeAgent:
    """Start only when the engine requests model participation."""

    def __init__(self, *, image: str | None = None, model: ModelConfig | None = None):
        self.image = load_runtime().opencode.image if image is None else image
        self.model = model
        if not self.image or self.image.startswith("-"):
            raise ValueError("Invalid OpenCode image")

    @asynccontextmanager
    async def open(self, source: Path):
        image = self.image
        model, key, base_url = load_model(self.model)
        if "," in str(source.resolve()):
            raise ValueError("Invalid analysis mount path")

        name = "repo2box-analysis-" + secrets.token_hex(10)
        password = secrets.token_urlsafe(32)
        with tempfile.TemporaryDirectory(prefix="repo2box-config-") as tmp:
            config = Path(tmp) / "opencode.json"
            config.write_text(json.dumps(_config(model, base_url)), encoding="utf-8")
            async with _cleanup("network", "rm", name):
                await _docker("network", "create", name)
                async with _cleanup("rm", "--force", name):
                    await _docker(
                        "run",
                        "--detach",
                        "--name",
                        name,
                        "--network",
                        name,
                        "--publish",
                        "127.0.0.1::4096",
                        "--cap-drop=ALL",
                        "--security-opt=no-new-privileges",
                        "--user",
                        f"{os.getuid()}:{os.getgid()}",
                        "--workdir",
                        _LOCATION["directory"],
                        "--mount",
                        f"type=bind,src={source.resolve()},dst=/workspace,readonly",
                        "--mount",
                        f"type=bind,src={tmp},dst=/etc/opencode,readonly",
                        "--env",
                        "HOME=/tmp",
                        "--env",
                        "OPENCODE_DISABLE_PROJECT_CONFIG=1",
                        "--env",
                        "OPENCODE_DISABLE_CLAUDE_CODE=1",
                        "--env",
                        "OPENCODE_PASSWORD",
                        "--env",
                        "REPO2BOX_MODEL_KEY",
                        image,
                        "serve",
                        "--hostname",
                        "0.0.0.0",
                        "--port",
                        "4096",
                        extra_env={"OPENCODE_PASSWORD": password, "REPO2BOX_MODEL_KEY": key},
                    )
                    raw = await _docker("inspect", "--format", "{{json .NetworkSettings}}", name)
                    network = json.loads(raw)
                    port = int(network["Ports"]["4096/tcp"][0]["HostPort"])
                    bridge = network["Networks"][name]
                    async with httpx.AsyncClient(
                        base_url=f"http://127.0.0.1:{port}",
                        auth=("opencode", password),
                        trust_env=False,
                        timeout=None,
                    ) as client:
                        await _ready(client)
                        yield _Session(client, bridge["Gateway"], bridge["IPAddress"])
