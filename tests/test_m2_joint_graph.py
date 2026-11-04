# SPDX-License-Identifier: MIT
"""Real graph, store, DTO, and HTTP proofs for the M2 joint H3 contract."""
from __future__ import annotations

from dataclasses import replace
import io
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.main import app
from openjutsu.casting_service import CastingService
from openjutsu.config import load_settings
from openjutsu.joint_recast_graph import (
    JOINT_RECAST_GRAPH_SHA256,
    JOINT_RECAST_GRAPH_PATH,
    JointRecastGraphError,
    load_joint_recast_graph,
)
from openjutsu.joint_recast_preparation import (
    JointRecastPreparation,
    JointRecastPreparationError,
)
from openjutsu.m1_types import CastPlan, CastTarget, FrameRange, ShotSpec, SourcePersonTrack
from openjutsu.recipe_service import OFFLINE_REFERENCE_SHA256
from openjutsu.scene_service import SceneService
from openjutsu.workspace_store import WorkspaceStore
from tools.foundation_runtime import FFPROBE, generate_media


ROOT = Path(__file__).resolve().parents[1]


def _media_workspace(
    root: Path, *, store: WorkspaceStore | None = None
) -> tuple[WorkspaceStore, str, str, Any]:
    if store is None:
        store = WorkspaceStore(root / "workspace")
    project = store.create_project("Joint H3 graph")
    media = generate_media(root / "media")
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
    left = store.create_character_version(
        "Left lead", references, "a composed woman with long silver hair"
    )
    right = store.create_character_version(
        "Right lead", references, "a tall man with short dark hair"
    )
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
    scene_reference = store.stage_asset(
        project.project_id,
        "joint-scene-reference.png",
        io.BytesIO(media["primary"].read_bytes()),
        role="joint_scene_reference",
        protected=True,
    )
    return (
        store,
        project.project_id,
        scene.id,
        {
            "source": source,
            "scene": scene_reference,
            "left": (left.character_id, left.version),
            "right": (right.character_id, right.version),
        },
    )


def _joint_plan(
    project_id: str,
    scene_id: str,
    values: dict[str, Any],
    *,
    reverse: bool = False,
) -> CastPlan:
    tracks = (
        SourcePersonTrack("left-person", "largest_person", FrameRange(8, 16), None),
        SourcePersonTrack("right-person", "largest_person", FrameRange(8, 16), None),
    )
    targets = (
        CastTarget("left-lead", "left-person", values["left"], OFFLINE_REFERENCE_SHA256),
        CastTarget("right-lead", "right-person", values["right"], OFFLINE_REFERENCE_SHA256),
    )
    if reverse:
        targets = tuple(reversed(targets))
    return CastPlan("joint-plan", project_id, scene_id, "second", tracks, targets)


def _mutation(graph, change: Callable[[dict[str, dict[str, Any]]], None]):
    workflow = json.loads(json.dumps(graph.workflow))
    change(workflow)
    return replace(graph, workflow=workflow)


def test_pinned_joint_graph_is_generic_and_typed() -> None:
    graph = load_joint_recast_graph(JOINT_RECAST_GRAPH_PATH)
    raw = JOINT_RECAST_GRAPH_PATH.read_bytes()

    assert graph.sha256 == JOINT_RECAST_GRAPH_SHA256
    assert graph.facts() == {
        "sha256": JOINT_RECAST_GRAPH_SHA256,
        "format": "comfy-api",
        "caption_capacity": 3,
        "nodes": {
            "source_video": "320",
            "scene_reference": "349",
            "captions": ["1121", "1123", "1125"],
            "h3_reference": "1112:400",
            "h3_conditioning": "1112:81",
            "seed": "13",
            "resolution": "4",
            "output": "539",
        },
    }
    assert b"jay" not in raw.lower()
    assert b"distracted" not in raw.lower()
    assert b"/Users/" not in raw and b"http://" not in raw and b"https://" not in raw


