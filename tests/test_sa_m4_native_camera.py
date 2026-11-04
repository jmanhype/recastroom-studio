#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Real SQLite, HTTP, worker, FFmpeg, media, restart, and refusal SA-M4 proof."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess

import pytest
from pydantic import ValidationError

from openjutsu.m1_types import AttemptState, FrameRange, ShotSpec
from openjutsu.native_camera import (
    CameraSourceFacts,
    CameraViewport,
    NativeCameraAdapter,
    NativeCameraError,
    NativeCameraPreviewRequest,
    NativeCameraRequest,
    NativeCameraService,
)
from openjutsu.scene_service import SceneService
from openjutsu.workspace_store import WorkspaceStore
from tools.foundation_runtime import (
    FFMPEG,
    FFPROBE,
    FoundationServer,
    free_loopback_port,
    generate_media,
    sha256_file,
)


ROOT = Path(__file__).resolve().parents[1]
VIEWPORT = {"x": 32, "y": 18, "width": 128, "height": 72,
            "output_width": 160, "output_height": 90}


def _workspace(root: Path):
    store = WorkspaceStore(root / "workspace")
    project = store.create_project("SA-M4 native camera")
    media = generate_media(root / "input")
    with media["source"].open(mode="rb") as content:
        source = store.stage_asset(
            project.project_id, media["source"].name, content,
            role="source", protected=True,
        )
    scene = SceneService(store, ffprobe=str(FFPROBE)).confirm_shots(
        project.project_id, source.asset_id,
        (ShotSpec("camera", FrameRange(0, 24), "render"),),
    )
    return store, project.project_id, scene, source


def _preview(store: WorkspaceStore, project_id: str, scene, source, viewport=VIEWPORT):
    return NativeCameraPreviewRequest.model_validate({
        "source_asset_id": source.asset_id, "source_sha256": source.sha256,
        "scene_revision_id": scene.id, "shot_id": "camera",
        "viewport": viewport, "rights_attested": True,
    })


def _request(store: WorkspaceStore, project_id: str, scene, source, viewport=VIEWPORT):
    return NativeCameraRequest.model_validate({
        **_preview(store, project_id, scene, source, viewport).model_dump(),
        "client_request_id": "sa-m4-camera-1",
    })


