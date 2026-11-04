# SPDX-License-Identifier: MIT
"""Canonical private recipe-package export proofs."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from openjutsu.recipe_manifest_service import RecipeManifestService
from openjutsu.recipe_package_service import (
    RecipePackageService,
    RecipePackageServiceError,
    package_id_for,
    receipt_for,
)
from openjutsu.workspace_store import WorkspaceStore
from test_m3_catalog import BUILTIN_RECIPE_IDENTITIES, imported_manifest


def project_recipe(tmp_path: Path) -> tuple[WorkspaceStore, str, object]:
    store = WorkspaceStore(tmp_path / "workspace")
    project = store.create_project("Package Source")
    manifest = imported_manifest()
    RecipeManifestService(store, builtin_identities=BUILTIN_RECIPE_IDENTITIES).save(
        project.project_id, manifest
    )
    return store, project.project_id, manifest


def test_export_requires_owner_approval_and_provenance(tmp_path: Path) -> None:
    store, project_id, manifest = project_recipe(tmp_path)
    service = RecipePackageService(store)
    with pytest.raises(RecipePackageServiceError, match="owner approval"):
        service.export_package(
            project_id, manifest.recipe_id, manifest.version,
            owner_approved=False, source="Owner project", license="MIT",
            wording="Owner-approved private transfer.",
        )
    with pytest.raises(RecipePackageServiceError, match="invalid package provenance"):
        service.export_package(
            project_id, manifest.recipe_id, manifest.version,
            owner_approved=True, source="", license="MIT", wording="Owner approved.",
        )


def test_export_is_deterministic_and_hashes_have_distinct_meanings(tmp_path: Path) -> None:
    store, project_id, manifest = project_recipe(tmp_path)
    service = RecipePackageService(store)
    first = service.export_package(
        project_id, manifest.recipe_id, manifest.version,
        owner_approved=True, source="Owner project", license="MIT",
        wording="Owner-approved private transfer without workspace facts.",
    )
    second = service.export_package(
        project_id, manifest.recipe_id, manifest.version,
        owner_approved=True, source="Owner project", license="MIT",
        wording="Owner-approved private transfer without workspace facts.",
    )
    assert first == second and first.to_json() == second.to_json()
    assert first.package_id == package_id_for(manifest)
    receipt = receipt_for(first)
    exact = hashlib.sha256(receipt.canonical_json.encode("utf-8")).hexdigest()
    assert receipt.exact_byte_sha256 == exact
    assert receipt.manifest_content_sha256 == manifest.canonical_sha256
    assert receipt.exact_byte_sha256 != receipt.manifest_content_sha256
    serialized = json.dumps(receipt.as_dict(), sort_keys=True)
    assert not any(value in serialized.lower() for value in (
        "/users/", "workspace.sqlite3", "asset_id", "api_key", "credential",
        "authorization:", "127.0.0.1", "localhost",
    ))
