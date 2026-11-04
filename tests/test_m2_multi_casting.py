# SPDX-License-Identifier: MIT
"""M2 multi-person cast data, readiness, persistence, and fail-closed contracts."""
from __future__ import annotations

import io
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.main import app
from openjutsu.casting import casting_evidence, execution_qualified
from openjutsu.casting_service import CastingPlanError, CastingService
from openjutsu.config import load_settings
from openjutsu.m1_types import CastPlan, CastTarget, FrameRange, ShotSpec, SourcePersonTrack
from openjutsu.recipe_service import (OFFLINE_PIN, OFFLINE_REFERENCE_SHA256,
    CastingNotQualifiedError, RecipeService)
from openjutsu.scene_service import SceneService
from openjutsu.workspace_store import WorkspaceStore
from tools.foundation_runtime import FFPROBE, generate_media


def _track(
    track_id: str,
    *,
    selection: str = "largest_person",
    mask_asset_id: str | None = None,
    source_range: FrameRange | None = None,
) -> SourcePersonTrack:
    return SourcePersonTrack(
        track_id,
        selection,
        source_range or FrameRange(8, 16),
        mask_asset_id,
    )


def _target(
    target_id: str,
    track_id: str,
    character_version: tuple[str, int],
    *,
    reference_hashes: tuple[str, str] = OFFLINE_REFERENCE_SHA256,
) -> CastTarget:
    return CastTarget(target_id, track_id, character_version, reference_hashes)


def _plan(
    project_id: str,
    scene_id: str,
    character_version: tuple[str, int],
    *,
    tracks: tuple[SourcePersonTrack, ...] | None = None,
    targets: tuple[CastTarget, ...] | None = None,
) -> CastPlan:
    selected_tracks = tracks or (_track("subject"),)
    selected_targets = targets or (_target("lead", "subject", character_version),)
    return CastPlan(
        "multi-cast",
        project_id,
        scene_id,
        "second",
        selected_tracks,
        selected_targets,
    )


def _workspace(tmp_path: Path) -> tuple[WorkspaceStore, str, str, tuple[str, int]]:
    store = WorkspaceStore(tmp_path / "workspace")
    project = store.create_project("M2 multi casting")
    media = generate_media(tmp_path)
    source = store.stage_asset(
        project.project_id,
        media["source"].name,
        io.BytesIO(media["source"].read_bytes()),
        role="source",
        protected=True,
    )
    references: list[str] = []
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
    return store, project.project_id, scene.id, (character.character_id, character.version)


