# SPDX-License-Identifier: MIT
"""Validation, readiness, and durable storage for Recipe Manifest v1."""
from __future__ import annotations

import hashlib
import io
import json
from typing import Iterable, Mapping

from .m1_types import Readiness
from .recipe_manifest import (
    RecipeCategory,
    RecipeManifest,
    RecipeManifestError,
    RecipeReadinessCheck,
    RecipeRuntimeRole,
)
from .workspace_store import AssetRecord, WorkspaceStore, WorkspaceStoreError


class RecipeManifestServiceError(WorkspaceStoreError):
    """A manifest could not be validated or safely stored."""


class RecipeManifestConflictError(RecipeManifestServiceError):
    """An existing immutable recipe identity was presented with changed bytes."""


def _recipe_filename(recipe_id: str, version: str) -> str:
    identity = hashlib.sha256(f"{recipe_id}\0{version}".encode("utf-8")).hexdigest()
    return f"recipe-{identity}.json"


def _readiness(ready: bool, code: str, detail: str) -> Readiness:
    return Readiness(ready, code, detail)


def evaluate_recipe_readiness(
    manifest: RecipeManifest,
    snapshots: Mapping[RecipeRuntimeRole | str, object] | None,
) -> Readiness:
    """Return a public-safe readiness result; absent evidence always fails closed."""
    if not isinstance(manifest, RecipeManifest):
        raise RecipeManifestServiceError("readiness requires a typed RecipeManifest")
    if manifest.category is RecipeCategory.CONCEPT:
        return _readiness(False, "concept_not_runnable", "Concept recipe: no runtime action is enabled in this release.")
    if manifest.runtime.readiness_check is RecipeReadinessCheck.OWNER_GRAPH:
        return _readiness(False, "owner_graph_not_bound", "Import and pin an owner-supplied compatible graph hash before this advanced recipe can run.")
    supplied = (snapshots or {}).get(manifest.runtime.role.value, None)
    if supplied is None and snapshots is not None:
        supplied = (snapshots or {}).get(manifest.runtime.role, None)
    if supplied is None:
        role = manifest.runtime.role.value
        return _readiness(False, f"{role}_readiness_missing", f"No verified readiness evidence was supplied for {role}; connect or select the required runtime, then refresh readiness.")
    ready = bool(getattr(supplied, "ready", False))
    code = str(getattr(supplied, "code", "") or f"{manifest.runtime.role.value}_not_ready")
    detail = str(
        getattr(supplied, "message", "")
        or f"The {manifest.runtime.role.value} runtime is not ready; complete its readiness check."
    )
    return _readiness(ready, code, detail)


class RecipeManifestService:
    """Validate declarative manifests and persist them as immutable assets."""

    def __init__(
        self,
        store: WorkspaceStore,
        *,
        readiness_by_role: Mapping[RecipeRuntimeRole | str, object] | None = None,
        builtin_identities: Iterable[tuple[str, str]] = (),
    ) -> None:
        if not isinstance(store, WorkspaceStore):
            raise RecipeManifestServiceError("manifest service requires the active WorkspaceStore")
        self._store = store
        self._readiness = readiness_by_role or {}
        self._builtin_identities = frozenset(builtin_identities)

    def validate(self, manifest: RecipeManifest) -> Readiness:
        return evaluate_recipe_readiness(manifest, self._readiness)

    def save(self, project_id: str, manifest: RecipeManifest) -> AssetRecord:
        if not isinstance(manifest, RecipeManifest):
            raise RecipeManifestServiceError("manifest must be a typed RecipeManifest")
        self.validate(manifest)
        if (manifest.recipe_id, manifest.version) in self._builtin_identities:
            raise RecipeManifestServiceError(
                "a project import cannot replace a code-owned built-in recipe identity"
            )
        filename = _recipe_filename(manifest.recipe_id, manifest.version)
        existing = next(
            (item for item in self._store.list_recipe_manifest_assets(project_id)
             if item.filename == filename),
            None,
        )
        canonical = manifest.to_json().encode("utf-8")
        if existing is not None:
            resolved = self._store.resolve_asset(existing.asset_id)
            if resolved.path.read_bytes() != canonical:
                raise RecipeManifestConflictError(
                    "recipe ID and version already exist with different canonical bytes"
                )
            return existing
        staged = self._store.stage_asset(project_id, filename, io.BytesIO(canonical), role="recipe_manifest", protected=True)
        return staged

    def list(self, project_id: str) -> tuple[RecipeManifest, ...]:
        records = self._store.list_recipe_manifest_assets(project_id)
        result: list[RecipeManifest] = []
        for record in records:
            resolved = self._store.resolve_asset(record.asset_id)
            try:
                payload = json.loads(resolved.path.read_text(encoding="utf-8"))
                manifest = RecipeManifest.from_json(payload)
            except (OSError, UnicodeError, ValueError, RecipeManifestError) as error:
                raise RecipeManifestServiceError("stored recipe manifest is malformed") from error
            if resolved.path.read_text(encoding="utf-8") != manifest.to_json():
                raise RecipeManifestServiceError("stored recipe bytes are not canonical")
            result.append(manifest)
        return tuple(result)
