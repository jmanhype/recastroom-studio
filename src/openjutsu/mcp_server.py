# SPDX-License-Identifier: MIT
"""Public-safe local stdio MCP tools for the RecastRoom developer API."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import uuid
from collections.abc import Callable
from typing import Annotated, Any, Literal

from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field

from openjutsu.api_contracts import assert_public_payload
from openjutsu.developer_client import (
    DEFAULT_DEVELOPER_BASE_URL,
    DeveloperClient,
    DeveloperClientError,
)

try:
    from mcp.server.fastmcp import FastMCP
except ModuleNotFoundError:  # MCP SDK 2.x renamed FastMCP to MCPServer.
    from mcp.server.mcpserver import MCPServer as FastMCP

ProjectId = Annotated[
    str, Field(min_length=1, max_length=128, description="Existing RecastRoom project identifier.")
]
ReadAnnotations = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
WriteAnnotations = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
IdempotentWriteAnnotations = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)


class MCPToolError(BaseModel):
    """Stable structured error returned inside a successful MCP tool result."""

    model_config = ConfigDict(extra="forbid", strict=True)
    code: str = Field(pattern=r"[A-Z][A-Z0-9_]{0,63}", description="Stable public error code.")
    message: str = Field(
        min_length=1, max_length=1000, description="Actionable public-safe failure message."
    )
    request_id: str | None = Field(
        default=None, max_length=128, description="Safe API correlation ID when available."
    )
    allowed_mode: Literal["dry_run"] | None = Field(
        default=None, description="The sole mode accepted by the safety guard."
    )


class MCPToolResult(BaseModel):
    """Uniform structured output for every RecastRoom MCP tool."""

    model_config = ConfigDict(extra="forbid", strict=True)
    ok: bool = Field(description="True only for a successful tool operation.")
    data: dict[str, Any] | None = Field(
        default=None, description="Public-safe structured success payload."
    )
    error: MCPToolError | None = Field(
        default=None, description="Structured error payload; null on success."
    )


def _success(data: dict[str, Any]) -> MCPToolResult:
    assert_public_payload(data, label="RecastRoom MCP tool response")
    return MCPToolResult(ok=True, data=data)


def _failure(
    code: str,
    message: str,
    *,
    request_id: str | None = None,
    allowed_mode: Literal["dry_run"] | None = None,
) -> MCPToolResult:
    error = MCPToolError(
        code=code, message=message, request_id=request_id, allowed_mode=allowed_mode
    )
    return MCPToolResult(ok=False, error=error)


def _guarded(call: Callable[[], MCPToolResult]) -> MCPToolResult:
    try:
        return call()
    except DeveloperClientError as error:
        return _failure(error.code, error.message, request_id=error.request_id)
    except Exception:
        # Do not expose traceback, paths, transport bodies, credentials, or asset IDs.
        return _failure(
            "MCP_TOOL_FAILED",
            "The local RecastRoom tool failed without exposing private details.",
        )


def _json_object(payload: object, message: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise DeveloperClientError("INVALID_SERVER_RESPONSE", message)
    return payload


def _developer_request(
    client: DeveloperClient, method: str, path: str, json_body: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Use the existing client's local-only HTTP boundary for an API operation."""
    return _json_object(
        client._request(method, path, json=json_body),  # noqa: SLF001 - story boundary
        "The local RecastRoom server returned an invalid object response.",
    )


