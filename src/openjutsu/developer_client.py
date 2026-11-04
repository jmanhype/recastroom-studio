# SPDX-License-Identifier: MIT
"""Public-safe HTTP client for the RecastRoom developer controls."""
from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Literal
from urllib.parse import quote, urlparse

import requests


ReviewVerdict = Literal["keeper", "reject", "needs_review"]
REVIEW_VERDICTS = frozenset(("keeper", "reject", "needs_review"))
DEFAULT_DEVELOPER_BASE_URL = "http://127.0.0.1:8768"
_LOCAL_HOSTS = frozenset(("127.0.0.1", "localhost", "::1"))
_SAFE_ERROR_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}\Z")
_SAFE_REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")

_EVENT_ERROR_MESSAGES = {
    "PROJECT_NOT_FOUND": "No project exists with that identifier.",
    "ATTEMPT_NOT_FOUND": "No durable event exists for that attempt in this project.",
    "INVALID_REQUEST_PARAMETER": "One or more event query parameters are invalid.",
    "INVALID_PROJECT_IDENTIFIER": "The project identifier is not in the supported public format.",
    "EVENT_STORE_UNAVAILABLE": "Durable events are temporarily unavailable. Retry without changing request semantics.",
    "ROUTE_NOT_FOUND": "The developer API route does not exist.",
    "METHOD_NOT_ALLOWED": "The developer API route does not allow this method.",
}
_EVIDENCE_ERROR_MESSAGES = {
    **_EVENT_ERROR_MESSAGES,
    "EVIDENCE_EXPORT_UNAVAILABLE": "Complete durable evidence is unavailable for this project.",
}


@dataclass(frozen=True)
class DeveloperClientError(RuntimeError):
    """A typed CLI-safe failure with a stable public error surface."""

    code: str
    message: str
    request_id: str | None = None

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {"code": self.code, "message": self.message}
        payload["request_id"] = self.request_id
        return payload


