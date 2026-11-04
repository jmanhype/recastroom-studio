# SPDX-License-Identifier: MIT
"""Public-safe registration surface for signed durable local webhooks."""
from __future__ import annotations

from typing import Any
from contextlib import contextmanager

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from openjutsu.api_contracts import ApiError, developer_request_id, public_error_json
from openjutsu.webhook_service import WebhookError, WebhookService
from openjutsu.webhook_contracts import public_webhook_subscription_json
from openjutsu.workspace_store import (
    NotFoundError, UnsafePathError, ValidationError, WorkspaceStore, WorkspaceStoreError,
)


DEVELOPER_API_ROOT = "/api/developer/v1"
class WebhookRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(min_length=1, max_length=2048)
    secret: str = Field(min_length=16, max_length=256)
    events: tuple[str, ...] = Field(default=("*",), min_length=1, max_length=32)
def _failure(request: Request, *, status_code: int, code: str, message: str,
             details: dict[str, Any] | None = None) -> HTTPException:
    error = ApiError(code=code, message=message, details=details,
                     request_id=developer_request_id(request))
    return HTTPException(status_code=status_code, detail=public_error_json(error))
def create_webhook_router(
    store: WorkspaceStore, *, allow_non_loopback: bool = False
) -> APIRouter:
    """Create the developer v1 subscription routes; dispatch remains explicit."""
    router = APIRouter()

    def service(request: Request) -> WebhookService:
        active = getattr(request.app.state, "workspace_store", store)
        target = active if isinstance(active, WorkspaceStore) else store
        return WebhookService(target, allow_non_loopback=allow_non_loopback)
    invalid_project = (
        "INVALID_PROJECT_IDENTIFIER",
        "The project identifier is not in the supported public format.",
        ("PROJECT_NOT_FOUND", "No project exists with that identifier."),
    )

    @contextmanager
    def handled(request: Request, invalid_code: str, invalid_message: str, missing: tuple[str, str]):
        try:
            yield
        except NotFoundError as error:
            code = missing[0] if "webhook" in str(error) else "PROJECT_NOT_FOUND"
            raise _failure(request, status_code=404, code=code, message=missing[1]) from error
        except (ValidationError, UnsafePathError, WebhookError) as error:
            raise _failure(request, status_code=422, code=invalid_code, message=invalid_message) from error
        except WorkspaceStoreError as error:
            raise _failure(
                request, status_code=503, code="WEBHOOK_STORE_UNAVAILABLE",
                message="Durable webhooks are temporarily unavailable. Retry without changing request semantics.",
            ) from error

    @router.post(f"{DEVELOPER_API_ROOT}/projects/{{project_id}}/webhooks",
                 response_model=None, status_code=201)
    def register_webhook(project_id: str, registration: WebhookRegistration,
                         request: Request) -> JSONResponse:
        args = ("INVALID_WEBHOOK_REGISTRATION",
                "The webhook registration is invalid for the local security policy.",
                ("PROJECT_NOT_FOUND", "No project exists with that identifier."))
        with handled(request, *args):
            subscription = service(request).register(
                project_id, registration.url,
                registration.secret.encode("utf-8"), registration.events,
            )
        return JSONResponse(status_code=201, content=public_webhook_subscription_json(subscription))

    @router.get(f"{DEVELOPER_API_ROOT}/projects/{{project_id}}/webhooks",
                response_model=None)
    def list_webhooks(project_id: str, request: Request) -> list[dict[str, object]]:
        with handled(request, *invalid_project):
            subscriptions = service(request).list(project_id)
        return [public_webhook_subscription_json(item) for item in subscriptions]

    @router.delete(f"{DEVELOPER_API_ROOT}/projects/{{project_id}}/webhooks/{{subscription_id}}",
                   response_model=None)
    def delete_webhook(project_id: str, subscription_id: str,
                       request: Request) -> dict[str, object]:
        args = (*invalid_project[:2],
                ("WEBHOOK_NOT_FOUND", "No webhook subscription exists in this project."))
        with handled(request, *args):
            service(request).delete(project_id, subscription_id)
        return {"subscription_id": subscription_id, "state": "deleted"}

    return router
