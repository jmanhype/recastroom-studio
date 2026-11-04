# SPDX-License-Identifier: MIT
"""Fail-closed completion gate for the M3 studio surface."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
from typing import Any

from openjutsu.m1_types import AttemptState, ExecutionMode, ReviewVerdict
from openjutsu.queue_service import QueueService
from openjutsu.recipe_gallery import RecipeGalleryService, public_gallery_json
from openjutsu.recipe_package_service import RecipePackageService
from openjutsu.workspace_store import WorkspaceStore, WorkspaceStoreError


_FORBIDDEN_PUBLIC = (
    "/users/", "workspace.sqlite3", "asset_id", "api_key", "credential",
    "authorization:", "127.0.0.1", "localhost", "/tmp/", "../",
)


def _json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return value


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open(mode="rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _check(name: str, passed: bool, evidence: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "status": "pass" if passed else "fail", "evidence": evidence}


def _public_safe(value: object) -> bool:
    text = json.dumps(value, sort_keys=True).lower()
    return not any(item in text for item in _FORBIDDEN_PUBLIC)


def _operator_acceptance(path: Path, export_sha: str, provenance_sha: str) -> dict[str, Any]:
    if not path.is_file():
        return {"recorded": False}
    try:
        value = _json(path)
        valid = (
            value.get("schema_version") == 1
            and value.get("operator") == "Jay"
            and value.get("verdict") == "accepted"
            and isinstance(value.get("accepted_at"), str)
            and value["accepted_at"].endswith("Z")
            and isinstance(value.get("review_medium"), str)
            and bool(value["review_medium"].strip())
            and value.get("m3_export_sha256") == export_sha
            and value.get("provenance_sha256") == provenance_sha
            and value.get("gate_scope") == "m3_studio_surface_only"
        )
        return {
            "recorded": True,
            "verdict": value.get("verdict"),
            "accepted_at": value.get("accepted_at"),
            "export_hash_matches": value.get("m3_export_sha256") == export_sha,
            "provenance_hash_matches": value.get("provenance_sha256") == provenance_sha,
            "scope_matches": value.get("gate_scope") == "m3_studio_surface_only",
            "valid": valid,
        }
    except (OSError, ValueError, json.JSONDecodeError) as error:
        return {"recorded": True, "valid": False, "error": type(error).__name__}


def _probe(path: Path, ffprobe: str) -> dict[str, Any]:
    result = subprocess.run(
        [ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        check=True, capture_output=True, text=True, timeout=30,
    )
    value = json.loads(result.stdout)
    if not isinstance(value, dict):
        raise ValueError("ffprobe output is malformed")
    return value


def _package_check(store: WorkspaceStore, status: dict[str, Any], project_id: str):
    package_id = str(status["imported_package"]["package_id"])
    packages = RecipePackageService(store).list(project_id)
    package = next((item for item in packages if item.package_id == package_id), None)
    package_hash = hashlib.sha256(package.to_json().encode("utf-8")).hexdigest() if package else ""
    package_passed = (
        package is not None
        and package_hash == status["imported_package"]["exact_package_bytes_sha256"]
        and package.manifest.canonical_sha256 == status["imported_package"]["manifest_content_sha256"]
        and package.provenance.owner_approved is True
    )
    package_check = _check("valid_imported_recipe_package", package_passed, {
        "package_id": package_id,
        "exact_package_bytes_sha256": package_hash,
    })
    return package_check, package_id, package_hash


def _operation_check(
    store: WorkspaceStore,
    status: dict[str, Any],
    project_id: str,
    operation_specs: list[dict[str, Any]],
):
    operations = [
        store.get_operation(project_id, str(spec["operation_id"]))
        for spec in operation_specs
    ]
    attempts = [
        store.get_attempt(project_id, str(spec["attempt_id"]))
        for spec in operation_specs
    ]
    operation_passed = (
        _typed_operations_match(operations, status)
        and len(attempts) == 2
        and _attempts_match(attempts, operations)
        and len({item.client_request_id for item in attempts}) == 2
        and [item.client_request_id for item in attempts] == [
            str(spec["client_request_id"]) for spec in operation_specs
        ]
    )
    operation_check = _check("deterministic_fresh_rerender_operation", operation_passed, {
        "operation_ids": [item.id for item in operations],
        "recipe_id": status["recipe"]["recipe_id"],
        "attempt_states": [item.state.value for item in attempts],
        "attempt_modes": [item.mode.value for item in attempts],
    })
    return operation_check, operations, attempts


def _typed_operations_match(operations: list[Any], status: dict[str, Any]) -> bool:
    return len(operations) == 2 and all(
        json.loads(item.canonical_json).get("recipe_manifest") == status["recipe"]
        and item.pin.raw_graph_sha256 == status["recipe"]["graph_sha256"]
        for item in operations
    )


def _attempts_match(attempts: list[Any], operations: list[Any]) -> bool:
    return (
        all(item.state is AttemptState.COMPLETED for item in attempts)
        and all(item.mode is ExecutionMode.DRY_RUN for item in attempts)
        and all(
            item.operation_id == operation.id
            for item, operation in zip(attempts, operations, strict=True)
        )
    )

def _queue_check(store: WorkspaceStore, project_id: str, attempts: list[Any]):
    queue_items = {item.attempt_id: item for item in QueueService(store).list(project_id)}
    queue_passed = all(
        attempt_id in queue_items and queue_items[attempt_id].state == "completed"
        and queue_items[attempt_id].execution_class == "non_inference"
        for attempt_id in (item.id for item in attempts)
    )
    queue_check = _check("durable_queue_after_restart", queue_passed, {
        "completed_attempts": len(queue_items),
    })
    return queue_check


def _review_check(store: WorkspaceStore, status: dict[str, Any], project_id: str):
    shot_id = str(status["shot_id"])
    scene_id = str(status["scene_revision_id"])
    takes = store.list_attached_takes(project_id, scene_id, shot_id)
    first_take = store.get_take(project_id, str(status["takes"]["keeper_take_id"]))
    rerender_take = store.get_take(project_id, str(status["takes"]["rerender_take_id"]))
    reviews = store.list_reviews(first_take.id)
    selections = store.list_selections(project_id, scene_id, shot_id)
    review_passed = (
        first_take.qualified and first_take.origin == "dry_run"
        and rerender_take.qualified and rerender_take.origin == "dry_run"
        and len(takes) == 2
        and len(reviews) == 1
        and reviews[0].verdict is ReviewVerdict.KEEPER
        and selections[-1].take_id == first_take.id
        and selections[-1].revision == status["selection"]["revision"]
    )
    review_check = _check("explicit_append_only_review_selection", review_passed, {
        "review_count": len(reviews),
        "selected_take_id": selections[-1].take_id if selections else None,
        "selection_revision": selections[-1].revision if selections else None,
    })
    return review_check

def _export_check(
    store: WorkspaceStore, status: dict[str, Any], project_id: str, root: Path,
):
    export_id = str(status["export"]["export_id"])
    exported = store.get_export(project_id, export_id)
    export_path = root / "final" / "fixed-export.mp4"
    export_sha = _sha256(export_path)
    checks_json = json.loads(exported.checks_json)
    export_passed = (
        exported.state == "completed"
        and exported.id == export_id
        and exported.sha256 == status["export"]["sha256"] == export_sha
        and store.resolve_asset(str(exported.asset_id)).record.sha256 == export_sha
        and checks_json.get("audio", {}).get("policy") == "source_edit_map"
        and checks_json.get("integrity", {}).get("output_sha256") == export_sha
    )
    export_check = _check("immutable_exact_media_export", export_passed, {
        "export_id": export_id,
        "sha256": export_sha,
    })
    return export_check, export_sha


def _media_check(status: dict[str, Any], root: Path, export_path: Path, ffprobe: str):
    probe = _probe(export_path, ffprobe)
    streams = probe.get("streams", [])
    video = next((item for item in streams if item.get("codec_type") == "video"), {})
    audio = next((item for item in streams if item.get("codec_type") == "audio"), {})
    audio_analysis = _json(root / "final" / "audio_analysis.json")
    contact_path = root / "final" / "contact-sheet.jpg"
    media_passed = (
        video.get("codec_name") == "h264"
        and audio.get("codec_name") == "aac"
        and int(video.get("nb_frames", 0)) == status["export"]["frame_count"]
        and int(audio.get("channels", 0)) == status["export"]["audio_channels"]
        and contact_path.is_file()
        and _sha256(contact_path) == status["media"]["contact_sheet_sha256"]
        and audio_analysis.get("dialogue_assumed") is False
        and audio_analysis.get("sample_rate") == 16000
    )
    media_check = _check("operator_media_review_artifacts", media_passed, {
        "frame_count": int(video.get("nb_frames", 0)),
        "audio_channels": int(audio.get("channels", 0)),
        "contact_sheet_sha256": _sha256(contact_path) if contact_path.is_file() else None,
    })
    return media_check

def _provenance_check(
    store: WorkspaceStore,
    status: dict[str, Any],
    project_id: str,
    package_id: str,
    operations: list[Any],
    root: Path,
):
    provenance_path = root / "final" / "provenance.json"
    provenance = _json(provenance_path)
    gallery = RecipeGalleryService(store).gallery_entries(project_id, limit=1)
    gallery_json = public_gallery_json(gallery)
    provenance_sha = _sha256(provenance_path)
    provenance_passed = (
        isinstance(provenance.get("operation"), list)
        and len(provenance["operation"]) == len(operations)
        and all(item.get("recipe_manifest") == status["recipe"] for item in provenance["operation"])
        and provenance.get("gallery", [{}])[0].get("package_id") == package_id
        and provenance_sha == status["provenance"]["sha256"]
        and _public_safe(provenance)
        and _public_safe(gallery_json)
    )
    provenance_check = _check("public_safe_deterministic_provenance", provenance_passed, {
        "provenance_sha256": provenance_sha,
        "gallery_entry_count": len(gallery),
    })
    return provenance_check, provenance_sha

def _browser_phase(root: Path, phase: str) -> dict[str, Any]:
    receipt_path = root / "browser" / f"{phase}.json"
    screenshot_path = root / "browser" / f"{phase}.png"
    receipt = _json(receipt_path)
    return {
        "phase": phase,
        "receipt_sha256": _sha256(receipt_path) if receipt_path.is_file() else None,
        "screenshot_sha256": _sha256(screenshot_path) if screenshot_path.is_file() else None,
        "errors": receipt.get("errors"),
        "provider_requests": [
            item for item in receipt.get("requests", [])
            if "provider" in str(item.get("url", "")).lower()
            or "run.comfy" in str(item.get("url", "")).lower()
        ],
    }


def _browser_check(status: dict[str, Any], root: Path):
    browser_status = status["browser"]
    browser_checks = [_browser_phase(root, phase) for phase in ("phase1", "phase2")]
    browser_passed = all(
        item["receipt_sha256"] == browser_status[f"{item['phase']}_receipt_sha256"]
        and item["screenshot_sha256"] == browser_status[f"{item['phase']}_screenshot_sha256"]
        and item["errors"] == []
        and not item["provider_requests"]
        for item in browser_checks
    )
    browser_check = _check("real_restart_browser_journey", browser_passed, {
        "phases": browser_checks,
    })
    return browser_check

def _scope_check(status: dict[str, Any]):
    scope = status.get("scope", {})
    scope_passed = (
        scope.get("implemented") == "m3_studio_surface"
        and isinstance(scope.get("v04_out_of_scope"), list)
        and "public_publication" in scope["v04_out_of_scope"]
        and "developer_platform" in scope["v04_out_of_scope"]
    )
    scope_check = _check("scope_separates_v04", scope_passed, {
        "implemented": scope.get("implemented"),
        "v04_out_of_scope": scope.get("v04_out_of_scope", []),
    })
    return scope_check

def _evaluate(root: Path, *, ffprobe: str) -> dict[str, Any]:
    root = root.resolve(strict=True)
    status = _json(root / "status.json")
    store = WorkspaceStore(root / "workspace")
    project_id = str(status["project_id"])
    operation_specs = status["operations"]
    package_check, package_id, package_hash = _package_check(store, status, project_id)
    operation_check, operations, _attempts = _operation_check(
        store, status, project_id, operation_specs
    )
    queue_check = _queue_check(store, project_id, _attempts)
    review_check = _review_check(store, status, project_id)
    export_check, export_sha = _export_check(store, status, project_id, root)
    media_check = _media_check(status, root, root / "final" / "fixed-export.mp4", ffprobe)
    provenance_check, provenance_sha = _provenance_check(
        store, status, project_id, package_id, operations, root
    )
    browser_check = _browser_check(status, root)
    scope_check = _scope_check(status)
    acceptance = _operator_acceptance(
        root / "final" / "operator-acceptance.json", export_sha, provenance_sha
    )
    checks = [
        package_check, operation_check, queue_check, review_check, export_check,
        media_check, provenance_check, browser_check, scope_check,
        _check("operator_final_acceptance", acceptance.get("valid") is True, acceptance),
    ]
    failed = [item["name"] for item in checks if item["status"] != "pass"]
    return {
        "schema_version": 1,
        "state": "complete" if not failed else "incomplete",
        "failed_checks": failed,
        "checks": checks,
        "hashes": {
            "fixed_export_sha256": export_sha,
            "provenance_sha256": provenance_sha,
            "imported_package_sha256": package_hash,
        },
    }


def evaluate_m3_completion(root: Path, *, ffprobe: str = "ffprobe") -> dict[str, Any]:
    """Return a public-safe, fail-closed M3 promotion result."""
    try:
        return _evaluate(root, ffprobe=ffprobe)
    except (
        OSError, ValueError, KeyError, TypeError, AttributeError, json.JSONDecodeError,
        subprocess.SubprocessError, WorkspaceStoreError,
    ) as error:
        return {
            "schema_version": 1,
            "state": "incomplete",
            "failed_checks": ["evidence_readable"],
            "checks": [_check("evidence_readable", False, {"error": type(error).__name__})],
            "hashes": {},
        }