def test_joint_graph_shape_failures_are_fail_closed(tmp_path: Path) -> None:
    graph = load_joint_recast_graph(JOINT_RECAST_GRAPH_PATH)

    missing = _mutation(graph, lambda workflow: workflow.pop("320"))
    with pytest.raises(JointRecastGraphError, match="broken input"):
        missing.validate()

    broken = _mutation(
        graph,
        lambda workflow: workflow["1112:8"]["inputs"].update(
            {"width": ["missing-node", 0]}
        ),
    )
    with pytest.raises(JointRecastGraphError, match="broken input width"):
        broken.validate()

    ambiguous = _mutation(
        graph, lambda workflow: workflow.update({"duplicate-output": workflow["539"]})
    )
    with pytest.raises(JointRecastGraphError, match="exactly one final output"):
        ambiguous.validate()

    absolute = _mutation(
        graph,
        lambda workflow: workflow["320"]["inputs"].update(
            {"video": "/private/joint-source.mp4"}
        ),
    )
    with pytest.raises(JointRecastGraphError, match="unsafe path"):
        absolute.validate()

    credential = _mutation(
        graph, lambda workflow: workflow["320"]["inputs"].update({"api_key": "value"})
    )
    with pytest.raises(JointRecastGraphError, match="credential-like"):
        credential.validate()

    two_person = _mutation(graph, lambda workflow: workflow.pop("joint:877"))
    with pytest.raises(JointRecastGraphError, match="broken input on_true"):
        two_person.validate()

    altered = tmp_path / "altered.api.json"
    altered.write_text(json.dumps(graph.workflow | {"extra": {}}), encoding="utf-8")
    with pytest.raises(JointRecastGraphError, match="graph bytes changed"):
        load_joint_recast_graph(altered)


def test_joint_preparation_uses_real_protected_assets_and_upstream_captions(
    tmp_path: Path,
) -> None:
    store, project_id, scene_id, values = _media_workspace(tmp_path)
    plan = CastingService(store).create_plan(_joint_plan(project_id, scene_id, values))
    loaded, _record = CastingService(store).load_plan(project_id, plan.asset_id)
    prepared = JointRecastPreparation(store).prepare(
        loaded,
        scene_reference_asset_id=values["scene"].asset_id,
        source_asset_id=values["source"].asset_id,
        seed=117,
    )

    assert prepared.captions == (
        "left-person becomes a composed woman with long silver hair",
        "right-person becomes a tall man with short dark hair",
    )
    assert prepared.target_count == 2
    assert prepared.execution_qualified is False
    assert prepared.graph_sha256 == JOINT_RECAST_GRAPH_SHA256
    assert prepared.source_sha256 == values["source"].sha256
    assert prepared.scene_reference_sha256 == values["scene"].sha256
    assert prepared.effective_graph_sha256 != prepared.graph_sha256
    public = json.dumps(prepared.public_json())
    assert values["source"].asset_id not in public
    assert values["scene"].asset_id not in public
    assert plan.asset_id not in public and str(tmp_path) not in public
    assert ".mp4" not in public and ".png" not in public
    assert not (store.root / "managed").exists()

    changed_seed = JointRecastPreparation(store).prepare(
        loaded,
        scene_reference_asset_id=values["scene"].asset_id,
        source_asset_id=values["source"].asset_id,
        seed=118,
    )
    assert changed_seed.effective_graph_sha256 != prepared.effective_graph_sha256


def test_joint_preparation_rejects_target_order_and_untrusted_assets(
    tmp_path: Path,
) -> None:
    store, project_id, scene_id, values = _media_workspace(tmp_path)
    service = JointRecastPreparation(store)
    reversed_plan = CastingService(store).create_plan(
        _joint_plan(project_id, scene_id, values, reverse=True)
    )
    reversed_loaded = CastingService(store).load_plan(
        project_id, reversed_plan.asset_id
    )[0]
    with pytest.raises(JointRecastPreparationError, match="left-to-right"):
        service.prepare(
            reversed_loaded,
            scene_reference_asset_id=values["scene"].asset_id,
            source_asset_id=values["source"].asset_id,
            seed=117,
        )

    unprotected = store.stage_asset(
        project_id,
        "unprotected-source.mp4",
        io.BytesIO(b"not protected"),
        role="source",
    )
    valid_plan = CastingService(store).create_plan(_joint_plan(project_id, scene_id, values))
    valid_loaded = CastingService(store).load_plan(project_id, valid_plan.asset_id)[0]
    with pytest.raises(JointRecastPreparationError, match="protected and project-owned"):
        service.prepare(
            valid_loaded,
            scene_reference_asset_id=values["scene"].asset_id,
            source_asset_id=unprotected.asset_id,
            seed=117,
        )

    foreign_project = store.create_project("Foreign owner")
    foreign_source = store.stage_asset(
        foreign_project.project_id,
        "foreign-source.mp4",
        io.BytesIO(b"foreign bytes"),
        role="source",
        protected=True,
    )
    with pytest.raises(JointRecastPreparationError, match="protected and project-owned"):
        service.prepare(
            valid_loaded,
            scene_reference_asset_id=values["scene"].asset_id,
            source_asset_id=foreign_source.asset_id,
            seed=117,
        )

    with pytest.raises(JointRecastPreparationError, match="unavailable"):
        service.prepare(
            valid_loaded,
            scene_reference_asset_id="0" * 32,
            source_asset_id=values["source"].asset_id,
            seed=117,
        )


