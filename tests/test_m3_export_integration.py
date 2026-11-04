# SPDX-License-Identifier: MIT
"""Real fixed-export immutability proof across a later explicit selection change."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from openjutsu.attempt_worker import cpu_adapters, run_once
from openjutsu.edit_service import EditService
from openjutsu.m1_types import AudioPolicy, EditItem, ExecutionMode, FrameRange, ReviewVerdict
from openjutsu.recipe_service import RecipeService
from openjutsu.studio_catalog import BUILTIN_MANIFESTS
from openjutsu.take_service import TakeService
from openjutsu.workspace_store import WorkspaceStore
from test_m1_resolution import _resolve, _workspace
from test_m3_review_rerender import take_for


def fixed_export_fixture(tmp_path: Path):
    store, scene_id, *character = _workspace(tmp_path)
    project_id = store.list_projects()[0].project_id
    manifest = next(item for item in BUILTIN_MANIFESTS if item.recipe_id == "recast-room")
    operation = RecipeService(store).resolve(
        project_id, scene_id, "second", _resolve(store, scene_id, tuple(character)).pin,
        tuple(character), 117, rights_attested=True, typed_recipe=manifest,
    )
    first = store.authorize_attempt(operation, "export-first", ExecutionMode.DRY_RUN, None)
    second = store.authorize_attempt(operation, "export-second-fresh", ExecutionMode.DRY_RUN, None)
    with store.worker_lock("export-worker"):
        assert run_once(store, cpu_adapters(store))
        assert run_once(store, cpu_adapters(store))
    assert store.get_attempt(project_id, first.id).state.name == "COMPLETED"
    assert store.get_attempt(project_id, second.id).state.name == "COMPLETED"
    with store._connect() as db:
        first_take_id, second_take_id = [db.execute(
            "SELECT take_id FROM takes WHERE attempt_id=?", (attempt_id,)
        ).fetchone()[0] for attempt_id in (first.id, second.id)]
    service = TakeService(store)
    service.review(first_take_id, ReviewVerdict.KEEPER, "Human accepted the fixed-export keeper.")
    service.select(project_id, scene_id, "second", first_take_id, 0)
    return store, project_id, scene_id, operation, first_take_id, second_take_id


def test_fixed_export_survives_later_selection_and_exposes_hash(tmp_path: Path) -> None:
    store, project_id, scene_id, operation, keeper, replacement = fixed_export_fixture(tmp_path)
    service = EditService(store)
    revision = service.create_revision(project_id, scene_id, (EditItem(
        "second", keeper, FrameRange(8, 16), None, FrameRange(0, 8),
    ),), AudioPolicy.SOURCE_EDIT_MAP)
    exported = service.export_revision(revision.id)
    output = store.resolve_asset(str(exported.asset_id))
    assert exported.state == "completed" and exported.sha256
    assert hashlib.sha256(output.path.read_bytes()).hexdigest() == exported.sha256
    checks = json.loads(exported.checks_json)
    assert checks["audio"]["policy"] == "source_edit_map"

    TakeService(store).select(project_id, scene_id, "second", replacement, 1)
    reread = store.get_export(project_id, exported.id)
    assert reread == exported
    assert hashlib.sha256(store.resolve_asset(str(reread.asset_id)).path.read_bytes()).hexdigest() == exported.sha256
