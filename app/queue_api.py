# SPDX-License-Identifier: MIT
"""Read-only queue projection and intent-only control API."""
from __future__ import annotations

from typing import Callable, Mapping

from fastapi import APIRouter, HTTPException, Request

from openjutsu.attempt_service import AttemptService
from openjutsu.queue_service import QueueService, public_queue_json
from openjutsu.workspace_store import NotFoundError, WorkspaceStore, WorkspaceStoreError


def _active_store(request: Request, default: WorkspaceStore) -> WorkspaceStore:
    override = getattr(request.app.state, "workspace_store", None)
    return override if isinstance(override, WorkspaceStore) else default


def _error(error: WorkspaceStoreError) -> HTTPException:
    return HTTPException(status_code=404 if isinstance(error, NotFoundError) else 409, detail=str(error))


def create_queue_router(
    store: WorkspaceStore,
    *,
    readiness_provider: Callable[[], Mapping[object, object]],
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/projects/{project_id}/queue")
    def queue(project_id: str, request: Request) -> list[dict[str, object]]:
        active = _active_store(request, store)
        try:
            return public_queue_json(
                QueueService(active, readiness_by_role=readiness_provider()).list(project_id)
            )
        except WorkspaceStoreError as error:
            raise _error(error) from error

    @router.get("/api/projects/{project_id}/queue/{attempt_id}")
    def queue_item(project_id: str, attempt_id: str, request: Request) -> dict[str, object]:
        active = _active_store(request, store)
        try:
            item = QueueService(active, readiness_by_role=readiness_provider()).get(project_id, attempt_id)
        except WorkspaceStoreError as error:
            raise _error(error) from error
        return public_queue_json([item])[0]

    @router.post("/api/projects/{project_id}/queue/{attempt_id}/reconcile-request")
    def reconcile_request(project_id: str, attempt_id: str, request: Request) -> dict[str, object]:
        active = _active_store(request, store)
        try:
            active.get_attempt(project_id, attempt_id)
            AttemptService(active).reconcile(attempt_id)
            item = QueueService(active, readiness_by_role=readiness_provider()).get(project_id, attempt_id)
        except WorkspaceStoreError as error:
            raise _error(error) from error
        return public_queue_json([item])[0]

    @router.post("/api/projects/{project_id}/queue/{attempt_id}/cancel-request")
    def cancel_request(project_id: str, attempt_id: str, request: Request) -> dict[str, object]:
        active = _active_store(request, store)
        try:
            active.get_attempt(project_id, attempt_id)
            AttemptService(active).request_cancel(attempt_id)
            item = QueueService(active, readiness_by_role=readiness_provider()).get(project_id, attempt_id)
        except WorkspaceStoreError as error:
            raise _error(error) from error
        return public_queue_json([item])[0]

    return router
