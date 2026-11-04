# SPDX-License-Identifier: MIT
"""Real SQLite and process-restart proofs for durable developer events."""
from __future__ import annotations

from pathlib import Path
import sqlite3

import pytest
import requests

from openjutsu.event_projection import EventProjectionError, EventProjectionService
from openjutsu.m1_types import ExecutionMode
from openjutsu.workspace_store import WorkspaceStore
from test_m1_resolution import _resolve, _workspace
from test_m3_queue import reconcile_needed
from tools.foundation_runtime import FoundationServer, free_loopback_port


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


def durable_events(root: Path, project_id: str) -> list[tuple[str, str, str, int, str]]:
    with sqlite3.connect(root / "workspace.sqlite3") as db:
        rows = db.execute(
            """SELECT e.event_id,a.attempt_id,e.kind,e.sequence,e.created_at
               FROM attempt_events e JOIN attempts a ON a.attempt_id=e.attempt_id
               WHERE a.project_id=?
               ORDER BY a.project_id,a.attempt_id,e.sequence,e.event_id""",
            (project_id,),
        ).fetchall()
    return rows


def _attempt_workspace(tmp_path: Path):
    store, scene_id, *character = _workspace(tmp_path)
    operation = _resolve(store, scene_id, tuple(character))
    unknown = reconcile_needed(store, operation, "unknown")
    queued = store.authorize_attempt(operation, "queued", ExecutionMode.DRY_RUN, None)
    return store, operation, unknown, queued


def test_event_projection_is_deterministic_bounded_and_public_safe(tmp_path: Path) -> None:
    store, operation, unknown, _ = _attempt_workspace(tmp_path)
    service = EventProjectionService(store)
    projected = service.list(operation.project_id, limit=200, offset=0)
    rows = durable_events(store.root, operation.project_id)

    assert [(event.event_id, event.attempt_id, event.kind, event.sequence, event.created_at) for event in projected] == rows
    assert all(event.project_id == operation.project_id for event in projected)
    order_keys = [
        (event.project_id, event.attempt_id or "", event.sequence, event.event_id)
        for event in projected
    ]
    assert order_keys == sorted(order_keys)

    paged = service.list(operation.project_id, limit=2, offset=1) + service.list(
        operation.project_id, limit=200, offset=3
    )
    assert paged == projected[1:]
    filtered = service.list(operation.project_id, attempt_id=unknown.id)
    assert {event.attempt_id for event in filtered} == {unknown.id}
    assert filtered == tuple(event for event in projected if event.attempt_id == unknown.id)

    with pytest.raises(EventProjectionError, match="limit"):
        service.list(operation.project_id, limit=0)
    with pytest.raises(EventProjectionError, match="offset"):
        service.list(operation.project_id, offset=-1)
    with pytest.raises(EventProjectionError, match="attempt_id"):
        service.list(operation.project_id, attempt_id="")

    body = [event.as_dict() for event in projected]
    lowered = str(body).casefold()
    assert not any(marker in lowered for marker in PRIVATE_MARKERS)


def test_real_http_events_survive_app_restart_without_inventing_progress(tmp_path: Path) -> None:
    store, operation, unknown, _ = _attempt_workspace(tmp_path)
    expected = [event.as_dict() for event in EventProjectionService(store).list(operation.project_id)]
    before = durable_events(store.root, operation.project_id)

    first = FoundationServer(
        free_loopback_port(), store.root, tmp_path / "events-first.log", test_lifespan="off"
    )
    first.start()
    try:
        response = requests.get(
            f"{first.base_url}/api/developer/v1/projects/{operation.project_id}/events",
            params={"limit": 200},
            timeout=10,
        )
        assert response.status_code == 200
        assert response.json() == expected
        filtered = requests.get(
            f"{first.base_url}/api/developer/v1/projects/{operation.project_id}/events",
            params={"attempt_id": unknown.id, "limit": 2, "offset": 1},
            timeout=10,
        )
        assert filtered.status_code == 200
        expected_filtered = [item for item in expected if item["attempt_id"] == unknown.id]
        assert filtered.json() == expected_filtered[1:3]
    finally:
        first.stop()

    reopened = WorkspaceStore(store.root)
    assert [event.as_dict() for event in EventProjectionService(reopened).list(operation.project_id)] == expected
    assert durable_events(store.root, operation.project_id) == before

    second = FoundationServer(
        free_loopback_port(), store.root, tmp_path / "events-second.log", test_lifespan="off"
    )
    second.start()
    try:
        restarted = requests.get(
            f"{second.base_url}/api/developer/v1/projects/{operation.project_id}/events",
            timeout=10,
        )
        assert restarted.status_code == 200
        assert restarted.json() == expected
        assert durable_events(store.root, operation.project_id) == before
        assert restarted.headers["content-type"].startswith("application/json")
    finally:
        second.stop()
