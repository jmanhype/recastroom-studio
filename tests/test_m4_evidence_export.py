# SPDX-License-Identifier: MIT
"""Canonical M4 evidence export across SQLite, HTTP, CLI, and restart."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest
import requests

from openjutsu.api_contracts import assert_public_payload
from openjutsu.evidence_export import EvidenceExportError, EvidenceExportService
from openjutsu.m3_completion import evaluate_m3_completion
from openjutsu.workspace_store import WorkspaceStore
from test_m4_cli import PRIVATE_MARKERS, assert_public_output
from tools.foundation_runtime import (
    FFPROBE,
    FoundationServer,
    child_environment,
    free_loopback_port,
)


REPO = Path(__file__).resolve().parents[1]


def assert_public_bytes(content: bytes) -> None:
    assert_public_payload(json.loads(content.decode("utf-8")), label="test evidence")
    text = content.decode("utf-8").casefold()
    assert not any(marker in text for marker in PRIVATE_MARKERS)


def accepted_evidence(tmp_path: Path, m3_studio_evidence: Path):
    root = tmp_path / "accepted-evidence"
    shutil.copytree(m3_studio_evidence, root)
    status = json.loads((root / "status.json").read_text(encoding="utf-8"))
    before = evaluate_m3_completion(root, ffprobe=str(FFPROBE))
    assert before["state"] == "incomplete"
    assert before["failed_checks"] == ["operator_final_acceptance"]
    acceptance = {
        "schema_version": 1,
        "operator": "Jay",
        "verdict": "accepted",
        "accepted_at": "2026-11-03T00:00:00Z",
        "review_medium": "Deterministic local evidence review",
        "m3_export_sha256": status["export"]["sha256"],
        "provenance_sha256": status["provenance"]["sha256"],
        "gate_scope": "m3_studio_surface_only",
    }
    (root / "final" / "operator-acceptance.json").write_text(
        json.dumps(acceptance, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    assert evaluate_m3_completion(root, ffprobe=str(FFPROBE))["state"] == "complete"
    return WorkspaceStore(root / "workspace"), root, status["project_id"]


def durable_counts(root: Path) -> tuple[int, int, int, int]:
    with sqlite3.connect(root / "workspace" / "workspace.sqlite3") as db:
        return tuple(
            db.execute(
                """SELECT (SELECT COUNT(*) FROM provider_receipts),
                          (SELECT COUNT(*) FROM attempts WHERE mode != 'dry_run'),
                          (SELECT COUNT(*) FROM attempt_events),
                          (SELECT COUNT(*) FROM attempts)"""
            ).fetchone()
        )


def run_evidence_cli(server: FoundationServer, project_id: str, data_dir: Path) -> bytes:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "openjutsu.cli",
            "evidence",
            project_id,
            "--server",
            server.base_url,
            "--timeout",
            "10",
        ],
        cwd=REPO,
        env=child_environment(data_dir),
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8")
    assert result.stderr == b""
    return result.stdout


def test_bundle_is_canonical_hash_separated_public_safe_and_repeatable(
    tmp_path: Path, m3_studio_evidence: Path
) -> None:
    store, root, project_id = accepted_evidence(tmp_path, m3_studio_evidence)
    service = EvidenceExportService(store, root)
    bundle = service.build(project_id)
    repeat = service.build(project_id)
    canonical = bundle.to_json()
    payload = bundle.as_dict()

    assert canonical == json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    assert bundle.canonical_sha256 == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert payload["content_sha256"] != bundle.canonical_sha256
    without_inner = deepcopy(payload)
    del without_inner["content_sha256"]
    assert payload["content_sha256"] == hashlib.sha256(
        json.dumps(without_inner, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    ).hexdigest()
    assert repeat.to_json() == canonical
    assert EvidenceExportService(WorkspaceStore(store.root), root).build(
        project_id
    ).to_json() == canonical

    assert payload["schema_version"] == 1
    assert set(payload["sections"]) == {
        "queue",
        "events",
        "selected_take_provenance",
        "m3_completion",
    }
    for section in payload["sections"].values():
        assert section["schema_version"] == 1
        assert section["source"] == "durable SQLite"
        assert section["generated_from_durable_state"] is True
        assert section["confidence"] == "verified"
        assert section["unknown_fields"] == []
        assert isinstance(section["source_service"], str) and section["source_service"]
        assert isinstance(section["content_sha256"], str)
    assert payload["sections"]["m3_completion"]["result"]["state"] == "complete"
    assert_public_payload(payload, label="evidence export")


def test_missing_event_provenance_or_export_evidence_fails_closed(
    tmp_path: Path, m3_studio_evidence: Path
) -> None:
    store, root, project_id = accepted_evidence(tmp_path, m3_studio_evidence)
    service = EvidenceExportService(store, root)
    assert service.build(project_id).canonical_sha256

    missing_root = EvidenceExportService(WorkspaceStore(store.root), tmp_path / "missing")
    with pytest.raises(EvidenceExportError, match="M3 completion evidence"):
        missing_root.build(project_id)

    (root / "final" / "provenance.json").unlink()
    with pytest.raises(EvidenceExportError, match="M3 completion evidence"):
        service.build(project_id)

    export_path = root / "final" / "fixed-export.mp4"
    export_path.write_bytes(export_path.read_bytes() + b"\x00")
    with pytest.raises(EvidenceExportError, match="M3 completion evidence"):
        service.build(project_id)


def test_event_damage_changes_hash_and_inner_hashes_are_distinct(
    tmp_path: Path, m3_studio_evidence: Path
) -> None:
    store, root, project_id = accepted_evidence(tmp_path, m3_studio_evidence)
    service = EvidenceExportService(store, root)
    before = service.build(project_id)
    before_events = before.as_dict()["sections"]["events"]["content_sha256"]

    with store._transaction() as db:
        event_id = db.execute("SELECT event_id FROM attempt_events ORDER BY rowid LIMIT 1").fetchone()[0]
        replacement = "damaged-" + event_id
        db.execute("UPDATE attempt_events SET event_id=? WHERE event_id=?", (replacement, event_id))
    after = service.build(project_id)
    assert after.canonical_sha256 != before.canonical_sha256
    assert after.as_dict()["content_sha256"] != before.as_dict()["content_sha256"]
    assert (
        after.as_dict()["sections"]["events"]["content_sha256"] != before_events
    )


def test_real_api_cli_and_restart_exports_are_byte_identical(
    tmp_path: Path, m3_studio_evidence: Path
) -> None:
    store, root, project_id = accepted_evidence(tmp_path, m3_studio_evidence)
    expected = EvidenceExportService(store, root).build(project_id)
    before_counts = durable_counts(root)

    first = FoundationServer(
        free_loopback_port(), store.root, tmp_path / "evidence-first.log", test_lifespan="off"
    )
    first.start()
    try:
        metadata = requests.get(
            f"{first.base_url}/api/developer/v1/projects/{project_id}/evidence",
            timeout=10,
        )
        assert metadata.status_code == 200
        assert metadata.json() == {
            "schema_version": 1,
            "project_id": project_id,
            "canonical_sha256": expected.canonical_sha256,
            "content_sha256": expected.as_dict()["content_sha256"],
            "section_names": [
                "events",
                "m3_completion",
                "queue",
                "selected_take_provenance",
            ],
        }
        assert_public_output(metadata.text)

        exported = requests.get(
            f"{first.base_url}/api/developer/v1/projects/{project_id}/evidence/export",
            timeout=10,
        )
        assert exported.status_code == 200
        assert exported.content == expected.to_json().encode("utf-8")
        assert exported.headers["content-type"].startswith("application/json")
        assert exported.headers["x-evidence-sha-256"] == expected.canonical_sha256
        assert_public_bytes(exported.content)
        cli_bytes = run_evidence_cli(first, project_id, store.root)
        assert cli_bytes == exported.content
    finally:
        first.stop()

    reopened = WorkspaceStore(store.root)
    assert (
        EvidenceExportService(reopened, root).build(project_id).to_json()
        == expected.to_json()
    )
    second = FoundationServer(
        free_loopback_port(), reopened.root, tmp_path / "evidence-second.log", test_lifespan="off"
    )
    second.start()
    try:
        restarted = requests.get(
            f"{second.base_url}/api/developer/v1/projects/{project_id}/evidence/export",
            timeout=10,
        )
        assert restarted.status_code == 200
        assert restarted.content == expected.to_json().encode("utf-8")
        assert restarted.headers["x-evidence-sha-256"] == expected.canonical_sha256
        assert run_evidence_cli(second, project_id, reopened.root) == restarted.content
    finally:
        second.stop()

    assert durable_counts(root) == before_counts
    assert before_counts[1] == 0