def _counts(store: WorkspaceStore) -> dict[str, int]:
    with sqlite3.connect(store.root / "workspace.sqlite3") as db:
        return {
            table: int(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in ("operations", "preparation_bindings", "attempts")
        }


def test_cast_plan_dto_represent_one_to_three_complete_assignments() -> None:
    character = ("char_subject", 3)
    for count in (1, 2, 3):
        tracks = tuple(_track(f"track-{index}") for index in range(count))
        targets = tuple(
            _target(f"target-{index}", f"track-{index}", character)
            for index in range(count)
        )
        assert len(_plan("project", "scene", character, tracks=tracks, targets=targets).targets) == count

    with pytest.raises(ValueError, match="one to three source person tracks"):
        CastPlan("invalid", "project", "scene", "second", (), ())

    tracks = tuple(_track(f"track-{index}") for index in range(3))
    targets = tuple(
        _target(f"target-{index}", f"track-{index % 3}", character)
        for index in range(4)
    )
    with pytest.raises(ValueError, match="one to three replacement targets"):
        _plan("project", "scene", character, tracks=tracks, targets=targets)

    duplicate_targets = (
        _target("left-lead", "left", character),
        _target("right-lead", "left", character),
    )
    with pytest.raises(ValueError, match="at most one replacement target"):
        _plan(
            "project", "scene", character,
            tracks=(_track("left"), _track("right")), targets=duplicate_targets,
        )

    dangling = (_target("lead", "absent", character),)
    with pytest.raises(ValueError, match="declared source track"):
        _plan("project", "scene", character, targets=dangling)


def test_cast_plan_dto_validates_mask_and_reference_metadata() -> None:
    character = ("char_subject", 1)
    with pytest.raises(ValueError, match="explicit-mask selection requires"):
        _track("subject", selection="explicit_mask")
    with pytest.raises(ValueError, match="cannot declare an explicit mask"):
        _track("subject", mask_asset_id="mask-asset")
    with pytest.raises(ValueError, match="reference_hashes must contain exactly 2 items"):
        _target("lead", "subject", character, reference_hashes=(OFFLINE_REFERENCE_SHA256[0],))
    with pytest.raises(ValueError, match="lowercase SHA-256"):
        _target(
            "lead", "subject", character,
            reference_hashes=("not-a-hash", OFFLINE_REFERENCE_SHA256[1]),
        )


def test_casting_evidence_separates_complete_metadata_from_execution() -> None:
    character = ("char_subject", 2)
    tracks = (
        _track("largest"),
        _track("masked", selection="explicit_mask", mask_asset_id="mask-asset"),
    )
    targets = (
        _target("lead-one", "largest", character),
        _target("lead-two", "masked", character),
    )
    plan = _plan("project", "scene", character, tracks=tracks, targets=targets)
    evidence = casting_evidence(plan, "a" * 64)
    assert evidence["plan_complete"] is True
    assert evidence["execution_qualified"] is False
    assert evidence["multi_person_qualified"] is False
    assert [item["readiness"] for item in evidence["targets"]] == [
        {"metadata_complete": True, "execution_qualified": False},
        {"metadata_complete": True, "execution_qualified": False},
    ]
    assert [item["reference_hashes"] for item in evidence["targets"]] == [
        list(OFFLINE_REFERENCE_SHA256), list(OFFLINE_REFERENCE_SHA256)
    ]
    assert [item["selection"] for item in evidence["targets"]] == [
        "largest_person", "explicit_mask"
    ]
    assert evidence["targets"][1]["mask_declared"] is True
    serialized = json.dumps(evidence)
    assert "mask-asset" not in serialized and "asset_id" not in serialized

    single = _plan("project", "scene", character)
    assert execution_qualified(single) is True
    assert casting_evidence(single, "b" * 64)["execution_qualified"] is True


def test_three_target_plan_is_durable_with_valid_references_and_masks(
    tmp_path: Path,
) -> None:
    store, project_id, scene_id, character_version = _workspace(tmp_path)
    mask = store.stage_asset(
        project_id,
        "three-person-mask.json",
        io.BytesIO(b'{"mask":"durable-but-unqualified"}'),
        role="person_mask",
        protected=True,
    )
    tracks = (
        _track("left"),
        _track("center", selection="explicit_mask", mask_asset_id=mask.asset_id),
        _track("right"),
    )
    targets = tuple(
        _target(f"lead-{index}", track.id, character_version)
        for index, track in enumerate(tracks)
    )
    plan = _plan(
        project_id, scene_id, character_version, tracks=tracks, targets=targets
    )
    record = CastingService(store).create_plan(plan)
    loaded, loaded_record = CastingService(store).load_plan(project_id, record.asset_id)
    assert loaded == plan and loaded_record == record
    assert record.protected and record.role == "cast_plan"
    assert loaded.targets[1].reference_hashes == OFFLINE_REFERENCE_SHA256


def test_multi_cast_ownership_scope_and_reference_integrity_fail_closed(
    tmp_path: Path,
) -> None:
    store, project_id, scene_id, character_version = _workspace(tmp_path)
    wrong_hashes = (OFFLINE_REFERENCE_SHA256[1], OFFLINE_REFERENCE_SHA256[0])
    reversed_references = _plan(
        project_id,
        scene_id,
        character_version,
        targets=(_target(
            "lead", "subject", character_version, reference_hashes=wrong_hashes
        ),),
    )
    with pytest.raises(CastingPlanError, match="ordered reference hashes"):
        CastingService(store).create_plan(reversed_references)

    partial_range = _plan(
        project_id,
        scene_id,
        character_version,
        tracks=(_track("left"), _track("right", source_range=FrameRange(8, 15))),
        targets=(_target("left-lead", "left", character_version), _target("right-lead", "right", character_version)),
    )
    with pytest.raises(CastingPlanError, match="exactly match its qualified shot range"):
        CastingService(store).create_plan(partial_range)

    other_project = store.create_project("Other casting")
    other_mask = store.stage_asset(
        other_project.project_id,
        "other-mask.json",
        io.BytesIO(b'{"mask":"other-project"}'),
        role="person_mask",
        protected=True,
    )
    cross_project_mask = _plan(
        project_id,
        scene_id,
        character_version,
        tracks=(_track(
            "subject", selection="explicit_mask", mask_asset_id=other_mask.asset_id
        ),),
        targets=(_target("lead", "subject", character_version),),
    )
    with pytest.raises(CastingPlanError, match="mask is not protected and project-owned"):
        CastingService(store).create_plan(cross_project_mask)

    unprotected_mask = store.stage_asset(
        project_id,
        "unprotected-mask.json",
        io.BytesIO(b'{"mask":"unprotected"}'),
        role="person_mask",
        protected=False,
    )
    unprotected = _plan(
        project_id,
        scene_id,
        character_version,
            tracks=(_track(
                "subject", selection="explicit_mask", mask_asset_id=unprotected_mask.asset_id
            ),),
        targets=(_target("lead", "subject", character_version),),
    )
    with pytest.raises(CastingPlanError, match="mask is not protected and project-owned"):
        CastingService(store).create_plan(unprotected)


def test_unqualified_cast_plans_fail_before_preparation_or_attempt(
    tmp_path: Path,
) -> None:
    store, project_id, scene_id, character_version = _workspace(tmp_path)
    mask = store.stage_asset(
        project_id,
        "explicit-mask.json",
        io.BytesIO(b'{"mask":"explicit"}'),
        role="person_mask",
        protected=True,
    )
    explicit = _plan(
        project_id,
        scene_id,
        character_version,
        tracks=(_track("subject", selection="explicit_mask", mask_asset_id=mask.asset_id),),
        targets=(_target("lead", "subject", character_version),),
    )
    multi_tracks = (_track("left"), _track("right"))
    multi_targets = (
        _target("left-lead", "left", character_version),
        _target("right-lead", "right", character_version),
    )
    multi = _plan(
        project_id, scene_id, character_version, tracks=multi_tracks, targets=multi_targets
    )
    explicit_record = CastingService(store).create_plan(explicit)
    multi_record = CastingService(store).create_plan(multi)
    assert explicit_record.protected and multi_record.protected

    for asset_id in (explicit_record.asset_id, multi_record.asset_id):
        with pytest.raises(CastingNotQualifiedError, match="CASTING_NOT_QUALIFIED"):
            RecipeService(store).resolve(
                project_id,
                scene_id,
                "second",
                OFFLINE_PIN,
                character_version,
                117,
                rights_attested=True,
                cast_plan_asset_id=asset_id,
            )
    assert _counts(store) == {
        "operations": 0, "preparation_bindings": 0, "attempts": 0
    }
    assert not (store.root / "managed").exists()


def test_http_multi_cast_is_durable_then_refuses_resolve_before_preparation(
    tmp_path: Path,
) -> None:
    store, project_id, scene_id, character_version = _workspace(tmp_path)
    payload = {
        "id": "http-multi-cast",
        "project_id": project_id,
        "scene_revision_id": scene_id,
        "shot_id": "second",
        "tracks": [
            {"id": "left", "selection": "largest_person", "source_range": {"start": 8, "end": 16}, "mask_asset_id": None},
            {"id": "right", "selection": "largest_person", "source_range": {"start": 8, "end": 16}, "mask_asset_id": None},
        ],
        "targets": [
            {"id": "left-lead", "source_track_id": "left", "character_version": list(character_version), "reference_hashes": list(OFFLINE_REFERENCE_SHA256)},
            {"id": "right-lead", "source_track_id": "right", "character_version": list(character_version), "reference_hashes": list(OFFLINE_REFERENCE_SHA256)},
        ],
    }
    saved = (main.SETTINGS, main.PROJECT_STORE, main.app.state.workspace_store)
    main.SETTINGS = load_settings({
        "RECASTROOM_BACKEND": "dry_run",
        "RECASTROOM_DATA_DIR": str(store.root),
        "RECASTROOM_FFPROBE": str(FFPROBE),
    })
    try:
        with TestClient(app) as client:
            created = client.post(f"/api/projects/{project_id}/cast-plans", json=payload)
            assert created.status_code == 201, created.text
            asset_id = created.json()["asset_id"]
            fetched = client.get(f"/api/projects/{project_id}/cast-plans/{asset_id}")
            assert fetched.status_code == 200, fetched.text
            assert fetched.json()["plan"] == created.json()["plan"]

            resolved = client.post(
                f"/api/projects/{project_id}/operations/resolve",
                json={
                    "scene_revision_id": scene_id,
                    "shot_id": "second",
                    "pin": json.loads(OFFLINE_PIN.to_json()),
                    "character_version": list(character_version),
                    "seed": 117,
                    "rights_attested": True,
                    "cast_plan_asset_id": asset_id,
                },
            )
            assert resolved.status_code == 422, resolved.text
            assert resolved.json()["detail"]["code"] == "CASTING_NOT_QUALIFIED"
            assert "exactly one largest-person target" in resolved.json()["detail"]["message"]
            assert _counts(store) == {
                "operations": 0, "preparation_bindings": 0, "attempts": 0
            }
            assert not (store.root / "managed").exists()
    finally:
        main.SETTINGS, main.PROJECT_STORE, main.app.state.workspace_store = saved
