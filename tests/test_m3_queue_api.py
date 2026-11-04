# SPDX-License-Identifier: MIT
"""Real HTTP and SQLite restart proofs for the durable queue API."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3

import requests

from openjutsu.m1_types import ExecutionMode
from openjutsu.queue_service import QueueService
from openjutsu.workspace_store import WorkspaceStore
from test_m1_resolution import _resolve, _workspace
from test_m3_queue import reconcile_needed
from tools.foundation_runtime import FoundationServer, free_loopback_port


def durable_state(root: Path, project_id: str) -> tuple[tuple, tuple]:
    with sqlite3.connect(root / "workspace.sqlite3") as db:
        attempts = tuple(db.execute(
            "SELECT attempt_id,state,revision FROM attempts WHERE project_id=? ORDER BY attempt_id",
            (project_id,),
        ))
        events = tuple(db.execute(
            """SELECT a.attempt_id,e.sequence,e.kind FROM attempts a
               JOIN attempt_events e ON e.attempt_id=a.attempt_id
               WHERE a.project_id=? ORDER BY a.attempt_id,e.sequence""",
            (project_id,),
        ))
    return attempts, events


def test_real_http_queue_reads_are_read_only_and_intents_survive_restart(tmp_path: Path) -> None:
    store, scene_id, *character = _workspace(tmp_path)
    operation = _resolve(store, scene_id, tuple(character))
    unknown = reconcile_needed(store, operation, "unknown")
    queued = store.authorize_attempt(operation, "queued", ExecutionMode.DRY_RUN, None)
    before = durable_state(store.root, operation.project_id)

    server = FoundationServer(free_loopback_port(), store.root, tmp_path / "server.log", test_lifespan="off")
    server.start()
    try:
        base = f"{server.base_url}/api/projects/{operation.project_id}/queue"
        listed = requests.get(base, timeout=10)
        detail = requests.get(f"{base}/{unknown.id}", timeout=10)
        assert listed.status_code == detail.status_code == 200
        items = {item["attempt_id"]: item for item in listed.json()}
        assert detail.json() == items[unknown.id]
        assert items[queued.id]["state"] == "queued"
        assert durable_state(store.root, operation.project_id) == before

        reconciled = requests.post(f"{base}/{unknown.id}/reconcile-request", timeout=10)
        cancelled = requests.post(f"{base}/{queued.id}/cancel-request", timeout=10)
        assert reconciled.status_code == cancelled.status_code == 200
        assert any(item.endswith(":reconcile_intent") for item in reconciled.json()["intent_history"])
        assert cancelled.json()["durable_state"] in {"cancel_requested", "provider_confirmed_cancelled"}
        assert any(item.endswith(":cancel_intent") for item in cancelled.json()["intent_history"])
    finally:
        server.stop()

    with sqlite3.connect(store.root / "workspace.sqlite3") as db:
        assert db.execute("SELECT COUNT(*) FROM provider_receipts").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM attempt_events WHERE kind='submit_started'").fetchone()[0] == 0
    restarted = QueueService(WorkspaceStore(store.root)).list(operation.project_id)
    persisted = {item.attempt_id: item for item in restarted}
    assert any(item.endswith(":reconcile_intent") for item in persisted[unknown.id].intent_history)
    assert any(item.endswith(":cancel_intent") for item in persisted[queued.id].intent_history)
    assert json.dumps([item.as_dict() for item in restarted]).lower().find("asset_id") == -1
