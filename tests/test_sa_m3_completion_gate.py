#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Damage and distractor proofs for the SA-M3 all-native completion gate."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import sqlite3

import pytest

from openjutsu.sa_m3_completion import evaluate_sa_m3_completion
from openjutsu.take_service import TakeService
from openjutsu.workspace_store import WorkspaceStore
from tools.foundation_runtime import FFPROBE
from test_sa_m3_effect_families import build_sa_m3_evidence


@pytest.fixture(scope="session")
def complete_sa_m3(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_sa_m3_evidence(tmp_path_factory.mktemp("sa-m3-complete") / "sa-m3")[0]


def _status(root: Path) -> dict:
    return json.loads((root / "status.json").read_text())


def _sql(root: Path, statement: str, values: tuple[object, ...] = ()) -> None:
    with sqlite3.connect(root / "workspace" / "workspace.sqlite3") as db:
        db.execute(statement, values)


def _output(root: Path, family: str) -> Path:
    status = _status(root); store = WorkspaceStore(root / "workspace")
    take = store.get_take(status["project_id"], status["families"][family]["take_id"])
    return store.resolve_asset(take.output.asset_id).path


def _drop_regional(root: Path) -> None:
    take = _status(root)["families"]["regional_matte"]["take_id"]
    _sql(root, "DELETE FROM reviews WHERE take_id=?", (take,))
    _sql(root, "DELETE FROM takes WHERE take_id=?", (take,))


def _source(root: Path) -> WorkspaceStore:
    status = _status(root); store = WorkspaceStore(root / "workspace")
    source_id = store.get_scene_revision(
        status["project_id"], status["scene_revision_id"]).source.asset_id
    return store.resolve_asset(source_id)


def _gallery(root: Path) -> None:
    _drop_regional(root); status = _status(root); store = WorkspaceStore(root / "workspace")
    source = _source(root)
    with source.path.open(mode="rb") as content:
        store.stage_asset(status["project_id"], "gallery-distractor.mp4", content, role="gallery")


def _retained(root: Path) -> None:
    _drop_regional(root); status = _status(root); store = WorkspaceStore(root / "workspace")
    source = _source(root)
    with source.path.open(mode="rb") as content:
        TakeService(store).import_unqualified(status["project_id"], status["shot_id"], None, content)


def _provider(root: Path) -> None:
    attempt = _status(root)["families"]["regional_matte"]["attempt_id"]
    _sql(root, "UPDATE attempts SET mode='comfy', provider_id='unrelated' WHERE attempt_id=?", (attempt,))


def test_sa_m3_gate_rejects_output_review_lineage_and_distractor_damage(
    tmp_path: Path, complete_sa_m3: Path
) -> None:
    labels = []
    for family in ("whole_frame_look", "regional_matte", "source_composite"):
        for damage in ("missing", "zero", "damaged", "review", "lineage"):
            labels.append(f"{family}:{damage}")
    labels += ["gallery:metadata", "retained:media", "provider:attempt"]
    for label in labels:
        root = tmp_path / label.replace(":", "-")
        shutil.copytree(complete_sa_m3, root)
        family, damage = label.split(":")
        if damage in {"missing", "zero", "damaged"}:
            path = _output(root, family)
            if damage == "missing":
                path.unlink()
            elif damage == "zero":
                path.write_bytes(b"")
            else:
                path.write_bytes(path.read_bytes() + b"\x00")
        elif damage == "review":
            _sql(root, "DELETE FROM reviews WHERE take_id=?",
                 (_status(root)["families"][family]["take_id"],))
        elif damage == "lineage":
            _sql(root, "UPDATE attempts SET state='failed' WHERE attempt_id=?",
                 (_status(root)["families"][family]["attempt_id"],))
        elif family == "gallery":
            _gallery(root)
        elif family == "retained":
            _retained(root)
        else:
            _provider(root)
        gate = evaluate_sa_m3_completion(root, ffprobe=str(FFPROBE))
        assert gate["state"] == "incomplete", label
        assert gate["failed_checks"], label
