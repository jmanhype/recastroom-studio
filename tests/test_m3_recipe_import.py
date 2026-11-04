# SPDX-License-Identifier: MIT
"""Strict package import and real HTTP transfer proofs."""
from __future__ import annotations

import io
import json
from pathlib import Path
import sqlite3

import pytest
import requests

from openjutsu.recipe_manifest import RecipeManifestError
from openjutsu.recipe_manifest_service import RecipeManifestService
from openjutsu.recipe_package_service import (
    RecipePackageConflictError,
    RecipePackageService,
    RecipePackageServiceError,
    _package_filename,
    package_id_for,
    receipt_for,
)
from openjutsu.workspace_store import WorkspaceStore
from test_m3_catalog import BUILTIN_RECIPE_IDENTITIES
from test_m3_recipe_packages import project_recipe
from tools.foundation_runtime import FoundationServer, free_loopback_port


def durable_snapshot(root: Path, project_id: str) -> tuple[tuple, tuple, tuple]:
    with sqlite3.connect(root / "workspace.sqlite3") as db:
        assets = tuple(db.execute(
            "SELECT role,filename,sha256,protected FROM assets WHERE project_id=? ORDER BY role,filename",
            (project_id,),
        ))
        attempts = tuple(db.execute("SELECT * FROM attempts").fetchall())
        events = tuple(db.execute("SELECT * FROM attempt_events").fetchall())
    return assets, attempts, events


def valid_package(tmp_path: Path):
    store, project_id, manifest = project_recipe(tmp_path)
    package = RecipePackageService(store).export_package(
        project_id, manifest.recipe_id, manifest.version,
        owner_approved=True, source="Owner project", license="MIT",
        wording="Owner-approved private transfer without workspace facts.",
    )
    return store, project_id, manifest, package


def test_valid_import_is_protected_idempotent_and_restart_durable(tmp_path: Path) -> None:
    store, project_id, manifest, package = valid_package(tmp_path)
    target = store.create_project("Package Target")
    service = RecipePackageService(store)
    record = service.import_package(target.project_id, package)
    assert record.protected and record.role == "recipe_package"
    assert service.import_package(target.project_id, package) == record
    manifests = RecipeManifestService(store, builtin_identities=BUILTIN_RECIPE_IDENTITIES)
    assert manifests.list(target.project_id) == (manifest,)
    reopened = RecipePackageService(WorkspaceStore(store.root))
    assert reopened.list(target.project_id) == (package,)

    changed = package.as_dict()
    changed["provenance"]["wording"] = "Changed bytes"
    from openjutsu.recipe_manifest import RecipePackage
    changed_package = RecipePackage.from_json(changed)
    with pytest.raises(RecipePackageConflictError):
        service.import_package(target.project_id, changed_package)


def test_existing_package_import_restores_missing_manifest_relationship(tmp_path: Path) -> None:
    store, _source_project_id, manifest, package = valid_package(tmp_path)
    target = store.create_project("Partial Package State")
    canonical = package.to_json().encode("utf-8")
    existing = store.stage_asset(
        target.project_id,
        _package_filename(package),
        io.BytesIO(canonical),
        role="recipe_package",
        protected=True,
    )
    assert RecipePackageService(store).list(target.project_id) == (package,)
    assert RecipeManifestService(store).list(target.project_id) == ()

    result = RecipePackageService(store).import_package(target.project_id, package)
    assert result == existing
    assert RecipeManifestService(store).list(target.project_id) == (manifest,)


def test_adversarial_packages_fail_before_mutation(tmp_path: Path) -> None:
    store, project_id, _manifest, package = valid_package(tmp_path)
    target = store.create_project("Strict Target")
    service = RecipePackageService(store)
    cases: list[dict] = []

    unknown = package.as_dict(); unknown["unexpected"] = True; cases.append(unknown)
    tampered = package.as_dict(); tampered["manifest"]["name"] = "Forged"; cases.append(tampered)
    runtime = package.as_dict(); runtime["manifest"]["runtime"]["role"] = "remote_browser"; cases.append(runtime)
    unsafe = package.as_dict(); unsafe["provenance"]["source"] = "http://127.0.0.1/secret"; cases.append(unsafe)
    local = package.as_dict(); local["provenance"]["source"] = "/tmp/secret"; cases.append(local)
    traversal = package.as_dict(); traversal["provenance"]["source"] = "../secret"; cases.append(traversal)
    unapproved = package.as_dict(); unapproved["provenance"]["owner_approved"] = False; cases.append(unapproved)
    identity = package.as_dict(); identity["package_id"] = "wrong-package"; cases.append(identity)

    from openjutsu.recipe_manifest import RecipePackage
    for payload in cases:
        before = durable_snapshot(store.root, target.project_id)
        with pytest.raises((
            RecipeManifestError, RecipePackageConflictError, RecipePackageServiceError
        )) as error:
            service.import_package(target.project_id, RecipePackage.from_json(payload))
        assert durable_snapshot(store.root, target.project_id) == before
        assert str(error.value)
    assert service.list(target.project_id) == ()


def test_real_http_export_import_and_refusal_are_safe(tmp_path: Path) -> None:
    store, project_id, _manifest, package = valid_package(tmp_path)
    target = store.create_project("HTTP Target")
    before = durable_snapshot(store.root, project_id)
    server = FoundationServer(free_loopback_port(), store.root, tmp_path / "server.log", test_lifespan="off")
    server.start()
    try:
        base = f"{server.base_url}/api/projects/{project_id}/recipe-packages/{package.package_id}/export"
        refused = requests.get(base, timeout=10)
        assert refused.status_code == 422
        assert durable_snapshot(store.root, project_id) == before

        query = {
            "owner_approved": "true", "source": "Owner project",
            "license": "MIT", "wording": "Owner-approved private transfer without workspace facts.",
        }
        exported = requests.get(base, params=query, timeout=10)
        assert exported.status_code == 200
        receipt = exported.json()
        assert receipt["canonical_json"] == package.to_json()
        assert receipt["hashes"]["manifest_content_sha256"] == package.manifest.canonical_sha256
        assert durable_snapshot(store.root, project_id) == before

        import_url = f"{server.base_url}/api/projects/{target.project_id}/recipe-packages"
        accepted = requests.post(import_url, json=package.as_dict(), timeout=10)
        assert accepted.status_code == 201
        assert accepted.json()["stored"]["protected"] is True
        after_valid = durable_snapshot(store.root, target.project_id)

        bad = package.as_dict(); bad["unexpected"] = True
        rejected = requests.post(import_url, json=bad, timeout=10)
        assert rejected.status_code == 422
        assert durable_snapshot(store.root, target.project_id) == after_valid
    finally:
        server.stop()

    assert durable_snapshot(store.root, target.project_id)[1:] == ((), ())
    assert RecipePackageService(WorkspaceStore(store.root)).list(target.project_id) == (package,)
