"""In-process MCP requests and HTTP/Docker doubles. No sockets or model calls."""

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from repo2box.agent import OpenCodeAgent, opencode, tools
from repo2box.agent.prompts import prompt
from repo2box.agent_api import AgentTurn

HOST = "172.22.0.1:4444"
PEER = "172.22.0.2"


@pytest.mark.parametrize(
    "phase, can_probe, expected_tool, text",
    [
        ("targets", False, "submit_targets", "upgrade_instruction"),
        ("targets", True, "submit_targets", "upgrade_instruction"),
        ("plan", False, "submit_plan", "target_files"),
        ("plan", True, "submit_plan", "target_files"),
        ("repair", False, "submit_repair_delta", "clean rebuild"),
        ("repair", True, "submit_repair_delta", "clean rebuild"),
        ("upgrade", False, "submit_repair_delta", "upgrade_spec"),
        ("upgrade", True, "submit_repair_delta", "upgrade_spec"),
    ],
)
def test_prompt_and_phase_tools(phase, can_probe, expected_tool, text):
    context = {"schema": {"title": "示例"}, "log": "$task {untrusted}"}
    can_create = can_probe and phase == "plan"
    probe_enabled = can_create or (can_probe and phase == "repair")
    if can_create:
        context["exploration_images"] = ["python:3.12"]
    call = AsyncMock(return_value={"accepted": True})
    turn = AgentTurn(phase, context, can_probe, call)
    message = prompt(turn)
    assert json.loads(message.splitlines()[-1]) == context
    assert text in message and f"repo2box_{expected_tool}" in message
    assert ("customizations.repo2box.doctor" in message) == (phase != "targets")
    assert f"Probe tool enabled in this round: {json.dumps(probe_enabled)}" in message
    assert ("repo2box_create_exploration_sandbox" in message) == can_create

    async def exercise():
        mcp = tools._tools(turn, HOST)
        available = await mcp.list_tools()
        expected = {expected_tool, "report_needs_input"}
        if can_create:
            expected.add("create_exploration_sandbox")
        if probe_enabled:
            expected.add("run_probe_command")
        assert {t.name for t in available} == expected
        assert all(t.description for t in available)
        for forbidden in {"create_exploration_sandbox", "run_probe_command"} - expected:
            with pytest.raises(ToolError, match="Unknown tool"):
                await mcp.call_tool(forbidden, {})
        payload = {"sample": 12}
        await mcp.call_tool(expected_tool, {"payload": payload})
        call.assert_awaited_once_with(expected_tool, payload)

    asyncio.run(exercise())


def test_plan_exploration_tools_forward_arguments():
    image = "python:3.12"
    call = AsyncMock(return_value={"ok": True})
    turn = AgentTurn("plan", {"exploration_images": [image]}, True, call)

    async def exercise():
        mcp = tools._tools(turn, HOST)
        schemas = {t.name: t.inputSchema for t in await mcp.list_tools()}
        name = "create_exploration_sandbox"
        schema = schemas[name]
        assert set(schema["required"]) == {"image", "reason"}
        assert all(schema["properties"][key]["type"] == "string" for key in schema["required"])
        with pytest.raises(ToolError):
            await mcp.call_tool(name, {"image": image})
        call.assert_not_awaited()

        args = {"image": image, "reason": "Check whether the build needs system headers"}
        await mcp.call_tool(name, args)
        call.assert_awaited_once_with(name, args)
        probe = {"command": "python -m build", "working_directory": "backend"}
        await mcp.call_tool("run_probe_command", probe)
        call.assert_awaited_with("run_probe_command", probe)

    asyncio.run(exercise())


def test_mcp_streamable_http_binds_peer_host_and_round(monkeypatch):
    call = AsyncMock(return_value={"exit_code": 0})
    turn = AgentTurn("repair", {}, True, call)
    mcp = tools._tools(turn, HOST)
    monkeypatch.setattr(tools, "_tools", lambda *_: mcp)
    app = tools._endpoint(turn, HOST, PEER, "round-key")

    async def request(peer=PEER, **changes):
        headers = {
            "accept": "application/json, text/event-stream",
            "authorization": "Bearer round-key",
        }
        transport = httpx.ASGITransport(app=app, client=(peer, 4321))
        async with httpx.AsyncClient(transport=transport, base_url=f"http://{HOST}") as client:
            return await client.post(
                "/mcp",
                headers=headers | changes,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "run_probe_command", "arguments": {"command": "pwd"}},
                },
            )

    async def exercise():
        async with mcp.session_manager.run():
            assert (await request("172.22.0.3")).status_code == 403
            assert (await request(host="other")).status_code == 403
            assert (await request(origin="https://other")).status_code == 403
            assert (await request(authorization="Bearer stale")).status_code == 403
            call.assert_not_awaited()
            result = await request()
            assert result.status_code == 200 and not result.json()["result"]["isError"]
            call.assert_awaited_once_with(
                "run_probe_command", {"command": "pwd", "working_directory": "."}
            )

    asyncio.run(exercise())