def register_mcp_tools(server: FastMCP, client: DeveloperClient) -> None:
    """Register the stable public RecastRoom tool surface."""

    @server.tool(
        name="recastroom_health",
        title="Check RecastRoom Health",
        description=(
            "Return the local RecastRoom server health contract. This tool is read-only "
            "and performs no provider or GPU execution."
        ),
        annotations=ReadAnnotations,
        structured_output=True,
    )
    def recastroom_health() -> MCPToolResult:
        """Return structured public local health data."""
        return _guarded(lambda: _success(client.health()))

    @server.tool(
        name="recastroom_list_projects",
        title="List RecastRoom Projects",
        description=(
            "List saved public RecastRoom project records. No local paths, credentials, "
            "or asset identifiers are returned."
        ),
        annotations=ReadAnnotations,
        structured_output=True,
    )
    def recastroom_list_projects() -> MCPToolResult:
        """Return one page-like object containing every public project record."""

        def invoke() -> MCPToolResult:
            payload = _developer_request(client, "GET", "/api/projects")
            projects = payload.get("projects")
            if not isinstance(projects, list):
                raise DeveloperClientError(
                    "INVALID_SERVER_RESPONSE",
                    "The local project response was not a project list.",
                )
            return _success({"projects": projects})

        return _guarded(invoke)

    @server.tool(
        name="recastroom_get_queue",
        title="Get RecastRoom Queue",
        description=(
            "Return the public durable queue projection for one project. This is "
            "recorded state only and does not submit work."
        ),
        annotations=ReadAnnotations,
        structured_output=True,
    )
    def recastroom_get_queue(
        project_id: ProjectId,
    ) -> MCPToolResult:
        """Return durable queued attempts for a project."""
        return _guarded(lambda: _success({"items": client.queue(project_id)}))

    @server.tool(
        name="recastroom_list_events",
        title="List RecastRoom Events",
        description=(
            "Return one deterministic page of durable developer events. limit is 1-200 "
            "and offset is 0-10000."
        ),
        annotations=ReadAnnotations,
        structured_output=True,
    )
    def recastroom_list_events(
        project_id: ProjectId,
        limit: Annotated[
            int, Field(ge=1, le=200, description="Maximum events returned (1-200).")
        ] = 100,
        offset: Annotated[
            int, Field(ge=0, le=10_000, description="Zero-based event page offset.")
        ] = 0,
    ) -> MCPToolResult:
        """Return a deterministic event page."""
        return _guarded(
            lambda: _success(
                {
                    "items": client.events(project_id, limit=limit, offset=offset)
                }
            )
        )

    @server.tool(
        name="recastroom_prepare_operation",
        title="Prepare Deterministic RecastRoom Operation",
        description=(
            "Bind a pinned recipe, scene revision, shot, character version, seed, and "
            "rights attestation to one deterministic dry-run operation. This tool does "
            "not authorize or execute an attempt."
        ),
        annotations=WriteAnnotations,
        structured_output=True,
    )
    def recastroom_prepare_operation(
        project_id: ProjectId,
        recipe_id: Annotated[str, Field(min_length=1, max_length=128, description="Pinned recipe identifier.")],
        recipe_version: Annotated[str, Field(min_length=1, max_length=128, description="Exact pinned recipe version.")],
        recipe_manifest_sha256: Annotated[str, Field(min_length=64, max_length=64, pattern=r"[0-9a-f]{64}", description="Lowercase SHA-256 of the exact recipe manifest.")],
        scene_revision_id: Annotated[str, Field(min_length=1, max_length=128, description="Immutable scene revision identifier.")],
        shot_id: Annotated[str, Field(min_length=1, max_length=128, description="Shot identifier to bind.")],
        character_version: Annotated[tuple[str, int], Field(min_length=2, max_length=2, description="Two-item array: character identifier and integer version.")],
        seed: Annotated[int, Field(ge=0, le=2**53 - 1, description="Non-negative deterministic seed no greater than 2^53-1.")],
        rights_attested: Annotated[bool, Field(description="True only after the caller attests all required rights.")],
    ) -> MCPToolResult:
        """Create the deterministic operation binding through the versioned API."""

        payload = {
            "project_id": project_id,
            "recipe_id": recipe_id,
            "recipe_version": recipe_version,
            "recipe_manifest_sha256": recipe_manifest_sha256,
            "scene_revision_id": scene_revision_id,
            "shot_id": shot_id,
            "character_version": character_version,
            "seed": seed,
            "rights_attested": rights_attested,
        }

        def invoke() -> MCPToolResult:
            response = _developer_request(
                client,
                "POST",
                f"/api/projects/{project_id}/recipe-operations",
                json_body={key: value for key, value in payload.items() if key != "project_id"},
            )
            return _success(response)

        return _guarded(invoke)

    @server.tool(
        name="recastroom_authorize_dry_run",
        title="Authorize One RecastRoom Dry Run",
        description=(
            "Authorize exactly one deterministic dry-run attempt. mode must be "
            "dry_run; comfy, sdk, provider, and every other execution mode are refused "
            "before any HTTP authorization is attempted. If client_request_id is "
            "omitted, a fresh UUID-based request ID is generated."
        ),
        annotations=IdempotentWriteAnnotations,
        structured_output=True,
    )
    def recastroom_authorize_dry_run(
        project_id: ProjectId,
        operation_id: Annotated[str, Field(min_length=1, max_length=128, description="Prepared deterministic operation identifier.")],
        mode: Annotated[str, Field(min_length=1, max_length=32, description="Requested mode; only dry_run is accepted.")],
        client_request_id: Annotated[str | None, Field(min_length=1, max_length=128, pattern=r"[A-Za-z0-9._:-]{1,128}", description="Fresh idempotency identifier; generated when omitted.")] = None,
    ) -> MCPToolResult:
        """Authorize only a local deterministic dry run."""
        if mode != "dry_run":
            return _failure(
                "MODE_NOT_ALLOWED",
                "Only mode='dry_run' is allowed by the RecastRoom MCP tool.",
                allowed_mode="dry_run",
            )
        request_id = client_request_id or f"mcp-{uuid.uuid4()}"

        def invoke() -> MCPToolResult:
            response = _developer_request(
                client,
                "POST",
                f"/api/projects/{project_id}/attempts",
                json_body={
                    "operation_id": operation_id,
                    "client_request_id": request_id,
                    "mode": "dry_run",
                    "challenger_of": None,
                },
            )
            return _success(response | {"client_request_id": request_id})

        return _guarded(invoke)

    @server.tool(
        name="recastroom_review_take",
        title="Review RecastRoom Take",
        description=(
            "Append one keeper, reject, or needs_review review to an existing take. "
            "The review is append-only and never modifies prior evidence."
        ),
        annotations=WriteAnnotations,
        structured_output=True,
    )
    def recastroom_review_take(
        take_id: Annotated[str, Field(min_length=1, max_length=128, description="Existing take identifier.")],
        verdict: Annotated[Literal["keeper", "reject", "needs_review"], Field(description="Append-only review verdict.")],
        note: Annotated[str, Field(min_length=1, max_length=4000, description="Human review note for the append-only record.")],
    ) -> MCPToolResult:
        """Append an operator review through the public API client."""
        return _guarded(
            lambda: _success(client.review(take_id, verdict, note))
        )

    @server.tool(
        name="recastroom_export_evidence",
        title="Export RecastRoom Evidence",
        description=(
            "Return the canonical durable evidence bundle and the SHA-256 of its exact "
            "export bytes. This is a read-only local export and performs no publication."
        ),
        annotations=ReadAnnotations,
        structured_output=True,
    )
    def recastroom_export_evidence(
        project_id: Annotated[str, Field(min_length=1, max_length=128, description="Project with complete durable evidence.")],
    ) -> MCPToolResult:
        """Return canonical evidence JSON and its exact-byte hash."""

        def invoke() -> MCPToolResult:
            content = client.evidence_export(project_id)
            digest = hashlib.sha256(content).hexdigest()
            bundle = _json_object(
                json.loads(content),
                "The local RecastRoom evidence export is not a JSON object.",
            )
            return _success(
                {
                    "canonical_sha256": digest,
                    "canonical_bytes": len(content),
                    "bundle": bundle,
                }
            )

        return _guarded(invoke)


