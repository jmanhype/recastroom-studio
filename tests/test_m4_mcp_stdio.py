# SPDX-License-Identifier: MIT
"""Real packaged stdio executable proof for the RecastRoom MCP server."""
from __future__ import annotations

from pathlib import Path
import sys

import anyio
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from test_m1_resolution import _workspace
from test_m4_cli import assert_public_output
from test_m4_mcp_tools import (
    EXPECTED_TOOLS,
    initialize_receipt,
    model_field,
    receipt_path,
    write_receipt,
)
from tools.foundation_runtime import FoundationServer, child_environment, free_loopback_port


def test_packaged_mcp_stdio_executable_supports_discovery_and_calls(tmp_path) -> None:
    executable = Path(sys.executable).with_name("recastroom-mcp")
    assert executable.is_file(), "install the worktree package before running this proof"

    store, scene_id, *character = _workspace(tmp_path)
    server = FoundationServer(
        free_loopback_port(), store.root, tmp_path / "stdio-api-server.log", test_lifespan="off"
    )
    server.start()

    async def subprocess_session() -> dict:
        parameters = StdioServerParameters(
            command=str(executable),
            args=[],
            env=child_environment(store.root) | {"RECASTROOM_SERVER": server.base_url},
        )
        async with stdio_client(parameters) as (read, write):
            async with ClientSession(read, write) as session:
                initialized = await session.initialize()
                listing = await session.list_tools()
                health = await session.call_tool("recastroom_health", {})
                payload = model_field(health, "structured_content", "structuredContent")
                assert isinstance(payload, dict)
                assert payload["ok"] is True
                assert payload["data"]["ok"] is True
                assert payload["data"]["backend"] == "dry_run"
                return {
                    "schema_version": 1,
                    "transport": "stdio_subprocess",
                    "executable": executable.name,
                    "initialize": initialize_receipt(initialized),
                    "tools": [tool.name for tool in listing.tools],
                    "health": payload,
                }

    try:
        receipt = anyio.run(subprocess_session)
    finally:
        server.stop()

    assert tuple(sorted(receipt["tools"])) == tuple(sorted(EXPECTED_TOOLS))
    assert isinstance(receipt["initialize"]["protocolVersion"], str)
    assert receipt["initialize"]["serverInfo"]["name"] == "recastroom_mcp"
    assert_public_output(str(receipt))
    write_receipt(receipt_path("mcp-stdio-receipt.json"), receipt)
