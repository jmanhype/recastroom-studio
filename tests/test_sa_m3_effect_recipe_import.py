#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Real package, HTTP, SQLite, restart, ffprobe, and refusal proof for SA-M3 imports."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess

import pytest
import requests

from openjutsu.m1_types import FrameRange, ShotSpec, dto_json
from openjutsu.native_effect import NATIVE_EFFECT_MANIFEST, PixelRegion
from openjutsu.native_effect_contract import NativeEffectContract, validate_effect_compatibility
from openjutsu.recipe_manifest import RecipeManifest, RecipeManifestError, RecipePackage
from openjutsu.recipe_manifest_service import RecipeManifestService
from openjutsu.recipe_package_service import (RecipePackageConflictError, RecipePackageService,
                                              RecipePackageServiceError, package_id_for)
from openjutsu.scene_service import SceneService
from openjutsu.workspace_store import WorkspaceStore
from tools.foundation_runtime import FFPROBE, FoundationServer, free_loopback_port, generate_media


def _package(root: Path) -> tuple[WorkspaceStore, str, RecipePackage]:
    store = WorkspaceStore(root / "workspace")
    source = store.create_project("Native package source")
    RecipeManifestService(store).save(source.project_id, NATIVE_EFFECT_MANIFEST)
    package = RecipePackageService(store).export_package(
        source.project_id, NATIVE_EFFECT_MANIFEST.recipe_id, NATIVE_EFFECT_MANIFEST.version,
        owner_approved=True, source="Owner project", license="MIT",
        wording="Owner-approved private transfer without workspace facts.")
    return store, source.project_id, package


def _package_with_manifest(package: RecipePackage, mutate) -> RecipePackage:
    payload = package.manifest.as_dict(); mutate(payload)
    payload["canonical_sha256"] = RecipeManifest.calculate_hash(payload)
    manifest = RecipeManifest.from_json(payload)
    return RecipePackage.model_validate({
        "schema_version": 1, "package_id": package_id_for(manifest), "version": package.version,
        "shareability": "private", "provenance": package.provenance.model_dump(),
        "manifest": manifest.as_dict(),
    })


