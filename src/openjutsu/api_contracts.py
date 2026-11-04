# SPDX-License-Identifier: MIT
"""Transport-facing contracts for the versioned developer API."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import re
from typing import Any
import uuid

from fastapi import Request


_REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")
_PRIVATE_MARKERS = (
    "/users/",
    "/tmp/",
    "/home/",
    "/var/",
    "c:\\",
    "workspace.sqlite3",
    "asset_id",
    "api_key",
    "credential",
    "authorization:",
    "127.0.0.1",
    "localhost",
    "://",
)


class PublicDataContractError(ValueError):
    """A response would disclose private or machine-local data."""


@dataclass(frozen=True)
class ApiError:
    """The sole error envelope used by handled developer API routes."""

    code: str
    message: str
    details: dict[str, Any] | None = None
    request_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details is not None:
            payload["details"] = self.details
        payload["request_id"] = self.request_id
        return payload


@dataclass(frozen=True)
class JobEvent:
    """One durable attempt event with private payloads omitted."""

    event_id: str
    project_id: str
    attempt_id: str | None
    kind: str
    sequence: int
    created_at: str

    def __post_init__(self) -> None:
        for name in ("event_id", "project_id", "kind", "created_at"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"JobEvent.{name} must be non-empty text")
        if self.attempt_id is not None and (
            not isinstance(self.attempt_id, str) or not self.attempt_id
        ):
            raise ValueError("JobEvent.attempt_id must be non-empty text or None")
        if type(self.sequence) is not int or self.sequence < 0:
            raise ValueError("JobEvent.sequence must be a non-negative integer")

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def developer_request_id(request: Request) -> str:
    """Return a safe caller correlation ID or mint a new request ID."""
    candidate = request.headers.get("X-Request-ID", "")
    if _REQUEST_ID.fullmatch(candidate) is not None:
        return candidate
    return f"req_{uuid.uuid4().hex}"


def assert_public_payload(payload: object, *, label: str) -> None:
    """Reject transport payloads containing private or local-machine data."""
    serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    lowered = serialized.casefold()
    markers = tuple(marker.casefold() for marker in _PRIVATE_MARKERS)
    if any(marker in lowered for marker in markers):
        raise PublicDataContractError(f"{label} contains private or local data")


def public_events_json(events: tuple[JobEvent, ...]) -> list[dict[str, Any]]:
    """Serialize durable events and fail closed before an unsafe response."""
    payload = [event.as_dict() for event in events]
    assert_public_payload(payload, label="developer event response")
    return payload


def public_error_json(error: ApiError) -> dict[str, Any]:
    """Serialize the stable developer error envelope with a safety check."""
    payload = {"error": error.as_dict()}
    assert_public_payload(payload, label="developer error response")
    return payload
