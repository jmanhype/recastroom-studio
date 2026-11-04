# SPDX-License-Identifier: MIT
"""Real HTTP and SQLite proofs for typed recipe-to-operation binding."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3

import requests

from openjutsu.casting_service import CastingService
from openjutsu.joint_operation_service import JointOperationService
from openjutsu.studio_catalog import BUILTIN_MANIFESTS
from openjutsu.workspace_store import WorkspaceStore
from test_m1_resolution import _workspace
from test_m2_joint_graph import _joint_plan, _media_workspace
from test_m2_joint_runner import _ready_bundle
from tools.foundation_runtime import FoundationServer, free_loopback_port


def desk_fixture(tmp_path: Path):
    store, scene_id, *character = _workspace(tmp_path)
    manifest = next(item for item in BUILTIN_MANIFESTS if item.recipe_id == "recast-room")
    payload = {
        "recipe_id": manifest.recipe_id,
        "recipe_version": manifest.version,
        "recipe_manifest_sha256": manifest.canonical_sha256,
        "scene_revision_id": scene_id,
        "shot_id": "second",
        "character_version": character,
        "seed": 117,
        "rights_attested": True,
    }
    return store, store.list_projects()[0].project_id, manifest, payload


def counts(store: WorkspaceStore) -> tuple[int, int, int]:
    with sqlite3.connect(store.root / "workspace.sqlite3") as db:
        return tuple(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in (
            "operations", "attempts", "provider_receipts",
        ))


def test_real_http_recipe_operation_binds_typed_manifest_without_execution(tmp_path: Path) -> None:
    store, project_id, manifest, payload = desk_fixture(tmp_path)
    server = FoundationServer(free_loopback_port(), store.root, tmp_path / "server.log", test_lifespan="off")
    server.start()
    try:
        url = f"{server.base_url}/api/projects/{project_id}/recipe-operations"
        refused = requests.post(url, json={**payload, "rights_attested": False}, timeout=10)
        assert refused.status_code == 422 and counts(store) == (0, 0, 0)
        tampered = requests.post(url, json={**payload, "recipe_manifest_sha256": "0" * 64}, timeout=10)
        assert tampered.status_code == 422 and counts(store) == (0, 0, 0)

        accepted = requests.post(url, json=payload, timeout=10)
        assert accepted.status_code == 201
        result = accepted.json()
        assert result["recipe"]["recipe_id"] == manifest.recipe_id
        assert result["job_kind"] == "one_person_dry_run"
        assert result["runtime_mode"] == "dry_run"
        assert result["readiness"]["ready"] is True
        assert result["provider_attempt_created"] is False and result["queue"] == []
        operation = result["operation"]
        provenance = json.loads(operation["canonical_json"])
        assert provenance["recipe_manifest"] == {
            "recipe_id": manifest.recipe_id,
            "version": manifest.version,
            "canonical_sha256": manifest.canonical_sha256,
            "graph_sha256": manifest.runtime.graph_sha256,
        }
        assert provenance["recipe_manifest"]["graph_sha256"] == operation["pin"]["raw_graph_sha256"]
        assert counts(store) == (1, 0, 0)
    finally:
        server.stop()


def test_m2_joint_provenance_carries_same_typed_recipe_identity(tmp_path: Path) -> None:
    store, project_id, scene_id, values = _media_workspace(tmp_path)
    plan = CastingService(store).create_plan(_joint_plan(project_id, scene_id, values))
    _plan_record, bundle_asset_id, _bundle = _ready_bundle(store, project_id, scene_id, values)
    operation = JointOperationService(store).resolve(
        project_id, scene_id, "second", plan.asset_id, bundle_asset_id, 117,
        rights_attested=True,
    )
    provenance = json.loads(operation.canonical_json)
    manifest = next(item for item in BUILTIN_MANIFESTS if item.recipe_id == "multi-person-recast")
    assert provenance["recipe_manifest"] == {
        "recipe_id": manifest.recipe_id,
        "version": manifest.version,
        "canonical_sha256": manifest.canonical_sha256,
        "graph_sha256": manifest.runtime.graph_sha256,
    }
    assert provenance["recipe_manifest"]["graph_sha256"] == operation.graph_sha256
