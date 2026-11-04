# SPDX-License-Identifier: MIT
"""M2 casting-plan scope, persistence, resolution, and HTTP contracts."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from openjutsu.casting_service import CastingPlanError, CastingService
from openjutsu.config import load_settings
from openjutsu.m1_types import CastPlan, CastTarget, FrameRange, ShotSpec, SourcePersonTrack
from openjutsu.recipe_service import (
    OFFLINE_PIN,
    OFFLINE_REFERENCE_SHA256,
    RecipeService,
    UnsupportedRecipeError,
)
from openjutsu.scene_service import SceneService
from openjutsu.workspace_store import WorkspaceStore
from tools.foundation_runtime import FFPROBE, generate_media


def _workspace(tmp_path: Path):
    store = WorkspaceStore(tmp_path / "workspace")
    project = store.create_project("M2 casting")
    media = generate_media(tmp_path)
    source = store.stage_asset(
        project.project_id,
        media["source"].name,
        io.BytesIO(media["source"].read_bytes()),
        role="source",
        protected=True,
    )
    references = []
    for role, asset in (("reference_1", media["primary"]), ("reference_2", media["secondary"])):
        references.append(store.stage_asset(
            project.project_id,
            asset.name,
            io.BytesIO(asset.read_bytes()),
            role=role,
            protected=True,
        ).asset_id)
    character = store.create_character_version("Replacement lead", references)
    timing = SceneService(store, ffprobe=str(FFPROBE)).probe_source(source.asset_id)
    scene = SceneService(store, ffprobe=str(FFPROBE)).confirm_shots(
        project.project_id,
        source.asset_id,
        (
            ShotSpec("first", FrameRange(0, 8), "render"),
            ShotSpec("second", FrameRange(8, 16), "render"),
            ShotSpec("tail", FrameRange(16, timing.frame_count), "pass_through"),
        ),
    )
    return store, project.project_id, scene.id, character.character_id, character.version


def _plan(
    project_id: str,
    scene_id: str,
    character: tuple[str, int],
    *,
    shot_id: str = "second",
    selection: str = "largest_person",
    mask_asset_id: str | None = None,
    reference_hashes: tuple[str, str] = OFFLINE_REFERENCE_SHA256,
) -> CastPlan:
    return CastPlan(
        "cast-plan-v1",
        project_id,
        scene_id,
        shot_id,
        (SourcePersonTrack(
            "source-subject",
            selection,
            FrameRange(8, 16),
            mask_asset_id,
        ),),
        (CastTarget("replacement-lead", "source-subject", character, reference_hashes),),
    )


def _resolve(
    store: WorkspaceStore,
    project_id: str,
    scene_id: str,
    character: tuple[str, int],
    *,
    cast_plan_asset_id: str | None = None,
):
    return RecipeService(store).resolve(
        project_id,
        scene_id,
        "second",
        OFFLINE_PIN,
        character,
        117,
        rights_attested=True,
        cast_plan_asset_id=cast_plan_asset_id,
    )


def _sqlite(store: WorkspaceStore):
    import sqlite3

    return sqlite3.connect(store.root / "workspace.sqlite3")


def test_single_target_cast_plan_is_canonical_and_binding_verified(tmp_path: Path) -> None:
    store, project_id, scene_id, *character = _workspace(tmp_path)
    character_version = tuple(character)
    plan = _plan(project_id, scene_id, character_version)
    record = CastingService(store).create_plan(plan)
    operation = _resolve(
        store, project_id, scene_id, character_version, cast_plan_asset_id=record.asset_id
    )
    manifest = json.loads(operation.canonical_json)
    expected_casting = {
        "plan_id": "cast-plan-v1",
        "plan_sha256": record.sha256,
        "plan_content_sha256": hashlib.sha256(plan.to_json().encode("utf-8")).hexdigest(),
        "target_count": 1,
        "plan_complete": True,
        "execution_qualified": True,
        "multi_person_qualified": False,
        "targets": [{
            "target_id": "replacement-lead",
            "source_track_id": "source-subject",
            "character_version": list(character_version),
            "reference_hashes": list(OFFLINE_REFERENCE_SHA256),
            "selection": "largest_person",
            "source_range": {"start": 8, "end": 16},
            "mask_declared": False,
            "readiness": {"metadata_complete": True, "execution_qualified": True},
        }],
    }
    assert manifest["casting"] == expected_casting
    assert "asset_id" not in manifest["casting"]
    assert str(store.root) not in operation.canonical_json

    binding = store.get_preparation_binding(project_id, operation.id)
    envelope = json.loads(store.resolve_asset(binding.binding_asset_id).path.read_bytes())
    assert envelope["casting"] == {
        "asset_id": record.asset_id,
        "sha256": record.sha256,
        **expected_casting,
    }
    assert CastingService(store).load_plan(project_id, record.asset_id)[1] == record


def test_cast_plan_changes_operation_identity_and_preserves_m1_without_plan(
    tmp_path: Path,
) -> None:
    store, project_id, scene_id, *character = _workspace(tmp_path)
    character_version = tuple(character)
    record = CastingService(store).create_plan(_plan(project_id, scene_id, character_version))
    without_plan = _resolve(store, project_id, scene_id, character_version)
    with_plan = _resolve(
        store, project_id, scene_id, character_version, cast_plan_asset_id=record.asset_id
    )
    assert "casting" not in json.loads(without_plan.canonical_json)
    assert with_plan.fingerprint != without_plan.fingerprint
    assert json.loads(without_plan.canonical_json)["character"] == json.loads(
        with_plan.canonical_json
    )["character"]


def test_explicit_mask_and_multi_target_plans_fail_closed_before_preparation(
    tmp_path: Path,
) -> None:
    store, project_id, scene_id, *character = _workspace(tmp_path)
    character_version = tuple(character)
    mask = store.stage_asset(
        project_id,
        "subject-mask.json",
        io.BytesIO(b'{"mask":"not-executable-by-current-graph"}'),
        role="person_mask",
        protected=True,
    )
    masked = _plan(
        project_id,
        scene_id,
        character_version,
        selection="explicit_mask",
        mask_asset_id=mask.asset_id,
    )
    mask_plan_record = CastingService(store).create_plan(masked)
    with pytest.raises(UnsupportedRecipeError, match="CASTING_NOT_QUALIFIED"):
        _resolve(
            store, project_id, scene_id, character_version,
            cast_plan_asset_id=mask_plan_record.asset_id,
        )

    two_tracks = CastPlan(
        "two-targets",
        project_id,
        scene_id,
        "second",
        (
            SourcePersonTrack("left", "largest_person", FrameRange(8, 16), None),
            SourcePersonTrack("right", "largest_person", FrameRange(8, 16), None),
        ),
        (
            CastTarget("left-lead", "left", character_version, OFFLINE_REFERENCE_SHA256),
            CastTarget("right-lead", "right", character_version, OFFLINE_REFERENCE_SHA256),
        ),
    )
    two_plan_record = CastingService(store).create_plan(two_tracks)
    with pytest.raises(UnsupportedRecipeError, match="CASTING_NOT_QUALIFIED"):
        _resolve(
            store, project_id, scene_id, character_version,
            cast_plan_asset_id=two_plan_record.asset_id,
        )

    with _sqlite(store) as db:
        assert db.execute("SELECT COUNT(*) FROM operations").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM preparation_bindings").fetchone()[0] == 0
    assert not (store.root / "managed").exists()


def test_cast_plan_scope_and_character_mismatch_fail_closed(tmp_path: Path) -> None:
    store, project_id, scene_id, *character = _workspace(tmp_path)
    character_version = tuple(character)
    record = CastingService(store).create_plan(_plan(project_id, scene_id, character_version))
    with pytest.raises(CastingPlanError, match="scope does not match"):
        CastingService(store).load_plan(
            project_id, record.asset_id, scene_revision_id=scene_id, shot_id="first"
        )
    references = store.get_character_version(*character_version).reference_asset_ids
    second = store.create_character_version("Second lead", references, "v2")
    with pytest.raises(CastingPlanError, match="character version"):
        CastingService(store).load_plan(
            project_id,
            record.asset_id,
            scene_revision_id=scene_id,
            shot_id="second",
            expected_character_version=(second.character_id, second.version),
        )


def test_cast_plan_http_contract_and_resolve_payload(tmp_path: Path) -> None:
    import app.main as main

    saved = (main.SETTINGS, main.PROJECT_STORE, main.app.state.workspace_store)
    http_root = tmp_path / "http"
    http_root.mkdir()
    main.SETTINGS = load_settings({
        "RECASTROOM_BACKEND": "dry_run",
        "RECASTROOM_DATA_DIR": str(http_root),
        "RECASTROOM_FFPROBE": str(FFPROBE),
    })
    media = generate_media(tmp_path / "http-media")
    try:
        with TestClient(main.app) as client:
            client.get("/api/health")
            project = client.post("/api/projects", json={"name": "HTTP casting"}).json()
            project_id = project["project_id"]
            character = client.post(
                "/api/characters",
                data={"project_id": project_id, "name": "HTTP lead", "description": ""},
                files={
                    "reference_1": (
                        media["primary"].name, media["primary"].read_bytes(), "image/png"
                    ),
                    "reference_2": (
                        media["secondary"].name, media["secondary"].read_bytes(), "image/png"
                    ),
                },
            ).json()["character"]
            timing = client.post(
                f"/api/projects/{project_id}/sources",
                files={"file": (
                    media["source"].name, media["source"].read_bytes(), "video/mp4"
                )},
            ).json()
            scene = client.post(
                f"/api/projects/{project_id}/scenes",
                json={
                    "source_asset_id": timing["asset_id"],
                    "shots": [
                        {"id": "first", "source_range": {"start": 0, "end": 8}, "kind": "render"},
                        {"id": "second", "source_range": {"start": 8, "end": 16}, "kind": "render"},
                        {"id": "tail", "source_range": {"start": 16, "end": 24}, "kind": "pass_through"},
                    ],
                },
            ).json()
            character_version = [character["character_id"], character["version"]]
            payload = {
                "id": "http-cast",
                "project_id": project_id,
                "scene_revision_id": scene["id"],
                "shot_id": "second",
                "tracks": [{
                    "id": "subject",
                    "selection": "largest_person",
                    "source_range": {"start": 8, "end": 16},
                    "mask_asset_id": None,
                }],
                "targets": [{
                    "id": "lead",
                    "source_track_id": "subject",
                    "character_version": character_version,
                    "reference_hashes": list(OFFLINE_REFERENCE_SHA256),
                }],
            }
            created = client.post(f"/api/projects/{project_id}/cast-plans", json=payload)
            assert created.status_code == 201, created.text
            cast_asset_id = created.json()["asset_id"]
            fetched = client.get(f"/api/projects/{project_id}/cast-plans/{cast_asset_id}")
            assert fetched.status_code == 200
            assert fetched.json()["plan"] == created.json()["plan"]

            resolved = client.post(
                f"/api/projects/{project_id}/operations/resolve",
                json={
                    "scene_revision_id": scene["id"],
                    "shot_id": "second",
                    "pin": json.loads(OFFLINE_PIN.to_json()),
                    "character_version": character_version,
                    "seed": 117,
                    "rights_attested": True,
                    "cast_plan_asset_id": cast_asset_id,
                },
            )
            assert resolved.status_code == 201, resolved.text
            assert json.loads(resolved.json()["canonical_json"])["casting"]["target_count"] == 1

            refused = client.post(
                f"/api/projects/{project_id}/cast-plans",
                json=dict(payload, shot_id="first"),
            )
            assert refused.status_code == 422
    finally:
        main.SETTINGS, main.PROJECT_STORE, main.app.state.workspace_store = saved