def _snapshot(root: Path, project_id: str) -> tuple[tuple, tuple]:
    with sqlite3.connect(root / "workspace" / "workspace.sqlite3") as db:
        assets = tuple(db.execute(
            "SELECT role,filename,sha256,protected FROM assets WHERE project_id=? "
            "ORDER BY role,filename", (project_id,)))
        counts = tuple(int(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                       for table in ("operations", "attempts", "attempt_events", "takes"))
    return assets, counts


def test_real_http_import_persists_idempotent_contract_and_never_queues(tmp_path: Path) -> None:
    store, _source_id, package = _package(tmp_path)
    target = store.create_project("HTTP native target"); service = RecipePackageService(store)
    before = _snapshot(tmp_path, target.project_id)
    assert before[1] == (0, 0, 0, 0)
    server = FoundationServer(free_loopback_port(), store.root, tmp_path / "server.log", test_lifespan="off")
    server.start()
    try:
        url = f"{server.base_url}/api/projects/{target.project_id}/recipe-packages"
        accepted = requests.post(url, json=package.as_dict(), timeout=10)
        assert accepted.status_code == 201, accepted.text
        receipt = accepted.json()
        assert receipt["hashes"]["manifest_content_sha256"] == package.manifest.canonical_sha256
        recipes = requests.get(f"{server.base_url}/api/recipes/v1",
                               params={"project_id": target.project_id}, timeout=10)
        assert recipes.status_code == 200, recipes.text
        imported = [item for item in recipes.json() if item["id"] == package.manifest.recipe_id]
        assert imported and imported[0]["canonical_sha256"] == package.manifest.canonical_sha256
        malformed = package.as_dict(); malformed["unexpected"] = True
        refused = requests.post(url, json=malformed, timeout=10)
        assert refused.status_code == 422, refused.text
    finally:
        server.stop()

    after_http = _snapshot(tmp_path, target.project_id)
    assert [row[0] for row in after_http[0]] == ["native_effect_contract", "recipe_manifest", "recipe_package"]
    assert after_http[1] == (0, 0, 0, 0); assert service.list(target.project_id) == (package,)
    contract = NativeEffectContract.from_recipe(package.manifest)
    assert service.list_native_effect_contracts(target.project_id) == (contract,)
    record = store.list_recipe_package_assets(target.project_id)[0]
    assert service.import_package(target.project_id, package) == record
    assert _snapshot(tmp_path, target.project_id) == after_http
    assert not any(word in contract.to_json().lower() for word in (
        "provider", "model", "gpu", "spend", "url", "path", "credential", "caller"))

    changed = package.as_dict(); changed["provenance"]["wording"] = "Changed bytes"
    provider = _package_with_manifest(package, lambda value: value.update(
        runtime={"role": "official_sdk", "graph_sha256": "a" * 64,
                 "readiness_check": "official_sdk", "concurrency_policy": "single_flight"},
        cost={"state": "provider_estimate_unavailable", "basis": "Usage is owner-specific.",
              "uncertainty": "Pricing can change."}))
    modeled = _package_with_manifest(package, lambda value: value.update(
        models=[{"filename": "weights.safetensors", "role": "video_generator"}]
    ))
    unknown = _package_with_manifest(package, lambda value: value.update(recipe_id="unknown-family"))
    for candidate in (RecipePackage.from_json(changed), provider, modeled, unknown):
        with pytest.raises((RecipePackageConflictError, RecipePackageServiceError)):
            service.import_package(target.project_id, candidate)
    assert _snapshot(tmp_path, target.project_id) == after_http
    for unsafe in ("https://owner.example/package", "/tmp/package", "../package"):
        unsafe_payload = package.as_dict(); unsafe_payload["provenance"]["source"] = unsafe
        with pytest.raises(RecipeManifestError):
            RecipePackage.from_json(unsafe_payload)
    bad_hash = package.manifest.as_dict(); bad_hash["canonical_sha256"] = "b" * 64
    with pytest.raises(RecipeManifestError):
        RecipeManifest.from_json(bad_hash)
    preset = contract.as_dict(); preset["allowed_presets"] = ["unknown"]
    preset["contract_sha256"] = NativeEffectContract.calculate_hash(preset)
    with pytest.raises(ValueError): NativeEffectContract.model_validate(preset)

    reopened_service = RecipePackageService(WorkspaceStore(store.root))
    assert reopened_service.list(target.project_id) == (package,)
    assert reopened_service.list_native_effect_contracts(target.project_id) == (contract,)
    assert _snapshot(tmp_path, target.project_id) == after_http


def test_real_ffprobe_compatibility_and_foreign_scope_refuse_without_mutation(tmp_path: Path) -> None:
    store = WorkspaceStore(tmp_path / "workspace"); project = store.create_project("Compatibility")
    media = generate_media(tmp_path / "input")
    with media["source"].open(mode="rb") as content:
        source = store.stage_asset(project.project_id, media["source"].name, content, role="source", protected=True)
    scenes = SceneService(store, ffprobe=str(FFPROBE))
    scene = scenes.confirm_shots(project.project_id, source.asset_id,
                                 (ShotSpec("look", FrameRange(0, 24), "render"),))
    timing = scenes.probe_source(source.asset_id)
    payload = json.loads(subprocess.run(
        [str(FFPROBE), "-v", "error", "-show_entries", "stream=codec_type,width,height",
         "-of", "json", str(store.resolve_asset(source.asset_id).path)],
        check=True, capture_output=True, text=True, timeout=30,
    ).stdout)
    video = next(item for item in payload["streams"] if item["codec_type"] == "video")
    width, height = int(video["width"]), int(video["height"])
    facts: dict[str, object] = {
        "project_id": project.project_id, "asset_id": source.asset_id, "sha256": source.sha256,
        "media_type": source.media_type, "width": width, "height": height,
        "frame_count": timing.frame_count, "timebase": dto_json(timing.timebase), "cfr": timing.cfr,
    }
    contract = NativeEffectContract.from_recipe(NATIVE_EFFECT_MANIFEST)
    region = PixelRegion(x=0, y=0, width=width, height=height)
    before = _snapshot(tmp_path, project.project_id)
    ready = validate_effect_compatibility(contract, scene, facts, region)
    assert (ready.ready, ready.code) == (True, "native_effect_compatible")
    bad_facts = (
        {**facts, "asset_id": "foreign"}, {**facts, "sha256": "a" * 64},
        {**facts, "width": width - 1}, {**facts, "height": height - 1},
        {**facts, "frame_count": 23}, {**facts, "timebase": {"num": 1, "den": 25}},
        {**facts, "cfr": False}, {**facts, "media_type": "video/quicktime"},
    )
    assert all(not validate_effect_compatibility(contract, scene, item, region).ready
               for item in bad_facts)
    bad_regions = (
        PixelRegion(x=1, y=0, width=width, height=height),
        PixelRegion(x=0, y=0, width=width - 1, height=height),
        PixelRegion(x=0, y=0, width=width, height=height - 1),
    )
    assert all(validate_effect_compatibility(contract, scene, facts, item).code == "region_mismatch"
               for item in bad_regions)
    foreign_project = store.create_project("Foreign scope")
    with media["source"].open(mode="rb") as content:
        foreign_source = store.stage_asset(foreign_project.project_id, "foreign.mp4", content,
                                           role="source", protected=True)
    foreign_scene = scenes.confirm_shots(foreign_project.project_id, foreign_source.asset_id,
                                         (ShotSpec("foreign", FrameRange(0, 24), "render"),))
    foreign = validate_effect_compatibility(contract, foreign_scene, facts, region)
    assert (foreign.ready, foreign.code) == (False, "source_scope_mismatch")
    assert _snapshot(tmp_path, project.project_id) == before
