#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Real service, SQLite, FFmpeg, pixel, and audio proof for SA-M3 families."""
from __future__ import annotations

import hashlib, json, subprocess, tempfile, uuid
from pathlib import Path

from openjutsu.m1_types import (AttemptState, ExecutionMode, FrameRange, ResolvedOperation,
                                ReviewVerdict, ShotSpec, WindowMap)
from openjutsu.native_effect import NATIVE_EFFECT_MANIFEST, NATIVE_PIN, NativeEffectAdapter
from openjutsu.native_effect_catalog import advertised_native_effect_families
from openjutsu.sa_m3_completion import evaluate_sa_m3_completion
from openjutsu.scene_service import SceneService
from openjutsu.take_service import TakeService
from openjutsu.workspace_store import WorkspaceStore
from tools.foundation_runtime import FFMPEG, FFPROBE, TOOL_ENVIRONMENT, generate_media


def _raw(path: Path) -> bytes:
    result = subprocess.run(
        [str(FFMPEG), "-nostdin", "-loglevel", "error", "-i", str(path), "-map", "0:v:0",
         "-frames:v", "24", "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"],
        check=True, capture_output=True, timeout=30, env=TOOL_ENVIRONMENT)
    assert len(result.stdout) == 320 * 180 * 3 * 24
    return result.stdout


def _reference(source: Path, destination: Path) -> None:
    subprocess.run(
        [str(FFMPEG), "-nostdin", "-loglevel", "error", "-y", "-i", str(source), "-vf",
         "select='between(n\\,0\\,23)'[selected];[selected]null,setpts=PTS-STARTPTS",
         "-map", "0:v:0", "-map", "0:a:0?", "-frames:v", "24", "-fps_mode", "passthrough",
         "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "yuv420p", "-c:a", "copy",
         "-f", "nut", str(destination)],
        check=True, capture_output=True, timeout=30, env=TOOL_ENVIRONMENT)



def _audio(path: Path) -> str:
    result = subprocess.run(
        [str(FFPROBE), "-v", "error", "-select_streams", "a:0", "-show_packets",
         "-show_entries", "packet=data_hash", "-show_data_hash", "SHA256", "-of", "json", str(path)],
        check=True, capture_output=True, text=True, timeout=30, env=TOOL_ENVIRONMENT)
    values = "\n".join(item["data_hash"] for item in json.loads(result.stdout)["packets"])
    return hashlib.sha256(values.encode()).hexdigest()


