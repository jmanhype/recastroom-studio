# SPDX-License-Identifier: MIT
"""Damage proofs for the fail-closed M3 completion gate."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import sqlite3

from openjutsu.m3_completion import evaluate_m3_completion


def _status(root: Path) -> dict:
    return json.loads((root / "status.json").read_text(encoding="utf-8"))


def _write_status(root: Path, status: dict) -> None:
    (root / "status.json").write_text(json.dumps(status), encoding="utf-8")


def _sqlite(root: Path) -> sqlite3.Connection:
    return sqlite3.connect(root / "workspace" / "workspace.sqlite3")


def _replace_selection(root: Path) -> None:
    status = _status(root)
    with _sqlite(root) as db:
        db.execute("DELETE FROM selection_events")
        db.execute(
            "INSERT INTO selection_events VALUES (?,?,?,?,?,?,?)",
            ("selection-damage", status["project_id"], status["scene_revision_id"], "second",
             status["takes"]["rerender_take_id"], 1, "2026-11-02T00:00:00Z"),
        )


def _tamper_json(path: Path, change: dict) -> None:
    payload = json.loads(path.read_text(encoding="utf-8")) | change
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_m3_gate_fails_closed_on_real_evidence_damage(
    tmp_path: Path, m3_studio_evidence: Path
) -> None:
    def wrong_package_hash(root: Path) -> None:
        status = _status(root)
        status["imported_package"]["exact_package_bytes_sha256"] = "0" * 64
        _write_status(root, status)

    def drop_package(root: Path) -> None:
        with _sqlite(root) as db:
            db.execute("DELETE FROM assets WHERE role='recipe_package'")

    def damage_attempt(root: Path) -> None:
        with _sqlite(root) as db:
            db.execute(
                "UPDATE attempts SET state='submitting' "
                "WHERE rowid=(SELECT MIN(rowid) FROM attempts)"
            )

    def damage_export(root: Path) -> None:
        path = root / "final" / "fixed-export.mp4"
        path.write_bytes(path.read_bytes() + b"\x00")

    def tamper_browser(root: Path) -> None:
        _tamper_json(root / "browser" / "phase2.json", {"errors": ["tampered"]})

    def tamper_provenance(root: Path) -> None:
        path = root / "final" / "provenance.json"
        path.write_text(path.read_text(encoding="utf-8") + "\n")

    cases = {
        "wrong_package_hash": wrong_package_hash,
        "missing_package_rows": drop_package,
        "damaged_attempt_state": damage_attempt,
        "silent_selection_replacement": _replace_selection,
        "damaged_export_bytes": damage_export,
        "tampered_browser_receipt": tamper_browser,
        "tampered_provenance": tamper_provenance,
    }
    for name, damage in cases.items():
        root = tmp_path / name
        shutil.copytree(m3_studio_evidence, root)
        damage(root)
        gate = evaluate_m3_completion(root)
        assert gate["state"] == "incomplete", name
        assert gate["failed_checks"], name
