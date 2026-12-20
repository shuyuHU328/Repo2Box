"""A short-lived, authenticated Streamable HTTP endpoint per OpenCode turn."""

import asyncio
import secrets
import socket
from contextlib import asynccontextmanager, nullcontext

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from .api import SUBMISSIONS, AgentTurn
from .prompts import tool_descriptions


def _tools(turn: AgentTurn, host: str) -> FastMCP:
    mcp = FastMCP(
        "repo2box",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(allowed_hosts=[host]),
    )
    descriptions = tool_descriptions()

    async def submit(payload: dict) -> dict:
        return await turn.call(SUBMISSIONS[turn.phase], payload)

    async def report_needs_input(payload: dict) -> dict:
        return await turn.call("report_needs_input", payload)

    async def create_exploration_sandbox(image: str, reason: str) -> dict:
        return await turn.call("create_exploration_sandbox", {"image": image, "reason": reason})

    async def run_probe_command(command: str, working_directory: str = ".") -> dict:
        return await turn.call(
            "run_probe_command", {"command": command, "working_directory": working_directory}
        )

    mcp.add_tool(submit, name=SUBMISSIONS[turn.phase], description=descriptions["submit"])
    if turn.phase == "summary":
        return mcp
    mcp.add_tool(report_needs_input, description=descriptions["report_needs_input"])
    if turn.can_probe and turn.phase == "plan":
        mcp.add_tool(
            create_exploration_sandbox, description=descriptions["create_exploration_sandbox"]
        )
    if turn.can_probe and turn.phase in {"plan", "repair"}:
        mcp.add_tool(run_probe_command, description=descriptions["run_probe_command"])
    return mcp


def _endpoint(turn: AgentTurn, host: str, peer: str, token: str):
    app = _tools(turn, host).streamable_http_app()
    expected = f"Bearer {token}".encode()

    async def guarded(scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope["headers"])
            if (
                scope["client"][0] != peer
                or headers.get(b"host") != host.encode()
                or b"origin" in headers
                or not secrets.compare_digest(headers.get(b"authorization", b""), expected)
            ):
                await send({"type": "http.response.start", "status": 403, "headers": []})
                await send({"type": "http.response.body", "body": b""})
                return
        await app(scope, receive, send)

    return guarded


class _Server(uvicorn.Server):
    # Repo2Box owns process signals and task cancellation, including when used as a library.
    def capture_signals(self):
        return nullcontext()


@asynccontextmanager
async def serve_tools(turn: AgentTurn, gateway: str, peer: str):
    """Bind only the host-side address of this task's Linux Docker bridge."""
    token = secrets.token_urlsafe(32)
    with socket.socket() as listener:
        listener.bind((gateway, 0))
        host = f"{gateway}:{listener.getsockname()[1]}"
        config = uvicorn.Config(
            _endpoint(turn, host, peer, token),
            interface="asgi3",
            ws="none",
            proxy_headers=False,
            access_log=False,
            log_config=None,
            lifespan="on",
            timeout_graceful_shutdown=2,
        )
        server = _Server(config)
        running = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            while not server.started:
                if running.done():
                    await running
                    raise RuntimeError("Repo2Box MCP failed to start")
                await asyncio.sleep(0.01)
            yield {
                "type": "remote",
                "url": f"http://{host}/mcp",
                "headers": {"Authorization": f"Bearer {token}"},
                "oauth": False,
                "codemode": False,
            }
        finally:
            server.should_exit = True
            await running