class DeveloperClient:
    """Call only the local RecastRoom HTTP API and expose typed public payloads."""

    def __init__(self, base_url: str, timeout: float = 10.0) -> None:
        if not isinstance(base_url, str) or not base_url:
            raise ValueError("base_url must be non-empty text")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(float(timeout))
            or timeout <= 0
        ):
            raise ValueError("timeout must be a finite positive number")

        self.base_url = self._validated_base_url(base_url)
        self.timeout = float(timeout)

    @staticmethod
    def _validated_base_url(base_url: str) -> str:
        parsed = urlparse(base_url)
        host = (parsed.hostname or "").lower().strip("[]")
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or not host:
            raise ValueError("base_url must be an absolute HTTP URL")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("base_url must not contain credentials")
        if parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
            raise ValueError("base_url must identify the server root without a path or query")
        if host not in _LOCAL_HOSTS:
            raise ValueError("developer commands accept only a local loopback RecastRoom server")
        return base_url.rstrip("/")

    def health(self) -> dict[str, object]:
        """Return the public local server health contract."""
        return self._dict_response(
            self._request("GET", "/api/health"),
            "The local server returned an invalid health response.",
        )

    def events(
        self, project_id: str, limit: int = 100, offset: int = 0
    ) -> list[dict[str, object]]:
        """Return one deterministic page of durable developer events."""
        if not isinstance(project_id, str) or not project_id:
            raise DeveloperClientError(
                "INVALID_PROJECT_IDENTIFIER",
                "The project identifier is not in the supported public format.",
            )
        if isinstance(limit, bool) or type(limit) is not int or not 1 <= limit <= 200:
            raise DeveloperClientError(
                "INVALID_REQUEST_PARAMETER",
                "limit must be an integer from 1 to 200.",
            )
        if isinstance(offset, bool) or type(offset) is not int or not 0 <= offset <= 10_000:
            raise DeveloperClientError(
                "INVALID_REQUEST_PARAMETER",
                "offset must be an integer from 0 to 10000.",
            )
        return self._list_response(
            self._request(
                "GET",
                f"/api/developer/v1/projects/{quote(project_id, safe='')}/events",
                params={"limit": limit, "offset": offset},
            ),
            "The developer events response was not a list of event objects.",
        )

    def queue(self, project_id: str) -> list[dict[str, object]]:
        """Return the public durable queue projection for one project."""
        if not isinstance(project_id, str) or not project_id:
            raise DeveloperClientError(
                "INVALID_PROJECT_IDENTIFIER",
                "The project identifier is not in the supported public format.",
            )
        return self._list_response(
            self._request("GET", f"/api/projects/{quote(project_id, safe='')}/queue"),
            "The durable queue response was not a list of queue objects.",
        )

    def evidence(self, project_id: str) -> dict[str, object]:
        """Return public metadata for one canonical evidence bundle."""
        if not isinstance(project_id, str) or not project_id:
            raise DeveloperClientError(
                "INVALID_PROJECT_IDENTIFIER",
                "The project identifier is not in the supported public format.",
            )
        return self._dict_response(
            self._request(
                "GET",
                f"/api/developer/v1/projects/{quote(project_id, safe='')}/evidence",
            ),
            "The local server returned an invalid evidence response.",
        )

    def evidence_export(self, project_id: str) -> bytes:
        """Return the exact canonical JSON bytes from the local export endpoint."""
        if not isinstance(project_id, str) or not project_id:
            raise DeveloperClientError(
                "INVALID_PROJECT_IDENTIFIER",
                "The project identifier is not in the supported public format.",
            )
        try:
            response = requests.request(
                "GET",
                self.base_url
                + f"/api/developer/v1/projects/{quote(project_id, safe='')}/evidence/export",
                timeout=self.timeout,
                allow_redirects=False,
            )
        except requests.RequestException as error:
            raise DeveloperClientError(
                "SERVER_UNREACHABLE",
                "The local RecastRoom server is unreachable. Start it and check the base URL.",
            ) from error
        if 300 <= response.status_code < 400:
            raise DeveloperClientError(
                "REDIRECT_NOT_ALLOWED",
                "The local RecastRoom server returned a redirect. Use its direct loopback URL.",
            )
        if response.status_code >= 400:
            self._raise_evidence_http_error(response)
        media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            raise DeveloperClientError(
                "INVALID_SERVER_RESPONSE",
                "The local evidence export is not canonical JSON.",
            )
        return response.content

    def review(self, take_id: str, verdict: ReviewVerdict, note: str) -> dict[str, object]:
        """Append one review through the existing append-only take review API."""
        if not isinstance(take_id, str) or not take_id:
            raise DeveloperClientError(
                "INVALID_REVIEW_REQUEST",
                "take_id must be non-empty text.",
            )
        if verdict not in REVIEW_VERDICTS:
            raise DeveloperClientError(
                "INVALID_REVIEW_REQUEST",
                "verdict must be keeper, reject, or needs_review.",
            )
        if not isinstance(note, str) or not 1 <= len(note) <= 4000:
            raise DeveloperClientError(
                "INVALID_REVIEW_REQUEST",
                "note must contain between 1 and 4000 characters.",
            )
        return self._dict_response(
            self._request(
                "POST",
                f"/takes/{quote(take_id, safe='')}/reviews",
                json={"verdict": verdict, "note": note},
            ),
            "The review response was not a review object.",
        )

    @staticmethod
    def _dict_response(payload: object, message: str) -> dict[str, object]:
        if not isinstance(payload, dict):
            raise DeveloperClientError("INVALID_SERVER_RESPONSE", message)
        return payload

    @classmethod
    def _list_response(cls, payload: object, message: str) -> list[dict[str, object]]:
        if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
            raise DeveloperClientError("INVALID_SERVER_RESPONSE", message)
        return payload

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, object] | None = None,
        json: dict[str, object] | None = None,
    ) -> object:
        try:
            response = requests.request(
                method,
                self.base_url + path,
                params=params,
                json=json,
                timeout=self.timeout,
                allow_redirects=False,
            )
        except requests.RequestException as error:
            raise DeveloperClientError(
                "SERVER_UNREACHABLE",
                "The local RecastRoom server is unreachable. Start it and check the base URL.",
            ) from error

        if 300 <= response.status_code < 400:
            raise DeveloperClientError(
                "REDIRECT_NOT_ALLOWED",
                "The local RecastRoom server returned a redirect. Use its direct loopback URL.",
            )
        if response.status_code >= 400:
            self._raise_http_error(response)

        try:
            return response.json()
        except ValueError as error:
            raise DeveloperClientError(
                "INVALID_SERVER_RESPONSE",
                "The local server returned a non-JSON response.",
            ) from error

    def _raise_http_error(self, response: requests.Response) -> None:
        code, request_id = self._response_error_fields(response)
        request_url = response.request.url or ""
        if "/api/developer/" in request_url:
            message = _EVENT_ERROR_MESSAGES.get(
                code or "", "The developer API request failed. Retry with valid parameters."
            )
            fallback_code = "DEVELOPER_API_ERROR"
            raise DeveloperClientError(code or fallback_code, message, request_id)
        if "/api/projects/" in request_url and response.status_code == 404:
            code, message = "PROJECT_NOT_FOUND", "No project exists with that identifier."
        elif "/takes/" in request_url and response.status_code == 404:
            code, message = "TAKE_NOT_FOUND", "No take exists with that identifier."
        elif response.status_code == 404:
            code, message = "NOT_FOUND", "The requested RecastRoom record does not exist."
        elif response.status_code == 422:
            code, message = (
                "INVALID_REVIEW_REQUEST",
                "The request parameters are invalid. Correct them and retry.",
            )
        else:
            code, message = "SERVER_ERROR", "The local RecastRoom server rejected the request."
        raise DeveloperClientError(code, message, request_id)

    def _raise_evidence_http_error(self, response: requests.Response) -> None:
        code, request_id = self._response_error_fields(response)
        message = _EVIDENCE_ERROR_MESSAGES.get(
            code or "", "The evidence export request failed. Retry with valid parameters."
        )
        raise DeveloperClientError(code or "DEVELOPER_API_ERROR", message, request_id)

    @staticmethod
    def _response_error_fields(
        response: requests.Response,
    ) -> tuple[str | None, str | None]:
        try:
            payload = response.json()
        except ValueError:
            return None, None
        error = payload.get("error") if isinstance(payload, dict) else None
        if not isinstance(error, dict):
            return None, None
        code = error.get("code")
        request_id = error.get("request_id")
        safe_code = (
            code
            if isinstance(code, str) and _SAFE_ERROR_CODE.fullmatch(code) is not None
            else None
        )
        safe_request_id = (
            request_id
            if isinstance(request_id, str)
            and _SAFE_REQUEST_ID.fullmatch(request_id) is not None
            else None
        )
        return safe_code, safe_request_id
