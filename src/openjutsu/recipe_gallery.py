# SPDX-License-Identifier: MIT
"""Local-first projection of explicitly approved recipe packages."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import io
import json
from typing import Any, Mapping

from .recipe_manifest import RecipePackage, RecipeRuntimeRole
from .recipe_manifest_service import RecipeManifestService
from .workspace_store import AssetRecord, WorkspaceStore, WorkspaceStoreError


class RecipeGalleryError(WorkspaceStoreError):
    """The local gallery projection is unavailable."""


class RecipeGalleryConflictError(RecipeGalleryError):
    """A gallery identity was changed after operator approval."""


@dataclass(frozen=True)
class GalleryEntry:
    package_id: str
    package_version: str
    recipe_id: str
    recipe_version: str
    name: str
    summary: str
    category: str
    availability: str
    availability_reason: str
    exact_package_bytes_sha256: str
    manifest_content_sha256: str
    provenance: dict[str, str | bool]
    runtime: dict[str, str | None]
    models: tuple[dict[str, str], ...]
    cost: dict[str, str]
    review: dict[str, object]
    canonical_json: str

    def as_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["models"] = [item for item in self.models]
        return result


def _gallery_filename(package: RecipePackage) -> str:
    identity = hashlib.sha256(f"{package.package_id}\0{package.version}".encode("utf-8")).hexdigest()
    return f"gallery-{identity}.json"


class RecipeGalleryService:
    """Project operator-approved gallery assets without changing package format."""

    def __init__(
        self,
        store: WorkspaceStore,
        *,
        readiness_by_role: Mapping[RecipeRuntimeRole | str, object] | None = None,
    ) -> None:
        if not isinstance(store, WorkspaceStore):
            raise RecipeGalleryError("gallery requires the active WorkspaceStore")
        self._store = store
        self._readiness = readiness_by_role or {}

    def approve(self, project_id: str, package: RecipePackage) -> AssetRecord:
        """Record explicit local sharing approval as a distinct protected asset role."""
        if not isinstance(package, RecipePackage):
            raise RecipeGalleryError("gallery approval requires a typed RecipePackage")
        canonical = package.to_json().encode("utf-8")
        filename = _gallery_filename(package)
        existing = next(
            (item for item in self._assets(project_id) if item.filename == filename),
            None,
        )
        if existing is not None:
            if self._store.resolve_asset(existing.asset_id).path.read_bytes() != canonical:
                raise RecipeGalleryConflictError("gallery package identity already has different bytes")
            return existing
        return self._store.stage_asset(
            project_id, filename, io.BytesIO(canonical),
            role="recipe_gallery", protected=True,
        )

    def _assets(self, project_id: str) -> tuple[AssetRecord, ...]:
        self._store.get_project(project_id)
        with self._store._connect() as db:
            rows = db.execute(
                """SELECT asset_id,project_id,role,filename,media_type,size_bytes,sha256,
                          protected,created_at FROM assets
                   WHERE project_id=? AND role='recipe_gallery' ORDER BY filename,created_at""",
                (project_id,),
            ).fetchall()
        return tuple(self._store._asset(row) for row in rows)

    def gallery_entries(
        self,
        project_id: str | None = None,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[GalleryEntry, ...]:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 50:
            raise RecipeGalleryError("gallery limit must be between 1 and 50")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise RecipeGalleryError("gallery offset must be non-negative")
        projects = [self._store.get_project(project_id)] if project_id is not None else self._store.list_projects()
        entries: list[GalleryEntry] = []
        seen: set[str] = set()
        for project in projects:
            for record in self._assets(project.project_id):
                resolved = self._store.resolve_asset(record.asset_id)
                try:
                    payload = json.loads(resolved.path.read_text(encoding="utf-8"))
                    package = RecipePackage.from_json(payload)
                except (OSError, UnicodeError, ValueError) as error:
                    raise RecipeGalleryError("stored gallery package is malformed") from error
                canonical = package.to_json()
                if resolved.path.read_text(encoding="utf-8") != canonical:
                    raise RecipeGalleryError("stored gallery package bytes are not canonical")
                exact_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
                if exact_hash != record.sha256:
                    raise RecipeGalleryError("stored gallery package hash is invalid")
                identity = f"{package.package_id}\0{package.version}\0{exact_hash}"
                if identity in seen:
                    continue
                seen.add(identity)
                entries.append(self._entry(package, exact_hash))
        entries.sort(key=lambda item: (
            item.recipe_id, item.recipe_version, item.package_id, item.package_version,
            item.exact_package_bytes_sha256,
        ))
        return tuple(entries[offset:offset + limit])

    def _entry(self, package: RecipePackage, exact_hash: str) -> GalleryEntry:
        manifest = package.manifest
        readiness = RecipeManifestService(
            self._store, readiness_by_role=self._readiness
        ).validate(manifest)
        if manifest.category.value == "concept":
            availability = "concept"
            reason = "Concept package: metadata only, no execution action."
        elif not readiness.ready:
            availability = "runtime_unavailable"
            reason = readiness.detail
        else:
            availability = "needs_review"
            reason = "Operator sharing approval does not replace production review; import only, no execution."
        return GalleryEntry(
            package_id=package.package_id,
            package_version=package.version,
            recipe_id=manifest.recipe_id,
            recipe_version=manifest.version,
            name=manifest.name,
            summary=manifest.summary,
            category=manifest.category.value,
            availability=availability,
            availability_reason=reason,
            exact_package_bytes_sha256=exact_hash,
            manifest_content_sha256=manifest.canonical_sha256,
            provenance={
                "owner_approved": package.provenance.owner_approved,
                "source": package.provenance.source,
                "license": package.provenance.license,
                "wording": package.provenance.wording,
            },
            runtime={
                "role": manifest.runtime.role.value,
                "graph_sha256": manifest.runtime.graph_sha256,
                "readiness_code": readiness.code,
            },
            models=tuple({"filename": item.filename, "role": item.role.value} for item in manifest.models),
            cost={
                "state": manifest.cost.state.value,
                "basis": manifest.cost.basis,
                "uncertainty": manifest.cost.uncertainty,
            },
            review={"required": manifest.review.required, "criteria": list(manifest.review.criteria)},
            canonical_json=package.to_json(),
        )


def public_gallery_json(entries: tuple[GalleryEntry, ...]) -> list[dict[str, Any]]:
    result = [item.as_dict() for item in entries]
    serialized = json.dumps(result, sort_keys=True).lower()
    forbidden = (
        "/users/", "workspace.sqlite3", "asset_id", "api_key", "credential",
        "authorization:", "127.0.0.1", "localhost", "/tmp/", "../",
    )
    if any(value in serialized for value in forbidden):
        raise RecipeGalleryError("gallery response contains private or local data")
    return result