def test_joint_preflight_http_is_read_only_and_creates_no_managed_state(
    tmp_path: Path,
) -> None:
    saved = (main.SETTINGS, main.PROJECT_STORE, main.app.state.workspace_store)
    http_root = tmp_path / "http"
    http_root.mkdir()
    main.SETTINGS = load_settings({
        "RECASTROOM_BACKEND": "dry_run",
        "RECASTROOM_DATA_DIR": str(http_root),
        "RECASTROOM_FFPROBE": str(FFPROBE),
    })
    tables = (
        "operations", "preparation_bindings", "attempts", "prepared_configs",
        "takes", "reviews", "selection_events",
    )
    try:
        with TestClient(app) as client:
            client.get("/api/health")
            main._workspace_store()
            store = app.state.workspace_store
            assert isinstance(store, WorkspaceStore)
            store, project_id, scene_id, values = _media_workspace(
                tmp_path / "http-data", store=store
            )
            plan = CastingService(store).create_plan(
                _joint_plan(project_id, scene_id, values)
            )
            with sqlite3.connect(store.root / "workspace.sqlite3") as db:
                before = {
                    table: int(db.execute(
                        f"SELECT COUNT(*) FROM {table}"
                    ).fetchone()[0])
                    for table in tables
                }
            response = client.get(
                f"/api/projects/{project_id}/joint-recast/preflight",
                params={
                    "cast_plan_asset_id": plan.asset_id,
                    "scene_reference_asset_id": values["scene"].asset_id,
                    "source_asset_id": values["source"].asset_id,
                    "seed": 117,
                },
            )
            assert response.status_code == 200, response.text
            payload = response.json()
            assert payload["graph"]["sha256"] == JOINT_RECAST_GRAPH_SHA256
            assert payload["graph"]["nodes"]["captions"] == ["1121", "1123", "1125"]
            assert payload["preflight"]["captions"] == [
                "left-person becomes a composed woman with long silver hair",
                "right-person becomes a tall man with short dark hair",
            ]
            assert payload["preflight"]["target_count"] == 2
            assert payload["preflight"]["execution_qualified"] is False
            assert payload["offline_only"] is True
            assert payload["provider_attempt_created"] is False
            response_text = response.text
            for private_id in (
                values["source"].asset_id, values["scene"].asset_id, plan.asset_id
            ):
                assert private_id not in response_text
            assert str(http_root) not in response_text
            assert ".mp4" not in response_text and ".png" not in response_text
            with sqlite3.connect(store.root / "workspace.sqlite3") as db:
                after = {
                    table: int(db.execute(
                        f"SELECT COUNT(*) FROM {table}"
                    ).fetchone()[0])
                    for table in tables
                }
            assert after == before
            assert not (store.root / "managed").exists()

            refused = client.get(
                f"/api/projects/{project_id}/joint-recast/preflight",
                params={
                    "cast_plan_asset_id": plan.asset_id,
                    "scene_reference_asset_id": values["scene"].asset_id,
                    "source_asset_id": "0" * 32,
                    "seed": 117,
                },
            )
            assert refused.status_code == 422
    finally:
        main.SETTINGS, main.PROJECT_STORE, main.app.state.workspace_store = saved
