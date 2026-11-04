# SPDX-License-Identifier: MIT
"""Fail-closed completion gate for the original SA-M3 native families."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
from typing import Any

from openjutsu.m1_types import AttemptState, ExecutionMode, ReviewVerdict
from openjutsu.native_effect import NATIVE_EFFECT_MANIFEST, NATIVE_PIN
from openjutsu.native_effect_catalog import advertised_native_effect_families
from openjutsu.workspace_store import WorkspaceStore, WorkspaceStoreError


def _check(name: str, passed: bool, evidence: dict[str, object]) -> dict[str, object]:
    return {"name": name, "status": "pass" if passed else "fail", "evidence": evidence}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open(mode="rb") as content:
        for block in iter(lambda: content.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _run(tool: str, arguments: list[str]) -> dict[str, Any]:
    result = subprocess.run(
        [tool, *arguments], check=True, capture_output=True, text=True, timeout=30
    )
    value = json.loads(result.stdout)
    if not isinstance(value, dict):
        raise ValueError("media tool output is malformed")
    return value


def _probe(tool: str, path: Path) -> dict[str, Any]:
    return _run(tool, [
        "-v", "error", "-count_frames", "-show_entries",
        "stream=codec_type,width,height,nb_read_frames", "-of", "json", str(path)
    ])


def _event(store: WorkspaceStore, attempt_id: str, kind: str) -> dict[str, Any]:
    with store._connect() as db:
        row = db.execute(
            "SELECT payload_json FROM attempt_events WHERE attempt_id=? AND kind=? "
            "ORDER BY sequence DESC LIMIT 1", (attempt_id, kind)
        ).fetchone()
    value = json.loads(row[0]) if row is not None else {}
    return value if isinstance(value, dict) else {}


def _records(store: WorkspaceStore, status: dict[str, Any], item, ffprobe: str):
    spec = status.get("families", {}).get(item.family)
    if not isinstance(spec, dict):
        return None
    try:
        operation = store.get_operation(str(status["project_id"]), str(spec["operation_id"]))
        attempt = store.get_attempt(str(status["project_id"]), str(spec["attempt_id"]))
        take = store.get_take(str(status["project_id"]), str(spec["take_id"]))
        scene = store.get_scene_revision(operation.project_id, operation.scene_revision_id)
        source = store.resolve_asset(scene.source.asset_id).record
        output = store.resolve_asset(take.output.asset_id)
        manifest = json.loads(operation.canonical_json)
        streams = _probe(ffprobe, output.path).get("streams", [])
        video = next((entry for entry in streams if entry.get("codec_type") == "video"), {})
        measured = _event(store, attempt.id, "native_output_measurement")
        pixels = _event(store, attempt.id, "native_family_measurement")
    except (KeyError, TypeError, StopIteration, json.JSONDecodeError,
            WorkspaceStoreError, subprocess.SubprocessError):
        return None
    return operation, attempt, take, scene, source, output, manifest, video, measured, pixels


def _manifest_ok(operation, manifest, scene, source, item) -> bool:
    recipe = manifest.get("recipe", {})
    full = {"x": 0, "y": 0, "width": manifest.get("source", {}).get("width", 0),
            "height": manifest.get("source", {}).get("height", 0)}
    return (
        operation.pin == NATIVE_PIN
        and operation.fingerprint == hashlib.sha256(operation.canonical_json.encode()).hexdigest()
        and manifest.get("kind") == "native_whole_frame_effect"
        and recipe.get("family", "whole_frame_look") == item.family
        and recipe.get("preset_id", recipe.get("preset")) == item.preset_id
        and recipe.get("manifest_sha256") == NATIVE_EFFECT_MANIFEST.canonical_sha256
        and manifest.get("source", {}).get("asset_id") == source.asset_id
        and manifest.get("source", {}).get("sha256") == source.sha256 == scene.source.sha256
        and manifest.get("region") == full
        and manifest.get("affected_region") == (
            item.region.model_dump(mode="json") if item.family == "regional_matte" else None
        )
        and manifest.get("audio_policy") == item.audio_policy
    )


def _lineage_ok(attempt, take, operation, source, output, digest) -> bool:
    return (
        attempt.operation_id == operation.id and attempt.id == take.attempt_id
        and attempt.mode is ExecutionMode.DRY_RUN
        and attempt.state is AttemptState.COMPLETED and attempt.provider_id is None
        and take.operation_id == operation.id and take.origin == "dry_run"
        and take.qualified and source.role == "source" and source.protected
        and output.record.role == "attempt_output" and output.record.protected
        and output.record.size_bytes > 0 and digest == take.output.sha256
    )


def _measured_ok(take, scene, video, audio_count, measured, pixels, item, source, full) -> bool:
    return (
        int(video.get("nb_read_frames", 0)) == take.output.frame_count > 0
        and int(video.get("width", 0)) == full["width"] and int(video.get("height", 0)) == full["height"]
        and audio_count == int(scene.source.has_audio)
        and (measured.get("sha256"), measured.get("frame_count"), measured.get("width"),
             measured.get("height")) == (take.output.sha256, take.output.frame_count,
                                         full["width"], full["height"])
        and (pixels.get("schema_version"), pixels.get("family"), pixels.get("preset_id"),
             pixels.get("source_sha256"), pixels.get("output_sha256"),
             pixels.get("audio_policy")) == (1, item.family, item.preset_id, source.sha256,
                                             take.output.sha256, item.audio_policy)
    )


def _family_rule(pixels, source, item) -> bool:
    if item.family == "regional_matte":
        return (pixels.get("region") == item.region.model_dump(mode="json")
                and isinstance(pixels.get("outside_max_delta"), int)
                and pixels["outside_max_delta"] <= item.outside_region_tolerance
                and pixels.get("outside_changed_pixels") == 0
                and isinstance(pixels.get("in_region_changed_pixels"), int)
                and pixels["in_region_changed_pixels"] > 0)
    elif item.family == "source_composite":
        return (pixels.get("source_asset_id") == source.asset_id
                and pixels.get("source_audio_packet_sha256") == pixels.get("audio_packet_sha256")
                and pixels.get("source_linkage_preserved") is True)
    else:
        return isinstance(pixels.get("changed_pixels"), int) and pixels["changed_pixels"] > 0


def _family(store: WorkspaceStore, status: dict[str, Any], item, ffprobe: str) -> tuple[bool, dict]:
    records = _records(store, status, item, ffprobe)
    if records is None:
        return False, {"operation_recorded": False}
    operation, attempt, take, scene, source, output, manifest, video, measured, pixels = records
    full = {"x": 0, "y": 0, "width": manifest.get("source", {}).get("width", 0),
            "height": manifest.get("source", {}).get("height", 0)}
    digest = _sha256(output.path)
    audio_count = sum(entry.get("codec_type") == "audio"
                      for entry in _probe(ffprobe, output.path).get("streams", []))
    passed = (
        _manifest_ok(operation, manifest, scene, source, item)
        and _lineage_ok(attempt, take, operation, source, output, digest)
        and _measured_ok(take, scene, video, audio_count, measured, pixels, item, source, full)
        and _family_rule(pixels, source, item)
    )
    return passed, {"attempt_state": attempt.state.value,
                    "frame_count": take.output.frame_count, "sha256": digest}


def _review(store: WorkspaceStore, status: dict[str, Any]) -> bool:
    specs = status.get("families", {}).values()
    ids = {str(item["take_id"]) for item in specs if isinstance(item, dict) and "take_id" in item}
    reviews = all(len(records := store.list_reviews(take_id)) == 1
                  and records[0].verdict is ReviewVerdict.KEEPER for take_id in ids)
    selected = store.list_selections(
        str(status["project_id"]), str(status["scene_revision_id"]), str(status["shot_id"])
    )
    return len(ids) == 3 and reviews and len(selected) == 1 and selected[0].take_id in ids


def _evaluate(root: Path, *, ffprobe: str) -> dict[str, object]:
    status = json.loads((root / "status.json").read_text(encoding="utf-8"))
    if not isinstance(status, dict):
        raise ValueError("status must be an object")
    store = WorkspaceStore(root.resolve(strict=True) / "workspace")
    items = advertised_native_effect_families()
    catalog_ok = (status.get("schema_version") == 1
                  and status.get("scope") == "original_sa_m3" and len(items) == 3
                  and set(status.get("families", {})) == {item.family for item in items})
    results = [_family(store, status, item, ffprobe) for item in items]
    checks = [_check("exact_advertised_catalog", catalog_ok, {"family_count": len(items)})]
    checks += [_check(f"real_{item.family}_output", ok, evidence)
               for item, (ok, evidence) in zip(items, results, strict=True)]
    checks.append(_check("explicit_keeper_review_selection", _review(store, status), {
        "reviewed_families": len(status.get("families", {}))
    }))
    failed = [str(check["name"]) for check in checks if check["status"] != "pass"]
    return {"schema_version": 1, "state": "complete" if not failed else "incomplete",
            "failed_checks": failed, "checks": checks,
            "hashes": {item.family: result[1].get("sha256")
                       for item, result in zip(items, results)}}


def evaluate_sa_m3_completion(root: Path, *, ffprobe: str = "ffprobe") -> dict[str, object]:
    """Return a public-safe result; malformed or missing evidence is incomplete."""
    try:
        return _evaluate(root, ffprobe=ffprobe)
    except (OSError, ValueError, TypeError, KeyError, IndexError, StopIteration,
            json.JSONDecodeError, sqlite3.Error, subprocess.SubprocessError,
            WorkspaceStoreError) as error:
        return {"schema_version": 1, "state": "incomplete",
                "failed_checks": ["evidence_readable"],
                "checks": [_check("evidence_readable", False, {"error": type(error).__name__})],
                "hashes": {}}
