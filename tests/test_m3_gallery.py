# SPDX-License-Identifier: MIT
"""Public-safe local gallery projection and import proofs."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3

import requests

from openjutsu.m1_types import Readiness
from openjutsu.recipe_manifest import RecipeManifest, RecipePackage, RecipeRuntimeRole
from openjutsu.recipe_manifest_service import RecipeManifestService
from openjutsu.recipe_package_service import RecipePackageService
from openjutsu.recipe_gallery import (
    RecipeGalleryService,
    public_gallery_json,
)
from openjutsu.workspace_store import WorkspaceStore
from test_m3_catalog import BUILTIN_RECIPE_IDENTITIES, imported_manifest
from test_m3_recipe_packages import project_recipe
from tools.foundation_runtime import FoundationServer, free_loopback_port


def gallery_package(store: WorkspaceStore, project_id: str, recipe_id: str):
    payload = imported_manifest().as_dict()
    payload.update({
        "recipe_id": recipe_id,
        "version": "v1",
        "name": f"Gallery {recipe_id}",
        "summary": f"Public-safe package for {recipe_id}.",
    })
    payload["canonical_sha256"] = RecipeManifest.calculate_hash(payload)
    manifest = RecipeManifest.from_json(payload)
    RecipeManifestService(store, builtin_identities=BUILTIN_RECIPE_IDENTITIES).save(
        project_id, manifest
    )
    package = RecipePackageService(store).export_package(
        project_id, manifest.recipe_id, manifest.version,
        owner_approved=True, source="Owner project", license="MIT",
        wording="Owner-approved local gallery package without private workspace facts.",
    )
    return manifest, package


def readiness() -> dict[RecipeRuntimeRole, Readiness]:
    return {
        RecipeRuntimeRole.LOCAL_COMFYUI: Readiness(
            True, "local_ready", "Local runtime is ready for availability metadata only."
        )
    }


def test_gallery_is_ordered_paginated_private_excluded_and_never_fake_production(tmp_path: Path) -> None:
    store, project_id, _private_manifest = project_recipe(tmp_path)
    private, private_package = gallery_package(store, project_id, "private-recipe")
    RecipePackageService(store).import_package(project_id, private_package)
    _alpha, alpha = gallery_package(store, project_id, "alpha-recipe")
    _beta, beta = gallery_package(store, project_id, "beta-recipe")
    service = RecipeGalleryService(store, readiness_by_role=readiness())
    service.approve(project_id, beta)
    service.approve(project_id, alpha)

    entries = service.gallery_entries(project_id)
    assert [entry.recipe_id for entry in entries] == ["alpha-recipe", "beta-recipe"]
    assert private.recipe_id not in [entry.recipe_id for entry in entries]
    assert [entry.package_id for entry in entries] == [alpha.package_id, beta.package_id]
    assert all(entry.availability == "needs_review" for entry in entries)
    assert all("does not replace production review" in entry.availability_reason for entry in entries)
    assert service.gallery_entries(project_id, limit=1, offset=0)[0].recipe_id == "alpha-recipe"
    assert service.gallery_entries(project_id, limit=1, offset=1)[0].recipe_id == "beta-recipe"

    payload = public_gallery_json(entries)
    text = json.dumps(payload, sort_keys=True)
    assert not any(value in text.lower() for value in (
        "/users/", "workspace.sqlite3", "asset_id", "api_key", "credential",
        "authorization:", "127.0.0.1", "localhost", "/tmp/", "../",
    ))
    assert all(
        item["exact_package_bytes_sha256"] == hashlib.sha256(
            item["canonical_json"].encode("utf-8")
        ).hexdigest() for item in payload
    )


def test_real_http_gallery_import_is_validated_and_never_executes(tmp_path: Path) -> None:
    store, project_id, _manifest = project_recipe(tmp_path)
    _gallery_manifest, package = gallery_package(store, project_id, "http-gallery")
    RecipeGalleryService(store, readiness_by_role=readiness()).approve(project_id, package)
    target = store.create_project("Gallery Import Target")
    server = FoundationServer(free_loopback_port(), store.root, tmp_path / "server.log", test_lifespan="off")
    server.start()
    try:
        listed = requests.get(f"{server.base_url}/api/recipes/v1/gallery", timeout=10)
        assert listed.status_code == 200
        entries = listed.json()
        assert [item["package_id"] for item in entries] == [package.package_id]
        assert entries[0]["provenance"]["owner_approved"] is True
        assert entries[0]["runtime"]["role"] == "local_comfyui"
        assert entries[0]["models"]
        assert entries[0]["cost"]["uncertainty"]

        bad = dict(entries[0])
        bad["unexpected"] = True
        refused = requests.post(
            f"{server.base_url}/api/projects/{target.project_id}/recipe-packages",
            json=bad, timeout=10,
        )
        assert refused.status_code == 422

        accepted = requests.post(
            f"{server.base_url}/api/projects/{target.project_id}/recipe-packages",
            json=json.loads(entries[0]["canonical_json"]), timeout=10,
        )
        assert accepted.status_code == 201
    finally:
        server.stop()

    assert RecipePackageService(WorkspaceStore(store.root)).list(target.project_id) == (package,)
    with sqlite3.connect(store.root / "workspace.sqlite3") as db:
        assert db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM attempt_events").fetchone()[0] == 0
