from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

EXPECTED_TOOLS = {
    "txtflow_doctor",
    "txtflow_preview_message",
    "txtflow_send_message",
    "txtflow_get_message",
    "txtflow_wait_for_message",
}


async def _handshake_scenario() -> None:
    console_script = Path(sys.executable).with_name("txtflow-mcp")
    if console_script.exists():
        command, args = str(console_script), []
    else:
        command, args = sys.executable, ["-m", "txtflow_cli.mcp_server"]
    params = StdioServerParameters(
        command=command,
        args=args,
        env={
            "TXTFLOW_BASE_URL": "",
            "TXTFLOW_API_KEY": "",
            "TXTFLOW_READ_ONLY": "",
            "TXTFLOW_ALLOW_INSECURE_HTTP": "",
        },
    )
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            init = await session.initialize()
            assert init.server_info.name == "txtflow"
            assert init.server_info.version == "0.1.0"

            tools = await session.list_tools()
            by_name = {tool.name: tool for tool in tools.tools}
            assert set(by_name) == EXPECTED_TOOLS
            assert by_name["txtflow_send_message"].annotations.read_only_hint is False
            assert by_name["txtflow_send_message"].annotations.destructive_hint is True
            assert by_name["txtflow_send_message"].annotations.idempotent_hint is True
            assert by_name["txtflow_send_message"].annotations.open_world_hint is True
            assert by_name["txtflow_send_message"].annotations.title == "Send TxtFlow SMS"
            for name in (
                "txtflow_doctor",
                "txtflow_preview_message",
                "txtflow_get_message",
                "txtflow_wait_for_message",
            ):
                annotations = by_name[name].annotations
                assert annotations.read_only_hint is True
                assert annotations.destructive_hint is False
                assert annotations.title

            preview = await session.call_tool(
                "txtflow_preview_message",
                {
                    "to": "+1 (555) 010-0001",
                    "body": "Hello",
                    "idempotency_key": "k1",
                },
            )
            assert preview.is_error is False
            assert json.loads(preview.content[0].text) == {
                "to": "+15550100001",
                "body": "Hello",
                "characters": 5,
                "idempotencyKey": "k1",
                "deviceId": None,
                "metadata": None,
            }

            bad_preview = await session.call_tool(
                "txtflow_preview_message",
                {"to": "123", "body": "Hello", "idempotency_key": "k1"},
            )
            assert bad_preview.is_error is True
            assert "7 to 15 digits" in bad_preview.content[0].text

            template_preview = await session.call_tool(
                "txtflow_preview_message",
                {"to": "+15550100001", "body": "Hi [name] secret 998877", "idempotency_key": "k1"},
            )
            assert template_preview.is_error is True
            assert "exact preview is impossible" in template_preview.content[0].text
            assert "998877" not in template_preview.content[0].text

            missing_env_send = await session.call_tool(
                "txtflow_send_message",
                {
                    "to": "+15550100001",
                    "body": "Hello",
                    "idempotency_key": "k1",
                },
            )
            assert missing_env_send.is_error is True
            assert "Missing required configuration" in missing_env_send.content[0].text

            doctor = await session.call_tool("txtflow_doctor", {})
            assert doctor.is_error is False
            report = json.loads(doctor.content[0].text)
            assert report["ok"] is False
            assert report["config"]["ok"] is False
            assert report["health"]["skipped"] is True


def test_stdio_server_handshake_tools_preview_and_safe_errors() -> None:
    asyncio.run(asyncio.wait_for(_handshake_scenario(), timeout=30))
