#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Real SQLite, HTTP, FFmpeg, restart, and refusal proof for SA-M3 VFX."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import sqlite3
import subprocess

import pytest
from pydantic import ValidationError

from openjutsu.m1_types import AttemptState, FrameRange, ShotSpec, Timebase
from openjutsu.native_effect import (
    NATIVE_EFFECT_MANIFEST,
    NativeEffectAdapter,
    NativeEffectError,
    NativeEffectPreset,
    NativeEffectRequest,
    NativeEffectService,
    PixelRegion,
)
from openjutsu.scene_service import SceneService
from openjutsu.studio_catalog import BUILTIN_MANIFESTS
from openjutsu.timeline_service import TimelineService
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


def _workspace(root: Path):
    store = WorkspaceStore(root / "workspace")
    project = store.create_project("SA-M3 native")
    media = generate_media(root / "input")
    with media["source"].open(mode="rb") as content:
        source = store.stage_asset(
            project.project_id,
            media["source"].name,
            content,
            role="source",
            protected=True,
        )
    scene = SceneService(store, ffprobe=str(FFPROBE)).confirm_shots(
        project.project_id,
        source.asset_id,
        (ShotSpec("whole-frame", FrameRange(0, 24), "render"),),
    )
    return store, project.project_id, scene, source


def _request(store: WorkspaceStore, project_id: str, scene, source) -> NativeEffectRequest:
    return NativeEffectRequest.model_validate(
        {
            "source_asset_id": source.asset_id,
            "source_sha256": source.sha256,
            "scene_revision_id": scene.id,
            "shot_id": "whole-frame",
            "preset": NativeEffectPreset.WARM_FILM.value,
            "region": PixelRegion(x=0, y=0, width=320, height=180).model_dump(),
            "manifest_sha256": NATIVE_EFFECT_MANIFEST.canonical_sha256,
            "client_request_id": "sa-m3-unit-1",
            "rights_attested": True,
        }
    )


