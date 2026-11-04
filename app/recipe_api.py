# SPDX-License-Identifier: MIT
"""Public-safe Recipe Manifest v1 API."""
from __future__ import annotations

from typing import Callable, Mapping

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from openjutsu.recipe_manifest import RecipeManifestError, RecipePackage
from openjutsu.recipe_manifest_service import RecipeManifestService
from openjutsu.recipe_package_service import (
    RecipePackageService,
    receipt_for,
)
from openjutsu.recipe_gallery import RecipeGalleryService, public_gallery_json
from openjutsu.studio_catalog import BUILTIN_RECIPE_IDENTITIES, typed_catalog
from openjutsu.workspace_store import WorkspaceStore, WorkspaceStoreError


def _active_store(request: Request, default: WorkspaceStore) -> WorkspaceStore:
    override = getattr(request.app.state, "workspace_store", None)
    return override if isinstance(override, WorkspaceStore) else default


def _error(error: WorkspaceStoreError) -> HTTPException:
    name = type(error).__name__
    status = 404 if name == "NotFoundError" else 409 if name.endswith("ConflictError") else 422
    return HTTPException(status_code=status, detail=str(error))


def create_recipe_router(
    store: WorkspaceStore,
    *,
    readiness_provider: Callable[[], Mapping[object, object]],
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/recipes/v1")
    def recipes(
        request: Request,
        project_id: str | None = Query(default=None),
    ) -> list[dict[str, object]]:
        active = _active_store(request, store)
        snapshots = readiness_provider()
        service = RecipeManifestService(
            active,
            readiness_by_role=snapshots,
            builtin_identities=BUILTIN_RECIPE_IDENTITIES,
        )
        try:
            imported = (
                ()
                if project_id is None
                else service.list(project_id)
            )
        except WorkspaceStoreError as error:
            raise _error(error) from error
        return typed_catalog(snapshots, imported)

    @router.get("/api/recipes/v1/gallery")
    def recipe_gallery(
        request: Request,
        project_id: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=50),
        offset: int = Query(default=0, ge=0),
    ) -> list[dict[str, object]]:
        active = _active_store(request, store)
        try:
            entries = RecipeGalleryService(
                active, readiness_by_role=readiness_provider()
            ).gallery_entries(project_id, limit=limit, offset=offset)
        except WorkspaceStoreError as error:
            raise _error(error) from error
        return public_gallery_json(entries)

    @router.get("/api/projects/{project_id}/recipe-packages/{package_id}/export")
    def export_recipe_package(
        project_id: str,
        package_id: str,
        request: Request,
        owner_approved: bool = Query(default=False),
        source: str = Query(default=""),
        license: str = Query(default=""),
        wording: str = Query(default=""),
    ) -> dict[str, object]:
        active = _active_store(request, store)
        try:
            package = RecipePackageService(active).export_package_by_id(
                project_id,
                package_id,
                owner_approved=owner_approved,
                source=source,
                license=license,
                wording=wording,
            )
        except WorkspaceStoreError as error:
            raise _error(error) from error
        return receipt_for(package).as_dict()

    @router.post("/api/projects/{project_id}/recipe-packages")
    def import_recipe_package(
        project_id: str,
        request: Request,
        payload: object = Body(...),
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            package = RecipePackage.from_json(payload)
            service = RecipePackageService(active)
            record = service.import_package(project_id, package)
            package = next(
                item for item in service.list(project_id)
                if item.package_id == package.package_id and item.version == package.version
            )
            receipt = receipt_for(package)
        except (RecipeManifestError, WorkspaceStoreError) as error:
            raise _error(error) from error
        return JSONResponse({
            **receipt.as_dict(),
            "stored": {
                "filename": record.filename,
                "protected": record.protected,
                "sha256": record.sha256,
            },
        }, status_code=201)

    return router
