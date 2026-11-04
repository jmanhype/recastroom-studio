# SPDX-License-Identifier: MIT
"""Real SQLite/FFmpeg proof that rerender is fresh, non-inference, and non-destructive."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3

from openjutsu.attempt_worker import cpu_adapters, run_once
from openjutsu.m1_types import AttemptState, ExecutionMode, ReviewVerdict
from openjutsu.recipe_service import RecipeService
from openjutsu.studio_catalog import BUILTIN_MANIFESTS
from openjutsu.take_service import TakeService
from openjutsu.timeline_service import TimelineService
from openjutsu.workspace_store import WorkspaceStore
from test_m1_resolution import _resolve, _workspace


def take_for(store: WorkspaceStore, operation_id: str):
    with store._connect() as db:
        row = db.execute(
            "SELECT take_id FROM takes WHERE operation_id=?", (operation_id,)
        ).fetchone()
    assert row is not None
    return store.get_take(store.list_projects()[0].project_id, row[0])


def test_fresh_rerender_preserves_explicit_keeper_and_never_reuses_request_key(tmp_path: Path) -> None:
    store, scene_id, *character = _workspace(tmp_path)
    project_id = store.list_projects()[0].project_id
    manifest = next(item for item in BUILTIN_MANIFESTS if item.recipe_id == "recast-room")
    operation = RecipeService(store).resolve(
        project_id, scene_id, "second", _resolve(store, scene_id, tuple(character)).pin,
        tuple(character), 117, rights_attested=True, typed_recipe=manifest,
    )
    first_key = "desk-first-request"
    first = store.authorize_attempt(operation, first_key, ExecutionMode.DRY_RUN, None)
    with store.worker_lock("first-owner"):
        assert run_once(store, cpu_adapters(store))
    assert store.get_attempt(project_id, first.id).state is AttemptState.COMPLETED
    first_take = take_for(store, operation.id)
    service = TakeService(store)
    service.review(first_take.id, ReviewVerdict.KEEPER, "Human accepted the first deterministic keeper.")
    service.select(project_id, scene_id, "second", first_take.id, 0)

    second_key = "desk-second-fresh-request"
    second = store.authorize_attempt(operation, second_key, ExecutionMode.DRY_RUN, None)
    reused = store.authorize_attempt(operation, first_key, ExecutionMode.DRY_RUN, None)
    assert second.id != first.id and second.client_request_id != first.client_request_id
    assert reused.id == first.id
    with store.worker_lock("second-owner"):
        assert run_once(store, cpu_adapters(store))
    assert store.get_attempt(project_id, second.id).state is AttemptState.COMPLETED

    with store._connect() as db:
        rows = db.execute(
            "SELECT attempt_id,client_request_id FROM attempts WHERE operation_id=? ORDER BY created_at,attempt_id",
            (operation.id,),
        ).fetchall()
        take_rows = db.execute("SELECT take_id,attempt_id FROM takes WHERE operation_id=?", (operation.id,)).fetchall()
    assert [row["client_request_id"] for row in rows] == [first_key, second_key]
    assert len(take_rows) == 2
    selected = TimelineService(store).snapshot(project_id, scene_id).shots[1]
    assert selected.selected_take_id == first_take.id
    assert len(store.list_reviews(first_take.id)) == 1

    provenance = json.loads(operation.canonical_json)
    assert provenance["recipe"]["non_inference"] is True
    assert provenance["recipe_manifest"]["recipe_id"] == manifest.recipe_id
    with sqlite3.connect(store.root / "workspace.sqlite3") as db:
        assert db.execute("SELECT COUNT(*) FROM provider_receipts WHERE attempt_id IN (?,?)", (first.id, second.id)).fetchone()[0] == 2