def _counts(store: WorkspaceStore) -> tuple[int, int, int, int]:
    with store._connect() as db:
        values = tuple(
            int(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in ("operations", "attempts", "takes")
        )
        outputs = int(db.execute(
            "SELECT COUNT(*) FROM assets WHERE role='attempt_output'"
        ).fetchone()[0])
        return (*values, outputs)


def test_strict_measured_inspection_read_only_preview_and_preflight_refusals(tmp_path: Path):
    store, project_id, scene, source = _workspace(tmp_path)
    service = NativeCameraService(store, ffprobe=str(FFPROBE))
    adapter = NativeCameraAdapter(store, ffmpeg=str(FFMPEG), ffprobe=str(FFPROBE))
    facts = service.inspect(project_id, scene.id, "camera")
    assert isinstance(facts, CameraSourceFacts)
    assert (facts.width, facts.height, facts.frame_count) == (320, 180, 24)
    assert facts.timebase.model_dump() == {"num": 1, "den": 24}
    assert facts.has_audio is True
    assert facts.labels[-2:] == ("is_3d=false", "NOT 3D novel-view")

    for changes in (
        {"x": -1}, {"width": 3}, {"output_height": 91}, {"width": 4098},
    ):
        with pytest.raises(ValidationError):
            CameraViewport(**{**VIEWPORT, **changes})
    with pytest.raises(ValidationError):
        CameraViewport(**{**VIEWPORT, "x": float("inf")})

    foreign = store.create_project("Foreign protected source")
    with store.resolve_asset(source.asset_id).path.open(mode="rb") as content:
        foreign_source = store.stage_asset(
            foreign.project_id, "foreign.mp4", content,
            role="source", protected=True,
        )
    bad_scope = _request(store, foreign.project_id, scene, foreign_source)
    bad_hash = _request(store, project_id, scene, source).model_copy(
        update={"source_sha256": "a" * 64}
    )
    bad_bounds = _request(store, project_id, scene, source, {**VIEWPORT, "x": 193})
    for request in (bad_scope, bad_hash, bad_bounds):
        with pytest.raises(NativeCameraError):
            service.resolve(project_id, request.scene_revision_id, request.shot_id, request)
    assert _counts(store) == (0, 0, 0, 0)

    preview = service.preview(
        project_id, scene.id, "camera",
        _preview(store, project_id, scene, source), ffmpeg=str(FFMPEG),
    )
    assert preview and sha256_bytes(preview)
    assert _counts(store) == (0, 0, 0, 0)

    operation = service.resolve(
        project_id, scene.id, "camera", _request(store, project_id, scene, source)
    )
    assert _counts(store) == (1, 0, 0, 0)
    source_path = store.resolve_asset(source.asset_id).path
    original = source_path.read_bytes()
    source_path.write_bytes(b"hash-drifted")
    with pytest.raises(Exception):
        adapter.preflight(operation)
    assert _counts(store) == (1, 0, 0, 0)
    source_path.write_bytes(original)


def sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _dimensions(path: Path) -> tuple[int, int, int]:
    result = subprocess.run(
        [str(FFPROBE), "-v", "error", "-count_frames", "-select_streams", "v:0",
         "-show_entries", "stream=width,height,nb_read_frames", "-of", "json", str(path)],
        check=True, capture_output=True, text=True, timeout=30,
    )
    stream = json.loads(result.stdout)["streams"][0]
    return int(stream["width"]), int(stream["height"]), int(stream["nb_read_frames"])


def test_real_http_sqlite_worker_ffmpeg_take_comparison_and_restart(tmp_path: Path):
    workspace = tmp_path / "workspace"
    evidence_root = ROOT / "docs/evidence/sa-m4-native-camera"
    evidence_root.mkdir(parents=True, exist_ok=True)
    server = FoundationServer(free_loopback_port(), workspace, tmp_path / "server-one.log")
    server.start()
    try:
        import requests

        with requests.Session() as http:
            project = http.post(f"{server.base_url}/api/projects", json={"name": "HTTP SA-M4"})
            assert project.status_code == 200, project.text
            project_id = project.json()["project_id"]
            media = generate_media(tmp_path / "http-input")
            with media["source"].open(mode="rb") as content:
                source = http.post(
                    f"{server.base_url}/api/projects/{project_id}/sources",
                    files={"file": ("source.mp4", content, "video/mp4")},
                )
            assert source.status_code == 201, source.text
            timing = source.json()
            scene = http.post(
                f"{server.base_url}/api/projects/{project_id}/scenes",
                json={
                    "source_asset_id": timing["asset_id"],
                    "shots": [{"id": "camera",
                               "source_range": {"start": 0, "end": 24}, "kind": "render"}],
                },
            )
            assert scene.status_code == 201, scene.text
            scene_id = scene.json()["id"]
            facts = http.get(
                f"{server.base_url}/api/projects/{project_id}/scene-revisions/{scene_id}"
                "/shots/camera/native-camera"
            )
            assert facts.status_code == 200, facts.text
            assert facts.json()["labels"] == [
                "native_camera_transform", "local_ffmpeg", "is_3d=false", "NOT 3D novel-view"
            ]
            preview_payload = {
                "source_asset_id": timing["asset_id"], "source_sha256": timing["sha256"],
                "scene_revision_id": scene_id, "shot_id": "camera",
                "viewport": VIEWPORT, "rights_attested": True,
            }
            preview = http.post(
                f"{server.base_url}/api/projects/{project_id}/scene-revisions/{scene_id}"
                "/shots/camera/native-camera/preview", json=preview_payload,
            )
            assert preview.status_code == 200, preview.text
            assert preview.headers["content-type"].startswith("video/mp4")
            assert preview.headers["X-Operation-Kind"] == "native_camera_transform"
            refused = http.post(
                f"{server.base_url}/api/projects/{project_id}/native-cameras",
                json={**preview_payload, "client_request_id": "refusal",
                      "viewport": {**VIEWPORT, "width": 289}},
            )
            assert refused.status_code == 422, refused.text
            store = WorkspaceStore(workspace)
            assert _counts(store) == (0, 0, 0, 0)

            result = http.post(
                f"{server.base_url}/api/projects/{project_id}/native-cameras",
                json={**preview_payload, "client_request_id": "sa-m4-http-1"},
            )
            assert result.status_code == 201, result.text
            body = result.json()
            assert body["operation"] == {
                "operation_kind": "native_camera_transform", "runtime": "local_ffmpeg",
                "is_3d": False, "novel_view_notice": "NOT 3D novel-view",
                "labels": ["native_camera_transform", "local_ffmpeg", "is_3d=false",
                           "NOT 3D novel-view"],
            }
            assert body["receipt"]["spend"] == "none"
            assert body["measurement"]["width"] == 160
            assert body["measurement"]["height"] == 90
            assert body["take"]["qualified"] is True
            comparison = http.get(
                f"{server.base_url}/api/projects/{project_id}/takes/{body['take']['id']}/comparison"
            )
            assert comparison.status_code == 200, comparison.text
            comparison_path = tmp_path / "comparison-one.mp4"
            comparison_path.write_bytes(comparison.content)
            assert _dimensions(comparison_path) == (320, 90, 24)
            take_id = body["take"]["id"]
            output_sha256 = body["output"]["sha256"]
            comparison_sha256 = sha256_bytes(comparison.content)
            preview_sha256 = sha256_bytes(preview.content)
    finally:
        server.stop()

    store = WorkspaceStore(workspace)
    assert _counts(store) == (1, 1, 1, 1)
    take = store.get_take(project_id, take_id)
    attempt = store.get_attempt(project_id, take.attempt_id)
    operation = store.get_operation(project_id, take.operation_id)
    assert attempt.state is AttemptState.COMPLETED
    assert attempt.provider_id is None
    output_path = store.resolve_asset(take.output.asset_id).path
    assert _dimensions(output_path) == (160, 90, 24)
    assert sha256_file(output_path) == output_sha256
    assert store.resolve_asset(take.output.asset_id).record.protected
    for forbidden in ("/Users/", "://", "credential", "shell", "model", "provider", "depth", "GPU"):
        assert forbidden not in operation.canonical_json
    with store._connect() as db:
        claims = db.execute(
            "SELECT payload_json FROM attempt_events WHERE kind='claimed'"
        ).fetchall()
        epochs = db.execute(
            "SELECT COUNT(*) FROM worker_epochs WHERE owner_id='app-worker'"
        ).fetchone()[0]
    assert claims and all("app-worker" in item[0] for item in claims)
    assert int(epochs) == 1
    database_before_restart = sha256_file(workspace / "workspace.sqlite3")

    server_two = FoundationServer(free_loopback_port(), workspace, tmp_path / "server-two.log")
    server_two.start()
    try:
        import requests

        with requests.Session() as http:
            timeline = http.get(
                f"{server_two.base_url}/api/projects/{project_id}/"
                f"scene-revisions/{scene_id}/timeline"
            )
            assert timeline.status_code == 200, timeline.text
            assert timeline.json()["shots"][0]["candidate_count"] == 1
            comparison_two = http.get(
                f"{server_two.base_url}/api/projects/{project_id}/takes/{take_id}/comparison"
            )
            assert comparison_two.status_code == 200, comparison_two.text
            assert sha256_bytes(comparison_two.content) == comparison_sha256
    finally:
        server_two.stop()
    receipt = {
        "schema_version": 1, "scope": "original_sa_m4_native_camera",
        "labels": ["native_camera_transform", "local_ffmpeg", "is_3d=false",
                   "NOT 3D novel-view"],
        "source_sha256": timing["sha256"], "preview_sha256": preview_sha256,
        "output_sha256": output_sha256, "comparison_sha256": comparison_sha256,
        "viewport": VIEWPORT, "frame_count": 24,
        "attempt_state": attempt.state.value, "database_sha256_before_restart": database_before_restart,
        "database_sha256_after_restart": sha256_file(workspace / "workspace.sqlite3"),
        "counts": {"operations": 1, "attempts": 1, "takes": 1, "protected_outputs": 1},
        "server_processes": 2, "spend": "none",
    }
    (evidence_root / "native-camera.json").write_text(
        json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    assert "/Users/" not in (evidence_root / "native-camera.json").read_text()

    source_text = (ROOT / "src/openjutsu/native_camera.py").read_text(encoding="utf-8")
    for forbidden in ("requests", "httpx", "socket", "urllib", "shell=True", "GPU", "ReAngle",
                      "eval(", "exec("):
        assert forbidden not in source_text
