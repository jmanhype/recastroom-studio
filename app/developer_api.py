# SPDX-License-Identifier: MIT
"""Versioned, public-safe read surface for external developer agents."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response

from openjutsu.api_contracts import ApiError, developer_request_id, public_error_json, public_events_json
from openjutsu.evidence_export import EvidenceExportError, EvidenceExportService
from openjutsu.event_projection import EventProjectionService
from openjutsu.workspace_store import (
    NotFoundError,
    UnsafePathError,
    ValidationError,
    WorkspaceStore,
    WorkspaceStoreError,
)


DEVELOPER_API_PREFIX = "/api/developer/"
DEVELOPER_API_VERSION = "v1"
DEVELOPER_API_ROOT = f"/api/developer/{DEVELOPER_API_VERSION}"


def _active_store(request: Request, default: WorkspaceStore) -> WorkspaceStore:
    override = getattr(request.app.state, "workspace_store", None)
    return override if isinstance(override, WorkspaceStore) else default


def _failure(
    request: Request,
    *,
    status_code: int,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> HTTPException:
    error = ApiError(
        code=code,
        message=message,
        details=details,
        request_id=developer_request_id(request),
    )
    return HTTPException(status_code=status_code, detail=public_error_json(error))


def _is_developer_request(request: Request) -> bool:
    return request.url.path.startswith(DEVELOPER_API_PREFIX)


def _validation_details(error: RequestValidationError) -> dict[str, Any]:
    parameters: list[dict[str, str]] = []
    for item in error.errors():
        location = [str(part) for part in item.get("loc", ())]
        parameters.append(
            {
                "name": ".".join(part for part in location if part not in {"query", "path"}),
                "reason": str(item.get("msg") or "the supplied value is invalid"),
            }
        )
    return {"parameters": parameters}


def install_developer_error_handlers(app: FastAPI) -> None:
    """Normalize failures on developer routes without changing legacy responses."""

    @app.exception_handler(StarletteHTTPException)
    async def developer_http_error(
        request: Request, exc: StarletteHTTPException
    ) -> Response:
        if not _is_developer_request(request):
            return await http_exception_handler(request, exc)
        detail = exc.detail
        if (
            isinstance(detail, dict)
            and isinstance(detail.get("error"), dict)
            and isinstance(detail["error"].get("code"), str)
        ):
            payload = detail
            payload["error"]["request_id"] = (
                payload["error"].get("request_id") or developer_request_id(request)
            )
        else:
            code = {
                404: "ROUTE_NOT_FOUND",
                405: "METHOD_NOT_ALLOWED",
            }.get(exc.status_code, "REQUEST_FAILED")
            message = {
                404: "The requested developer API route does not exist.",
                405: "The developer API route does not allow this method.",
            }.get(exc.status_code, "The developer API request failed.")
            payload = {
                "error": ApiError(
                    code=code,
                    message=message,
                    request_id=developer_request_id(request),
                ).as_dict()
            }
        return JSONResponse(status_code=exc.status_code, content=payload)

    @app.exception_handler(RequestValidationError)
    async def developer_validation_error(
        request: Request, exc: RequestValidationError
    ) -> Response:
        if not _is_developer_request(request):
            return await request_validation_exception_handler(request, exc)
        payload = public_error_json(
            ApiError(
                code="INVALID_REQUEST_PARAMETER",
                message="One or more request parameters are invalid. Correct the listed parameters and retry.",
                details=_validation_details(exc),
                request_id=developer_request_id(request),
            )
        )
        return JSONResponse(status_code=422, content=payload)

    @app.exception_handler(Exception)
    async def developer_unexpected_error(request: Request, exc: Exception) -> Response:
        if not _is_developer_request(request):
            raise exc
        payload = public_error_json(
            ApiError(
                code="INTERNAL_ERROR",
                message="The developer API request failed. No internal details are exposed.",
                request_id=developer_request_id(request),
            )
        )
        return JSONResponse(status_code=500, content=payload)


def create_developer_router(store: WorkspaceStore) -> APIRouter:
    """Create the read-only developer v1 HTTP surface."""
    router = APIRouter()

    @router.get(f"{DEVELOPER_API_ROOT}/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "api_version": DEVELOPER_API_VERSION}

    @router.get(f"{DEVELOPER_API_ROOT}/projects/{{project_id}}/events")
    def project_events(
        project_id: str,
        request: Request,
        attempt_id: str | None = Query(None, min_length=1, max_length=128),
        limit: int = Query(100, ge=1, le=200),
        offset: int = Query(0, ge=0, le=10_000),
    ) -> list[dict[str, object]]:
        active = _active_store(request, store)
        try:
            events = EventProjectionService(active).list(project_id, attempt_id, limit, offset)
        except NotFoundError as error:
            code = "ATTEMPT_NOT_FOUND" if "attempt" in str(error) else "PROJECT_NOT_FOUND"
            message = (
                "No durable event exists for that attempt in this project."
                if code == "ATTEMPT_NOT_FOUND"
                else "No project exists with that identifier."
            )
            raise _failure(request, status_code=404, code=code, message=message) from error
        except (ValidationError, UnsafePathError) as error:
            raise _failure(
                request,
                status_code=422,
                code="INVALID_PROJECT_IDENTIFIER",
                message="The project identifier is not in the supported public format.",
            ) from error
        except WorkspaceStoreError as error:
            raise _failure(
                request,
                status_code=503,
                code="EVENT_STORE_UNAVAILABLE",
                message="Durable events are temporarily unavailable. Retry without changing request semantics.",
            ) from error
        return public_events_json(events)

    @router.get(f"{DEVELOPER_API_ROOT}/projects/{{project_id}}/evidence")
    def project_evidence(project_id: str, request: Request) -> dict[str, object]:
        active = _active_store(request, store)
        try:
            bundle = EvidenceExportService(active, active.root.parent).build(project_id)
        except NotFoundError as error:
            raise _failure(
                request,
                status_code=404,
                code="PROJECT_NOT_FOUND",
                message="No project exists with that identifier.",
            ) from error
        except EvidenceExportError as error:
            raise _failure(
                request,
                status_code=503,
                code="EVIDENCE_EXPORT_UNAVAILABLE",
                message="Complete durable evidence is unavailable for this project.",
            ) from error
        except Exception as error:
            raise _failure(
                request,
                status_code=503,
                code="EVIDENCE_EXPORT_UNAVAILABLE",
                message="Complete durable evidence is unavailable for this project.",
            ) from error
        return {
            "schema_version": bundle.as_dict()["schema_version"],
            "project_id": project_id,
            "canonical_sha256": bundle.canonical_sha256,
            "content_sha256": bundle.as_dict()["content_sha256"],
            "section_names": sorted(bundle.as_dict()["sections"]),
        }

    @router.get(
        f"{DEVELOPER_API_ROOT}/projects/{{project_id}}/evidence/export"
    )
    def project_evidence_export(project_id: str, request: Request) -> Response:
        active = _active_store(request, store)
        try:
            bundle = EvidenceExportService(active, active.root.parent).build(project_id)
        except NotFoundError as error:
            raise _failure(
                request,
                status_code=404,
                code="PROJECT_NOT_FOUND",
                message="No project exists with that identifier.",
            ) from error
        except EvidenceExportError as error:
            raise _failure(
                request,
                status_code=503,
                code="EVIDENCE_EXPORT_UNAVAILABLE",
                message="Complete durable evidence is unavailable for this project.",
            ) from error
        except Exception as error:
            raise _failure(
                request,
                status_code=503,
                code="EVIDENCE_EXPORT_UNAVAILABLE",
                message="Complete durable evidence is unavailable for this project.",
            ) from error
        return Response(
            content=bundle.to_json().encode("utf-8"),
            media_type="application/json",
            headers={"X-Evidence-SHA-256": bundle.canonical_sha256},
        )

    return router