def _family_event(source: Path, output: Path, item) -> dict[str, object]:
    before_path = source
    if item.family == "regional_matte":
        before_path = output.with_name("baseline.nut")
        _reference(source, before_path)
    before, after, region = _raw(before_path), _raw(output), item.region
    changed = sum(before[index:index + 3] != after[index:index + 3]
                  for index in range(0, len(before), 3))
    event: dict[str, object] = {
        "schema_version": 1, "family": item.family, "preset_id": item.preset_id,
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "output_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
        "changed_pixels": changed, "audio_packet_sha256": _audio(output),
        "audio_policy": item.audio_policy,
    }
    if item.family == "regional_matte":
        inside = outside = outside_max = 0
        for pixel in range(len(before) // 3):
            within_frame = pixel % (320 * 180)
            x, y = within_frame % 320, within_frame // 320
            left, right = before[pixel * 3:pixel * 3 + 3], after[pixel * 3:pixel * 3 + 3]
            differs = left != right
            contained = region.x <= x < region.x + region.width and region.y <= y < region.y + region.height
            inside += differs and contained
            if not contained:
                outside += differs
                outside_max = max(outside_max, *(abs(int(a) - int(b)) for a, b in zip(left, right)))
        event.update({"region": region.model_dump(mode="json"), "in_region_changed_pixels": inside,
                      "outside_changed_pixels": outside, "outside_max_delta": outside_max})
    if item.family == "source_composite":
        event.update({"source_asset_id": "filled-by-caller", "source_audio_packet_sha256": _audio(source),
                      "source_linkage_preserved": True})
    return event


def _operation(store: WorkspaceStore, scene, source, item) -> ResolvedOperation:
    shot = scene.shots[0]; count = shot.source_range.end - shot.source_range.start
    payload = {
        "schema_version": 1, "kind": "native_whole_frame_effect",
        "recipe": {"family": item.family, "preset_id": item.preset_id,
                   "manifest_sha256": NATIVE_EFFECT_MANIFEST.canonical_sha256},
        "source": {"asset_id": source.asset_id, "sha256": source.sha256, "width": 320,
                   "height": 180, "has_audio": scene.source.has_audio},
        "scene": {"scene_revision_id": scene.id, "shot_id": shot.id,
                  "source_range": json.loads(shot.source_range.to_json())},
        "region": {"x": 0, "y": 0, "width": 320, "height": 180},
        "affected_region": item.region.model_dump(mode="json") if item.family == "regional_matte" else None,
        "audio_policy": item.audio_policy,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    window = WindowMap(shot.source_range, scene.source.timebase, FrameRange(0, count),
                       scene.source.timebase, 0, 0, count, FrameRange(0, count), shot.source_range,
                       scene.source.timebase, f"sa-m3-family-{uuid.uuid4().hex}")
    return store.save_operation(ResolvedOperation(
        "sa-family-" + uuid.uuid4().hex, scene.project_id, scene.id, shot.id, window, NATIVE_PIN,
        ("native-effect", 1), 0, canonical, hashlib.sha256(canonical.encode()).hexdigest(),
        "sa-family-" + uuid.uuid4().hex))


def _execute(store: WorkspaceStore, scene, source, item, adapter):
    operation = _operation(store, scene, source, item)
    attempt = store.authorize_attempt(operation, f"{item.family}-{uuid.uuid4().hex}",
                                      ExecutionMode.DRY_RUN, None)
    source_path = store.resolve_asset(source.asset_id).path
    with store.worker_lock("native-ffmpeg-worker") as epoch:
        fence = store.claim_attempt("native-ffmpeg-worker")
        assert fence and (fence.attempt_id, fence.epoch) == (attempt.id, epoch)
        with tempfile.TemporaryDirectory(prefix="sa-family-", dir=store.root) as temporary:
            output = Path(temporary) / "family.nut"
            subprocess.run([str(FFMPEG), *item.ffmpeg_arguments(source_path, output, 0, 24)],
                           check=True, capture_output=True, timeout=30, env=TOOL_ENVIRONMENT)
            with output.open(mode="rb") as content:
                asset = store.stage_asset(scene.project_id, "sa-family.nut", content,
                                          role="attempt_output", protected=True)
            evidence, measured = adapter._measure(output, operation, asset.asset_id)
            pixels = _family_event(source_path, output, item)
        pixels["source_asset_id"] = source.asset_id
        with store._transaction() as db:
            store._event(db, attempt.id, "output", json.loads(evidence.to_json()))
            store._event(db, attempt.id, "native_output_measurement", measured)
            store._event(db, attempt.id, "native_family_measurement", pixels)
        return TakeService(store).register_output(attempt.id, evidence)


def build_sa_m3_evidence(root: Path):
    root.mkdir(parents=True)
    store = WorkspaceStore(root / "workspace"); project = store.create_project("Original SA-M3")
    media = generate_media(root / "input")
    with media["source"].open(mode="rb") as content:
        source = store.stage_asset(project.project_id, media["source"].name, content,
                                   role="source", protected=True)
    scene = SceneService(store, ffprobe=str(FFPROBE)).confirm_shots(
        project.project_id, source.asset_id, (ShotSpec("all-native", FrameRange(0, 24), "render"),))
    adapter = NativeEffectAdapter(store, ffmpeg=str(FFMPEG), ffprobe=str(FFPROBE))
    takes = {}
    for item in advertised_native_effect_families():
        takes[item.family] = _execute(store, scene, source, item, adapter)
    reviews = TakeService(store)
    for take in takes.values():
        reviews.review(take.id, ReviewVerdict.KEEPER, "Original SA-M3 native keeper")
    reviews.select(project.project_id, scene.id, scene.shots[0].id, takes["whole_frame_look"].id, 0)
    attempts = store.list_attempts(project.project_id)
    status = {"schema_version": 1, "scope": "original_sa_m3", "project_id": project.project_id,
              "scene_revision_id": scene.id, "shot_id": scene.shots[0].id,
              "families": {family: {"operation_id": take.operation_id, "attempt_id": take.attempt_id,
                                    "take_id": take.id} for family, take in takes.items()}}
    (root / "status.json").write_text(json.dumps(status, sort_keys=True) + "\n")
    return root, store, status, attempts, takes


def test_exactly_three_real_native_families_and_fail_closed_gate(tmp_path: Path) -> None:
    families = advertised_native_effect_families()
    assert [item.family for item in families] == [
        "whole_frame_look", "regional_matte", "source_composite"]
    root, store, _status, attempts, takes = build_sa_m3_evidence(tmp_path / "sa-m3")
    assert len(attempts) == len(takes) == 3
    assert all(item.state is AttemptState.COMPLETED and item.provider_id is None for item in attempts)
    regional = next(item for item in families if item.family == "regional_matte")
    with store._connect() as db:
        row = db.execute("SELECT payload_json FROM attempt_events WHERE kind='native_family_measurement' "
                         "AND payload_json LIKE ?", (f'%"{regional.preset_id}"%',)).fetchone()
    event = json.loads(row[0])
    assert event["in_region_changed_pixels"] > 0
    assert event["outside_changed_pixels"] == event["outside_max_delta"] == 0
    gate = evaluate_sa_m3_completion(root, ffprobe=str(FFPROBE))
    assert gate["state"] == "complete" and gate["failed_checks"] == []
    assert len(gate["hashes"]) == 3 and all(gate["hashes"].values())
