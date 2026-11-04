# SPDX-License-Identifier: MIT
"""Durable queue projection proofs over real SQLite attempts/events."""
from __future__ import annotations

import json
from pathlib import Path

from openjutsu.m1_types import AttemptEvent, AttemptState as S, ExecutionMode as M
from openjutsu.queue_service import QueueService, public_queue_json
from openjutsu.workspace_store import WorkspaceStore
from test_m1_resolution import _resolve, _workspace


def reconcile_needed(store: WorkspaceStore, operation, key: str):
    attempt = store.authorize_attempt(operation, key, M.DRY_RUN, None)
    with store.worker_lock(f"worker-{key}"):
        fence = store.claim_attempt(f"worker-{key}")
        for expected, target in ((S.PREPARED, S.READY), (S.READY, S.SUBMITTING),
                                 (S.SUBMITTING, S.RECONCILE_NEEDED)):
            store.transition_attempt(fence, expected, AttemptEvent(target.value, "{}"))
    return attempt


def test_queue_projects_real_states_order_and_restart(tmp_path: Path) -> None:
    store, scene_id, *character = _workspace(tmp_path)
    operation = _resolve(store, scene_id, tuple(character))
    unknown = reconcile_needed(store, operation, "unknown")
    sdk = store.authorize_attempt(operation, "sdk", M.SDK, None)
    with store._transaction() as db:
        store._event(db, sdk.id, "owner_blocked", {})
    replay = store.authorize_attempt(operation, "replay", M.RETAINED_REPLAY, None)

    items = QueueService(store).list(operation.project_id)
    assert [item.state for item in items] == [
        "reconcile_needed", "owner_blocked", "queued",
    ]
    assert [item.attempt_id for item in items] == [unknown.id, sdk.id, replay.id]
    assert items[0].durable_state == "reconcile_needed"
    assert "remote outcome may exist" in items[0].next_action
    assert items[0].actions[0].enabled is True
    assert items[0].actions[1].enabled is False
    assert items[1].runtime_role == "official_sdk"
    assert "No verified readiness evidence was supplied for official_sdk" in items[1].readiness_reason
    assert items[2].execution_class == "non_inference"
    assert items[2].runtime_ready and items[2].runtime_role == "retained_replay"

    reopened = QueueService(WorkspaceStore(store.root)).list(operation.project_id)
    assert reopened == items


def test_submitting_ambiguity_never_projects_as_preparing(tmp_path: Path) -> None:
    store, scene_id, *character = _workspace(tmp_path)
    operation = _resolve(store, scene_id, tuple(character))
    attempt = store.authorize_attempt(operation, "ambiguous", M.SDK, None)
    with store.worker_lock("ambiguous-worker"):
        fence = store.claim_attempt("ambiguous-worker")
        store.transition_attempt(fence, S.PREPARED, AttemptEvent("ready", "{}"))
        store.transition_attempt(fence, S.READY, AttemptEvent("submitting", "{}"))
    assert store.get_attempt(operation.project_id, attempt.id).state is S.SUBMITTING
    item = QueueService(store).get(operation.project_id, attempt.id)
    assert item is not None
    assert item.state == "reconcile_needed"
    assert "never start a replacement submission automatically" in item.next_action


def test_public_queue_json_is_public_safe(tmp_path: Path) -> None:
    store, scene_id, *character = _workspace(tmp_path)
    operation = _resolve(store, scene_id, tuple(character))
    reconcile_needed(store, operation, "safe")
    payload = public_queue_json(QueueService(store).list(operation.project_id))
    text = json.dumps(payload, sort_keys=True)
    assert not any(value in text.lower() for value in (
        "/users/", "workspace.sqlite3", "asset_id", "api_key", "credential",
        "authorization:", "127.0.0.1", "localhost",
    ))