def _counts(store: WorkspaceStore) -> tuple[int, int, int, int, int]:
    with store._connect() as db:
        lineage = tuple(
            int(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in ("operations", "attempts", "takes")
        )
        output_events = int(db.execute(
            "SELECT COUNT(*) FROM attempt_events WHERE kind='output'"
        ).fetchone()[0])
        output_assets = int(db.execute(
            "SELECT COUNT(*) FROM assets WHERE role='attempt_output'"
        ).fetchone()[0])
        return (*lineage, output_events, output_assets)


def test_native_typed_contracts_and_all_preflight_refusals_are_side_effect_free(
    tmp_path: Path,
) -> None:
    store, project_id, scene, source = _workspace(tmp_path)
    request = _request(store, project_id, scene, source)
    assert NativeEffectRequest.model_validate_json(request.model_dump_json()) == request
    assert PixelRegion.model_validate_json(request.region.model_dump_json()) == request.region
    for x, y, width, height in ((-1, 0, 320, 180), (0, 0, 0, 180), (0, 0, 320, 0)):
        with pytest.raises(ValidationError):
            PixelRegion(x=x, y=y, width=width, height=height)
    service = NativeEffectService(store, ffprobe=str(FFPROBE))
    wrong_family = BUILTIN_MANIFESTS[0]
    def variant(**changes):
        return NativeEffectRequest.model_validate(
            {**request.model_dump(), **changes}
        )

    wrong_hash = variant(manifest_sha256="a" * 64)
    wrong_source_hash = variant(source_sha256="b" * 64)
    wrong_region = variant(
        region=PixelRegion(x=0, y=0, width=319, height=180).model_dump()
    )
    wrong_rights = variant(rights_attested=False)
    foreign_project = store.create_project("Foreign protected source")
    with store.resolve_asset(source.asset_id).path.open(mode="rb") as content:
        foreign_source = store.stage_asset(
            foreign_project.project_id,
            "foreign-source.mp4",
            content,
            role="source",
            protected=True,
        )
    wrong_source_scope = variant(
        source_asset_id=foreign_source.asset_id,
        source_sha256=foreign_source.sha256,
    )
    for manifest, candidate in (
        (wrong_family, request),
        (NATIVE_EFFECT_MANIFEST, wrong_hash),
        (NATIVE_EFFECT_MANIFEST, wrong_source_hash),
        (NATIVE_EFFECT_MANIFEST, wrong_region),
        (NATIVE_EFFECT_MANIFEST, wrong_rights),
        (NATIVE_EFFECT_MANIFEST, wrong_source_scope),
    ):
        with pytest.raises(NativeEffectError):
            service.resolve(
                project_id, request.scene_revision_id, request.shot_id, manifest, candidate
            )
    assert _counts(store) == (0, 0, 0, 0, 0)


def test_real_http_ffmpeg_sqlite_take_registration_and_restart_visibility(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    evidence_root = ROOT / "docs/evidence/sa-m3-native-effect"
    evidence_root.mkdir(parents=True, exist_ok=True)
    server = FoundationServer(
        free_loopback_port(), workspace, tmp_path / "server-one.log"
    )
    server.start()
    try:
        import requests

        with requests.Session() as http:
            project = http.post(
                f"{server.base_url}/api/projects", json={"name": "HTTP SA-M3"}
            )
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
                    "shots": [{
                        "id": "whole-frame",
                        "source_range": {"start": 0, "end": 24},
                        "kind": "render",
                    }],
                },
            )
            assert scene.status_code == 201, scene.text
            scene_id = scene.json()["id"]
            payload = {
                "source_asset_id": timing["asset_id"],
                "source_sha256": timing["sha256"],
                "scene_revision_id": scene_id,
                "shot_id": "whole-frame",
                "preset": "warm_film",
                "region": {"x": 0, "y": 0, "width": 320, "height": 180},
                "manifest_sha256": NATIVE_EFFECT_MANIFEST.canonical_sha256,
                "client_request_id": "sa-m3-http-1",
                "rights_attested": True,
            }
            result = http.post(
                f"{server.base_url}/api/projects/{project_id}/native-effects",
                json=payload,
            )
            assert result.status_code == 201, result.text
            body = result.json()
            assert body["measurement"] == {
                "schema_version": 1,
                "sha256": body["output"]["sha256"],
                "frame_count": 24,
                "timebase": {"num": 1, "den": 24},
                "width": 320,
                "height": 180,
                "audio_streams": 1,
                "audio_policy": "source_stream_copy",
            }
            timeline = http.get(
                f"{server.base_url}/api/projects/{project_id}/"
                f"scene-revisions/{scene_id}/timeline"
            )
            assert timeline.status_code == 200, timeline.text
            assert timeline.json()["shots"][0]["candidate_count"] == 1
    finally:
        server.stop()

    store = WorkspaceStore(workspace)
    assert _counts(store) == (1, 1, 1, 1, 1)
    attempt = store.list_attempts(project_id)[0]
    assert attempt.state is AttemptState.COMPLETED
    take = store.list_attached_takes(project_id, scene_id, "whole-frame")[0]
    assert take.output.sha256 == body["output"]["sha256"]
    assert take.output.frame_count == 24
    assert take.output.timebase == Timebase(1, 24)
    output_path = store.resolve_asset(take.output.asset_id).path
    assert hashlib.sha256(output_path.read_bytes()).hexdigest() == take.output.sha256
    operation = store.get_operation(project_id, take.operation_id)
    forbidden = ("/Users/", "://", "credential", "shell", "model", "provider")
    assert not any(item in operation.canonical_json for item in forbidden)
    source_path = store.resolve_asset(timing["asset_id"]).path
    rendered = subprocess.run(
        [str(FFMPEG), "-nostdin", "-loglevel", "error", "-i", str(output_path),
         "-map", "0:v:0", "-fps_mode", "passthrough", "-f", "rawvideo",
         "-pix_fmt", "bgr24", "pipe:1"],
        check=True, capture_output=True, timeout=30,
    ).stdout
    original = subprocess.run(
        [str(FFMPEG), "-nostdin", "-loglevel", "error", "-i", str(source_path),
         "-map", "0:v:0", "-frames:v", "24", "-fps_mode", "passthrough",
         "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"],
        check=True, capture_output=True, timeout=30,
    ).stdout
    assert len(rendered) == len(original) == 320 * 180 * 3 * 24
    assert hashlib.sha256(rendered).digest() != hashlib.sha256(original).digest()
    snapshot = TimelineService(store).snapshot(project_id, scene_id)
    database_before_restart = sha256_file(workspace / "workspace.sqlite3")
    receipt = {
        "schema_version": 1,
        "native_scope": "SA-M3 original super-app",
        "manifest_sha256": NATIVE_EFFECT_MANIFEST.canonical_sha256,
        "source_sha256": timing["sha256"],
        "output_sha256": take.output.sha256,
        "frame_count": take.output.frame_count,
        "timebase": {"num": take.output.timebase.num, "den": take.output.timebase.den},
        "audio_policy": body["measurement"]["audio_policy"],
        "attempt_state": attempt.state.value,
        "database_sha256_before_restart": database_before_restart,
        "server_processes": 1,
    }

    reopened = WorkspaceStore(workspace)
    assert TimelineService(reopened).snapshot(project_id, scene_id) == snapshot
    server_two = FoundationServer(
        free_loopback_port(), workspace, tmp_path / "server-two.log"
    )
    server_two.start()
    try:
        import requests

        with requests.Session() as http:
            restarted = http.get(
                f"{server_two.base_url}/api/projects/{project_id}/"
                f"scene-revisions/{scene_id}/timeline"
            )
        assert restarted.status_code == 200, restarted.text
        assert restarted.json()["shots"][0]["candidate_count"] == 1
    finally:
        server_two.stop()
    receipt["server_processes"] = 2
    (evidence_root / "native-effect.json").write_text(
        json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    assert "/Users/" not in (evidence_root / "native-effect.json").read_text()


def test_real_ffmpeg_failure_and_zero_byte_candidate_never_register(tmp_path: Path) -> None:
    source = tmp_path / "empty.mp4"
    source.write_bytes(b"")
    destination = tmp_path / "candidate.nut"
    with pytest.raises(Exception, match="local transform failed"):
        NativeEffectAdapter._render(
            str(FFMPEG), source, destination, 0, 24, NativeEffectPreset.WARM_FILM
        )
    assert not destination.exists() or destination.stat().st_size == 0
    source_text = (ROOT / "src/openjutsu/native_effect.py").read_text(encoding="utf-8")
    for forbidden in ("requests", "httpx", "socket", "urllib", "shell=True", "GPU"):
        assert forbidden not in source_text