def create_recastroom_mcp_server(client: DeveloperClient) -> FastMCP:
    """Create a local-only FastMCP server bound to one DeveloperClient."""
    if not isinstance(client, DeveloperClient):
        raise TypeError("client must be a DeveloperClient")
    server = FastMCP(
        "recastroom_mcp",
        log_level="ERROR",
        instructions=(
            "RecastRoom local developer tools. All operations are local and no-spend; "
            "attempt authorization is limited to deterministic dry_run mode."
        ),
    )
    register_mcp_tools(server, client)
    return server


def run_mcp_stdio(client: DeveloperClient) -> None:
    """Run the RecastRoom MCP server on standard input/output."""
    create_recastroom_mcp_server(client).run(transport="stdio")


def main(argv: list[str] | None = None) -> int:
    """Parse local server options and run the packaged stdio server."""
    parser = argparse.ArgumentParser(description="RecastRoom local stdio MCP server")
    parser.add_argument(
        "--server",
        default=os.environ.get("RECASTROOM_SERVER", DEFAULT_DEVELOPER_BASE_URL),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=float(os.environ.get("RECASTROOM_MCP_TIMEOUT", "10")),
    )
    arguments = parser.parse_args(argv)
    try:
        run_mcp_stdio(DeveloperClient(arguments.server, arguments.timeout))
    except (TypeError, ValueError) as error:
        print(
            json.dumps({"error": {"code": "INVALID_SERVER", "message": str(error)}}),
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
