# SPDX-License-Identifier: MIT
"""Discover and call RecastRoom MCP tools through a real stdio subprocess."""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

import anyio
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import CallToolResult

from openjutsu.developer_client import DEFAULT_DEVELOPER_BASE_URL


def _field(model: Any, snake_name: str, camel_name: str) -> Any:
    return getattr(model, snake_name, None) or getattr(model, camel_name)


def _environment(server: str) -> dict[str, str]:
    return {"PATH": os.environ.get("PATH", ""), "RECASTROOM_SERVER": server} | (
        {"PYTHONPATH": os.environ["PYTHONPATH"]} if "PYTHONPATH" in os.environ else {}
    )


async def _flow(session: ClientSession) -> dict[str, Any]:
    initialized = await session.initialize()
    listing = await session.list_tools()
    result = await session.call_tool("recastroom_health", {})
    assert isinstance(result, CallToolResult)
    structured = _field(result, "structured_content", "structuredContent")
    if not isinstance(structured, dict) or not structured.get("ok"):
        raise RuntimeError("MCP_HEALTH_FAILED")
    initialize = initialized.model_dump(mode="json", exclude_none=True)
    initialize["protocolVersion"] = initialize.pop("protocol_version", None)
    initialize["serverInfo"] = initialize.pop("server_info", None)
    return {"initialize": initialize, "tools": sorted(t.name for t in listing.tools),
            "health": structured["data"]}


def main() -> int:
    """Run one real MCP discovery/status session against the local server."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--server",
                        default=os.environ.get("RECASTROOM_SERVER", DEFAULT_DEVELOPER_BASE_URL))
    args = parser.parse_args()
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "openjutsu.mcp_server", "--server", args.server,
              "--timeout", str(args.timeout)], env=_environment(args.server),
    )

    async def connected() -> dict[str, Any]:
        async with stdio_client(parameters) as (read, write):
            async with ClientSession(read, write) as session:
                return await _flow(session)

    try:
        receipt = anyio.run(connected)
        assert "recastroom_list_events" in receipt["tools"]
        assert receipt["initialize"]["serverInfo"]["name"] == "recastroom_mcp"
    except Exception:
        print(json.dumps({"error": {"code": "MCP_SESSION_FAILED",
                                    "message": "Start the local server, then retry MCP discovery."}}),
              file=sys.stderr)
        return 2
    print(json.dumps(receipt, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
