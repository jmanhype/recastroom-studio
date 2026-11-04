# SPDX-License-Identifier: MIT
"""Real SQLite persistence and immutability proofs for imported manifests."""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from openjutsu.recipe_manifest import RecipeManifest
from openjutsu.recipe_manifest_service import (
    RecipeManifestConflictError,
    RecipeManifestService,
    RecipeManifestServiceError,
)
from openjutsu.studio_catalog import BUILTIN_MANIFESTS, BUILTIN_RECIPE_IDENTITIES
from openjutsu.workspace_store import WorkspaceStore


def project_manifest(recipe_id: str = "project-story-recast") -> RecipeManifest:
    payload = BUILTIN_MANIFESTS[0].as_dict()
    payload.update({
        "recipe_id": recipe_id, "version": "v1", "name": "Project Story Recast",
        "summary": "A project-owned validated recipe.",
    })
    payload["canonical_sha256"] = RecipeManifest.calculate_hash(payload)
    return RecipeManifest.from_json(payload)


def service(store: WorkspaceStore) -> RecipeManifestService:
    return RecipeManifestService(store, builtin_identities=BUILTIN_RECIPE_IDENTITIES)


def asset_state(store: WorkspaceStore) -> tuple[tuple[str, str, int], ...]:
    return tuple(
        (item.filename, item.sha256, int(item.protected))
        for item in store.list_recipe_manifest_assets(next(
            project.project_id for project in store.list_projects()
        ))
    )


def test_manifest_repository_is_protected_idempotent_and_restart_durable(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    store = WorkspaceStore(root)
    project = store.create_project("Recipe Project")
    manifest = project_manifest()
    asset = service(store).save(project.project_id, manifest)
    assert service(store).save(project.project_id, manifest) == asset
    assert asset.protected and asset.role == "recipe_manifest"
    assert asset.sha256 == hashlib.sha256(manifest.to_json().encode()).hexdigest()
    assert service(store).list(project.project_id)[0] == manifest

    changed = manifest.as_dict(); changed["summary"] = "Changed bytes"
    changed["canonical_sha256"] = RecipeManifest.calculate_hash(changed)
    before = asset_state(store)
    with pytest.raises(RecipeManifestConflictError, match="different canonical bytes"):
        service(store).save(project.project_id, RecipeManifest.from_json(changed))
    assert asset_state(store) == before
    assert service(WorkspaceStore(root)).list(project.project_id)[0] == manifest


def test_project_recipes_are_separated_and_cannot_replace_builtins(tmp_path: Path) -> None:
    store = WorkspaceStore(tmp_path / "workspace")
    first, second = store.create_project("First"), store.create_project("Second")
    manifest = project_manifest()
    first_asset = service(store).save(first.project_id, manifest)
    second_asset = service(store).save(second.project_id, manifest)
    assert first_asset.asset_id != second_asset.asset_id
    assert [item.recipe_id for item in service(store).list(first.project_id)] == [
        manifest.recipe_id
    ]
    assert service(store).list(second.project_id)[0] == manifest
    with pytest.raises(RecipeManifestServiceError, match="built-in"):
        service(store).save(first.project_id, BUILTIN_MANIFESTS[0])
