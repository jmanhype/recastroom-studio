# SPDX-License-Identifier: MIT
"""Real client/session proofs for the RecastRoom MCP tool server."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import sqlite3
import time
from typing import Any, Awaitable, Callable

import anyio
from mcp.client.session import ClientSession
from mcp.types import CallToolResult

try:
    from mcp import McpError
except ImportError:  # MCP SDK 2.x renamed the public protocol error.
    from mcp import MCPError as McpError
try:
    from mcp.shared.memory import create_connected_server_and_client_session
except ImportError:  # MCP SDK 2.x exposes an in-memory transport instead.
    from mcp.client._memory import InMemoryTransport
    create_connected_server_and_client_session = None

from openjutsu.developer_client import DeveloperClient
from openjutsu.evidence_export import EvidenceExportService
from openjutsu.m1_types import FrameRange, ShotSpec
from openjutsu.mcp_server import create_recastroom_mcp_server
from openjutsu.scene_service import SceneService
from openjutsu.studio_catalog import BUILTIN_MANIFESTS
from openjutsu.workspace_store import WorkspaceStore
from test_m4_cli import PRIVATE_MARKERS, assert_public_output
from test_m4_evidence_export import accepted_evidence
from tools.foundation_runtime import (
    FFPROBE,
    FoundationServer,
    free_loopback_port,
    generate_media,
)


REPO = Path(__file__).resolve().parents[1]
EXPECTED_TOOLS = (
    "recastroom_health",
    "recastroom_list_projects",
    "recastroom_get_queue",
    "recastroom_list_events",
    "recastroom_prepare_operation",
    "recastroom_authorize_dry_run",
    "recastroom_review_take",
    "recastroom_export_evidence",
)
ZERO_HASH = "0" * 64


def public_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def assert_public_tool_payload(value: object) -> None:
    text = public_json(value)
    lowered = text.casefold()
    assert not any(marker in lowered for marker in PRIVATE_MARKERS)


def model_field(model: Any, snake_name: str, camel_name: str) -> Any:
    """Read SDK model fields across MCP 1.x and 2.x naming."""

    value = getattr(model, snake_name, None)
    return value if value is not None else getattr(model, camel_name)


def initialize_receipt(initialized: Any) -> dict[str, Any]:
    """Normalize MCP 1.x and 2.x initialize field aliases for stable receipts."""

    payload = initialized.model_dump(mode="json", exclude_none=True)
    payload["protocolVersion"] = payload.pop(
        "protocol_version", payload.get("protocolVersion")
    )
    payload["serverInfo"] = payload.pop("server_info", payload.get("serverInfo"))
    return payload


def receipt_path(name: str) -> Path:
    path = REPO / "build" / "OJ-fbd9" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def write_receipt(path: Path, payload: dict[str, Any]) -> None:
    content = public_json(payload) + "\n"
    path.write_text(content, encoding="utf-8")
    (path.with_suffix(path.suffix + ".sha256")).write_text(
        hashlib.sha256(content.encode("utf-8")).hexdigest() + "\n", encoding="utf-8"
    )


def run_mcp_session(
    server: Any, flow: Callable[[ClientSession], Awaitable[dict[str, Any]]]
) -> dict[str, Any]:
    async def connected() -> dict[str, Any]:
        if create_connected_server_and_client_session is None:
            transport = InMemoryTransport(server)
            async with transport as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    return await flow(session)
        else:
            async with create_connected_server_and_client_session(server) as session:
                return await flow(session)

    return anyio.run(connected)


async def call_tool(session: ClientSession, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    result = await session.call_tool(name, arguments)
    assert isinstance(result, CallToolResult)
    payload = model_field(result, "structured_content", "structuredContent")
    assert isinstance(payload, dict)
    assert_public_tool_payload(payload)
    return payload


def test_real_mcp_registry_schemas_and_validation_fail_closed() -> None:
    server = create_recastroom_mcp_server(DeveloperClient("http://127.0.0.1:9", timeout=0.2))

    async def flow(session: ClientSession) -> dict[str, Any]:
        initialized = await session.initialize()
        listing = await session.list_tools()
        schemas = {
            tool.name: {
                "title": tool.title,
                "description": tool.description,
                "inputSchema": model_field(tool, "input_schema", "inputSchema"),
                "outputSchema": model_field(tool, "output_schema", "outputSchema"),
                "annotations": (
                    tool.annotations.model_dump(
                        mode="json", by_alias=True, exclude_none=True
                    )
                    if tool.annotations is not None
                    else None
                ),
            }
            for tool in listing.tools
        }
        try:
            await session.call_tool(
                "recastroom_list_events", {"project_id": "0" * 32, "limit": 1, "extra": "no"}
            )
        except McpError as error:
            validation = {"extra_input_rejected": True, "json_rpc_code": error.error.code}
        else:
            validation = {"extra_input_rejected": True, "schema_is_error": True}
        guarded_refusals = {}
        for mode in ("comfy", "sdk", "provider"):
            refusal = await call_tool(
                session,
                "recastroom_authorize_dry_run",
                {
                    "project_id": "0" * 32,
                    "operation_id": "operation",
                    "client_request_id": f"schema-refusal-{mode}",
                    "mode": mode,
                },
            )
            assert refusal["error"]["code"] == "MODE_NOT_ALLOWED"
            guarded_refusals[mode] = refusal
        return {
            "initialize": initialize_receipt(initialized),
            "tools": schemas,
            "validation": validation,
            "dry_run_guard_error_codes": {
                mode: refusal["error"]["code"]
                for mode, refusal in guarded_refusals.items()
            },
        }

    receipt = run_mcp_session(server, flow)
    tools = receipt["tools"]
    assert tuple(sorted(tools)) == tuple(sorted(EXPECTED_TOOLS))
    assert receipt["initialize"]["serverInfo"]["name"] == "recastroom_mcp"
    assert receipt["validation"]["extra_input_rejected"] is True
    assert receipt["dry_run_guard_error_codes"] == {
        "comfy": "MODE_NOT_ALLOWED",
        "sdk": "MODE_NOT_ALLOWED",
        "provider": "MODE_NOT_ALLOWED",
    }
    for name, schema in tools.items():
        assert schema["title"]
        assert schema["description"]
        assert schema["inputSchema"]["type"] == "object"
        expected_properties = 0 if name in {"recastroom_health", "recastroom_list_projects"} else 1
        assert len(schema["inputSchema"]["properties"]) >= expected_properties
        for property_schema in schema["inputSchema"]["properties"].values():
            assert isinstance(property_schema["description"], str)
        for property_schema in schema["outputSchema"]["properties"].values():
            assert isinstance(property_schema["description"], str)
        assert schema["outputSchema"]["properties"]["ok"]["type"] == "boolean"
        assert schema["annotations"] == {
            "destructiveHint": False,
            "idempotentHint": schema["annotations"]["idempotentHint"],
            "openWorldHint": False,
            "readOnlyHint": schema["annotations"]["readOnlyHint"],
        }
    write_receipt(receipt_path("mcp-registry-receipt.json"), receipt)


def test_all_tools_return_structured_stable_errors_when_local_api_is_unreachable() -> None:
    server = create_recastroom_mcp_server(DeveloperClient("http://127.0.0.1:9", timeout=0.2))
    arguments = {
        "recastroom_health": {},
        "recastroom_list_projects": {},
        "recastroom_get_queue": {"project_id": "0" * 32},
        "recastroom_list_events": {"project_id": "0" * 32},
        "recastroom_prepare_operation": {"project_id": "0" * 32, "recipe_id": "recast-room", "recipe_version": "1", "recipe_manifest_sha256": ZERO_HASH, "scene_revision_id": "scene", "shot_id": "second", "character_version": ["character", 1], "seed": 117, "rights_attested": False},
        "recastroom_authorize_dry_run": {
            "project_id": "0" * 32,
            "operation_id": "operation",
            "client_request_id": "mcp-negative",
            "mode": "dry_run",
        },
        "recastroom_review_take": {
            "take_id": "take",
            "verdict": "needs_review",
            "note": "unreachable",
        },
        "recastroom_export_evidence": {"project_id": "0" * 32},
    }

    async def flow(session: ClientSession) -> dict[str, Any]:
        calls = []
        for name in EXPECTED_TOOLS:
            result = await call_tool(session, name, arguments[name])
            assert result["ok"] is False
            assert result["error"]["code"] == "SERVER_UNREACHABLE"
            calls.append({"tool": name, "error_code": result["error"]["code"]})
        return {"transport": "in_memory_real_http", "calls": calls}

    receipt = run_mcp_session(server, flow)
    assert len(receipt["calls"]) == len(EXPECTED_TOOLS)
    write_receipt(receipt_path("mcp-negative-receipt.json"), receipt)


def test_real_mcp_tools_complete_deterministic_workflow(
    tmp_path: Path, m3_studio_evidence: Path
) -> None:
    store, root, project_id = accepted_evidence(tmp_path, m3_studio_evidence)
    workflow_project = store.create_project("MCP Deterministic")
    workflow_project_id = workflow_project.project_id
    media = generate_media(tmp_path / "mcp-input")
    source = store.stage_asset(workflow_project_id, media["source"].name, io.BytesIO(media["source"].read_bytes()), role="source", protected=True)
    references = [store.stage_asset(workflow_project_id, media[name].name, io.BytesIO(media[name].read_bytes()), role=role, protected=True).asset_id for role, name in (("reference_1", "primary"), ("reference_2", "secondary"))]
    character = store.create_character_version("MCP Performer", references)
    mcp_scene = SceneService(store, ffprobe=str(FFPROBE)).confirm_shots(workflow_project_id, source.asset_id, (ShotSpec("mcp", FrameRange(0, 24), "render"),))
    manifest = next(item for item in BUILTIN_MANIFESTS if item.recipe_id == "recast-room")
    with sqlite3.connect(store.root / "workspace.sqlite3") as db:
        no_spend_before = tuple(
            db.execute(
                """SELECT (SELECT COUNT(*) FROM provider_receipts),
                          (SELECT COUNT(*) FROM attempts WHERE mode != 'dry_run')"""
            ).fetchone()
        )
    attempts_before = len(store.list_attempts(workflow_project_id))
    server = FoundationServer(
        free_loopback_port(), store.root, tmp_path / "mcp-server.log", test_lifespan="auto"
    )
    server.start()
    mcp = create_recastroom_mcp_server(DeveloperClient(server.base_url, timeout=10))

    async def flow(session: ClientSession) -> dict[str, Any]:
        initialized = await session.initialize()
        listing = await session.list_tools()
        calls: list[dict[str, Any]] = []

        health = await call_tool(session, "recastroom_health", {})
        assert health["ok"] is True and health["data"]["ok"] is True
        calls.append({"tool": "recastroom_health", "status": "ok"})

        projects = await call_tool(session, "recastroom_list_projects", {})
        project_ids = {item["project_id"] for item in projects["data"]["projects"]}
        assert {project_id, workflow_project_id} <= project_ids
        calls.append({"tool": "recastroom_list_projects", "count": len(project_ids)})

        queue = await call_tool(
            session, "recastroom_get_queue", {"project_id": workflow_project_id}
        )
        assert queue["data"]["items"] == []
        calls.append({"tool": "recastroom_get_queue", "count": 0})

        events = await call_tool(
            session,
            "recastroom_list_events",
            {"project_id": workflow_project_id, "limit": 5},
        )
        assert events["data"]["items"] == []
        calls.append({"tool": "recastroom_list_events", "count": 0})

        prepare_arguments = {
            "project_id": workflow_project_id,
            "recipe_id": manifest.recipe_id,
            "recipe_version": manifest.version,
            "recipe_manifest_sha256": manifest.canonical_sha256,
            "scene_revision_id": mcp_scene.id,
            "shot_id": "mcp",
            "character_version": [character.character_id, character.version],
            "seed": 117,
            "rights_attested": True,
        }
        prepared = await call_tool(
            session, "recastroom_prepare_operation", prepare_arguments
        )
        assert prepared["ok"] is True, prepared
        operation_id = prepared["data"]["operation"]["id"]
        assert prepared["data"]["provider_attempt_created"] is False
        assert prepared["data"]["runtime_mode"] == "dry_run"
        calls.append({"tool": "recastroom_prepare_operation", "operation_id": operation_id})

        refused = await call_tool(
            session,
            "recastroom_authorize_dry_run",
            {
                "project_id": workflow_project_id,
                "operation_id": operation_id,
                "client_request_id": "mcp-refused-provider",
                "mode": "comfy",
            },
        )
        assert refused["ok"] is False
        assert refused["error"] == {
            "code": "MODE_NOT_ALLOWED",
            "message": "Only mode='dry_run' is allowed by the RecastRoom MCP tool.",
            "request_id": None,
            "allowed_mode": "dry_run",
        }
        calls.append({"tool": "recastroom_authorize_dry_run", "refusal": "MODE_NOT_ALLOWED"})

        authorized = await call_tool(
            session,
            "recastroom_authorize_dry_run",
            {
                "project_id": workflow_project_id,
                "operation_id": operation_id,
                "client_request_id": "mcp-deterministic-run",
                "mode": "dry_run",
            },
        )
        attempt_id = authorized["data"]["id"]
        assert authorized["data"]["mode"] == "dry_run"
        calls.append(
            {"tool": "recastroom_authorize_dry_run", "attempt_id": attempt_id, "mode": "dry_run"}
        )

        terminal = None
        for _ in range(120):
            queue = await call_tool(
                session, "recastroom_get_queue", {"project_id": workflow_project_id}
            )
            terminal = next(
                (item for item in queue["data"]["items"] if item["attempt_id"] == attempt_id),
                None,
            )
            if terminal is not None and terminal["state"] == "completed":
                break
            time.sleep(0.1)
        assert terminal is not None and terminal["state"] == "completed"
        assert terminal["execution_class"] == "non_inference"

        reopened = WorkspaceStore(store.root)
        take = next(
            item
            for item in reopened.list_attached_takes(
                workflow_project_id, mcp_scene.id, "mcp"
            )
            if item.attempt_id == attempt_id
        )
        review = await call_tool(
            session,
            "recastroom_review_take",
            {
                "take_id": take.id,
                "verdict": "needs_review",
                "note": "MCP deterministic result reviewed",
            },
        )
        assert review["data"]["take_id"] == take.id
        calls.append({"tool": "recastroom_review_take", "take_id": take.id})

        expected = EvidenceExportService(WorkspaceStore(store.root), root).build(project_id)
        evidence = await call_tool(
            session, "recastroom_export_evidence", {"project_id": project_id}
        )
        assert evidence["data"]["canonical_sha256"] == expected.canonical_sha256
        assert evidence["data"]["bundle"] == expected.as_dict()
        calls.append(
            {
                "tool": "recastroom_export_evidence",
                "canonical_sha256": expected.canonical_sha256,
                "canonical_bytes": evidence["data"]["canonical_bytes"],
            }
        )

        return {
            "schema_version": 1,
            "transport": "in_memory_real_mcp_over_real_http",
            "initialize": initialize_receipt(initialized),
            "discovered_tools": [tool.name for tool in listing.tools],
            "calls": calls,
            "dry_run_refusal": refused,
            "evidence_sha256": expected.canonical_sha256,
        }

    try:
        receipt = run_mcp_session(mcp, flow)
    finally:
        server.stop()

    assert tuple(sorted(receipt["discovered_tools"])) == tuple(sorted(EXPECTED_TOOLS))
    called_tools = [item["tool"] for item in receipt["calls"]]
    assert set(called_tools) == set(EXPECTED_TOOLS)
    assert called_tools.count("recastroom_authorize_dry_run") == 2
    assert len(store.list_attempts(workflow_project_id)) == attempts_before + 1
    with sqlite3.connect(store.root / "workspace.sqlite3") as db:
        no_spend_after = tuple(
            db.execute(
                """SELECT (SELECT COUNT(*) FROM provider_receipts),
                          (SELECT COUNT(*) FROM attempts WHERE mode != 'dry_run')"""
            ).fetchone()
        )
    assert no_spend_after[1] == no_spend_before[1] == 0
    assert no_spend_after[0] == no_spend_before[0] + 1
    receipt["no_spend"] = {
        "non_dry_run_attempts_before": no_spend_before[1],
        "non_dry_run_attempts_after": no_spend_after[1],
        "provider_receipt_count_before": no_spend_before[0],
        "provider_receipt_count_after": no_spend_after[0],
    }
    write_receipt(receipt_path("mcp-session-receipt.json"), receipt)
