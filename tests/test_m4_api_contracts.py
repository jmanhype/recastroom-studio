# SPDX-License-Identifier: MIT
"""Contract tests for the versioned developer API error envelope."""
from __future__ import annotations

from pathlib import Path
import re

import requests

from openjutsu.api_contracts import ApiError, JobEvent
from openjutsu.m1_types import ExecutionMode
from test_m1_resolution import _resolve, _workspace
from tools.foundation_runtime import FoundationServer, free_loopback_port


REQUEST_ID = re.compile(r"req_[0-9a-f]{32}\Z")
PRIVATE_MARKERS = (
    "/users/",
    "/tmp/",
    "workspace.sqlite3",
    "asset_id",
    "api_key",
    "credential",
    "authorization:",
    "127.0.0.1",
    "localhost",
)


def assert_public_body(body: object) -> None:
    text = str(body).casefold()
    assert not any(marker in text for marker in PRIVATE_MARKERS)


def test_api_error_and_job_event_serialization() -> None:
    error = ApiError(
        code="INVALID_REQUEST_PARAMETER",
        message="Correct the request and retry.",
        details={"parameters": [{"name": "limit", "reason": "must be an integer"}]},
        request_id="agent-request-1",
    )
    assert error.as_dict() == {
        "code": "INVALID_REQUEST_PARAMETER",
        "message": "Correct the request and retry.",
        "details": {"parameters": [{"name": "limit", "reason": "must be an integer"}]},
        "request_id": "agent-request-1",
    }
    without_details = ApiError("NOT_FOUND", "Not found.", request_id="req_repeat")
    assert without_details.as_dict() == {
        "code": "NOT_FOUND",
        "message": "Not found.",
        "request_id": "req_repeat",
    }

    event = JobEvent(
        event_id="event-1",
        project_id="project-1",
        attempt_id=None,
        kind="authorized",
        sequence=0,
        created_at="2026-01-01T00:00:00+00:00",
    )
    assert event.as_dict() == {
        "event_id": "event-1",
        "project_id": "project-1",
        "attempt_id": None,
        "kind": "authorized",
        "sequence": 0,
        "created_at": "2026-01-01T00:00:00+00:00",
    }


def test_real_http_developer_contract_preserves_legacy_success_shape(tmp_path: Path) -> None:
    store, scene_id, *character = _workspace(tmp_path)
    operation = _resolve(store, scene_id, tuple(character))
    store.authorize_attempt(operation, "m4-contract", ExecutionMode.DRY_RUN, None)

    server = FoundationServer(
        free_loopback_port(), store.root, tmp_path / "developer-server.log", test_lifespan="off"
    )
    server.start()
    try:
        health = requests.get(f"{server.base_url}/api/developer/v1/health", timeout=10)
        assert health.status_code == 200
        assert health.json() == {"status": "ok", "api_version": "v1"}
        assert health.headers["content-type"].startswith("application/json")
        assert_public_body(health.text)

        failures = [
            (f"/api/developer/v1/projects/{'0' * 32}/events", 404, "PROJECT_NOT_FOUND"),
            (f"/api/developer/v1/projects/{operation.project_id}/events?limit=zero", 422, "INVALID_REQUEST_PARAMETER"),
            (f"/api/developer/v1/projects/{operation.project_id}/events?limit=0", 422, "INVALID_REQUEST_PARAMETER"),
            (f"/api/developer/v1/projects/not-an-id/events", 422, "INVALID_PROJECT_IDENTIFIER"),
            ("/api/developer/v1/missing", 404, "ROUTE_NOT_FOUND"),
        ]
        for path, status, code in failures:
            response = requests.get(f"{server.base_url}{path}", timeout=10)
            assert response.status_code == status
            assert response.headers["content-type"].startswith("application/json")
            payload = response.json()
            assert set(payload) == {"error"}
            error = payload["error"]
            assert error["code"] == code
            assert isinstance(error["message"], str) and error["message"]
            assert REQUEST_ID.fullmatch(error["request_id"]) is not None
            assert_public_body(response.text)
            if code == "INVALID_REQUEST_PARAMETER":
                assert error["details"]["parameters"][0]["name"] == "limit"

        correlated = requests.get(
            f"{server.base_url}/api/developer/v1/projects/{'0' * 32}/events",
            headers={"X-Request-ID": "agent-correlation-42"},
            timeout=10,
        )
        assert correlated.status_code == 404
        assert correlated.json()["error"]["request_id"] == "agent-correlation-42"

        legacy = requests.get(
            f"{server.base_url}/api/projects/{operation.project_id}/queue", timeout=10
        )
        assert legacy.status_code == 200
        assert isinstance(legacy.json(), list)
        assert legacy.json()[0]["attempt_id"].startswith("attempt-")
        assert_public_body(legacy.text)
    finally:
        server.stop()