@pytest.mark.parametrize("final_status", [200, 401])
def test_opencode_startup_retries_unavailable_but_not_auth_failure(monkeypatch, final_status):
    statuses = iter([503, final_status])
    pause = AsyncMock()
    monkeypatch.setattr(opencode.asyncio, "sleep", pause)

    async def check():
        transport = httpx.MockTransport(lambda req: httpx.Response(next(statuses)))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://opencode.test"
        ) as client:
            await opencode._ready(client)

    if final_status == 401:
        with pytest.raises(httpx.HTTPStatusError, match="401"):
            asyncio.run(check())
    else:
        asyncio.run(check())
    pause.assert_awaited_once()


def test_v2_separates_discovery_and_waits_for_completion(monkeypatch):
    events = []
    sessions = []

    @asynccontextmanager
    async def serve(turn, gateway, peer):
        assert gateway == "172.22.0.1" and peer == PEER
        yield {"headers": {"Authorization": f"Bearer {turn.phase}"}}

    def respond(request):
        path = request.url.path
        if path == "/api/experimental/mcp/repo2box":
            if request.method == "PUT":
                events.append(json.loads(request.content)["config"]["headers"]["Authorization"])
            else:
                assert request.method == "DELETE"
                events.append("disconnect")
            return httpx.Response(204)
        if path == "/api/session":
            body = json.loads(request.content)
            assert body["location"] == {"directory": "/workspace"}
            rules = body["permissions"]
            assert rules[0] == {"action": "*", "resource": "*", "effect": "deny"}
            assert {p["action"] for p in rules[1:]} == {"glob", "grep", "read", "repo2box_*"}
            sid = f"session-{len(sessions)}"
            sessions.append(sid)
            return httpx.Response(200, json={"data": {"id": sid}})
        events.append(path)
        if path.endswith("/prompt"):
            assert "repo2box_submit" in json.loads(request.content)["text"]
            return httpx.Response(200)
        return httpx.Response(204)

    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond), base_url="http://opencode.test"
        ) as client:
            session = opencode._Session(client, "172.22.0.1", PEER)
            for phase in ("targets", "plan", "repair", "upgrade"):
                await session.turn(AgentTurn(phase, {}, False, AsyncMock()))

    monkeypatch.setattr(opencode, "serve_tools", serve)
    asyncio.run(exercise())
    assert sessions == ["session-0", "session-1"]
    assert events == [
        event
        for phase, sid in [("targets", 0), ("plan", 1), ("repair", 1), ("upgrade", 1)]
        for event in (
            f"Bearer {phase}",
            f"/api/session/session-{sid}/prompt",
            f"/api/experimental/session/session-{sid}/wait",
            "disconnect",
        )
    ]


def test_analysis_container_boundary_and_cancel_cleanup(monkeypatch, tmp_path):
    monkeypatch.delenv("REPO2BOX_MODEL_BASE_URL", raising=False)
    monkeypatch.setenv("REPO2BOX_OPENCODE_IMAGE", "opencode:v2")
    monkeypatch.setenv("REPO2BOX_MODEL", "provider/model")
    monkeypatch.setenv("REPO2BOX_MODEL_KEY", "scoped-model-key")
    monkeypatch.setenv("UNRELATED", "sensitive")
    commands = []

    async def docker(binary, *args, env, **kwargs):
        assert binary == "docker" and "UNRELATED" not in env
        commands.append(args)
        response = b""
        if args[0] == "run":
            assert env["REPO2BOX_MODEL_KEY"] == "scoped-model-key"
            assert "scoped-model-key" not in str(args) and env["OPENCODE_PASSWORD"] not in str(args)
            assert "--cap-drop=ALL" in args and "127.0.0.1::4096" in args
            assert f"type=bind,src={tmp_path.resolve()},dst=/workspace,readonly" in args
            mount = next(arg for arg in args if arg.endswith(",dst=/etc/opencode,readonly"))
            path = Path(mount.split(",")[1].removeprefix("src=")) / "opencode.json"
            assert "scoped-model-key" not in path.read_text()
            policies = json.loads(path.read_text())["policies"]
            assert {"action": "plugin.use", "resource": "*", "effect": "deny"} in policies
        else:
            assert "REPO2BOX_MODEL_KEY" not in env and "OPENCODE_PASSWORD" not in env
        if args[0] == "inspect":
            response = json.dumps(
                {
                    "Ports": {"4096/tcp": [{"HostPort": "51234"}]},
                    "Networks": {args[-1]: {"Gateway": "172.22.0.1", "IPAddress": PEER}},
                }
            ).encode()
        return AsyncMock(returncode=0, communicate=AsyncMock(return_value=(response, b"")))

    async def exercise():
        async with OpenCodeAgent().open(tmp_path) as session:
            assert session.peer == PEER
            assert session.client.base_url.host == "127.0.0.1"
            assert session.client.base_url.port == 51234
            raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "create_subprocess_exec", docker)
    monkeypatch.setattr(opencode, "_ready", AsyncMock())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(exercise())
    name = commands[0][-1]
    assert commands[-2:] == [("rm", "--force", name), ("network", "rm", name)]
