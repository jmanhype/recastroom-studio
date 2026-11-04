# SPDX-License-Identifier: MIT
"""Real store/API/Chrome proofs for per-target joint QC and provenance."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import sqlite3
from textwrap import dedent
import subprocess
import sys
from typing import Any

import pytest

from openjutsu.joint_operation_service import JointOperationService
from openjutsu.m1_types import (
    JointAudioEvidence,
    MultiPersonProvenancePack,
    TARGET_QC_CRITERIA,
    TargetQcCriterion,
    TargetQcRecord,
)
from openjutsu.provenance_pack import ProvenancePackError, build_multi_person_pack
from openjutsu.target_qc_service import TargetQcService
from openjutsu.workspace_store import WorkspaceStore
from test_m2_joint_graph import _joint_plan, _media_workspace
from test_m2_joint_runner import _ready_bundle
from tools.foundation_runtime import FoundationServer, free_loopback_port


def _audio() -> JointAudioEvidence:
    return JointAudioEvidence(
        policy="h3_generated_not_exact_source_restored",
        measurement="Whisper base.en CPU plus operator playback",
        source_transcript="Seriously? I'm right here.",
        output_transcript="Seriously? I'm right here.",
        source_speech_start_seconds=3.38,
        source_speech_end_seconds=5.56,
        output_speech_start_seconds=3.58,
        output_speech_end_seconds=5.54,
    )


def _fixture(tmp_path: Path) -> tuple[WorkspaceStore, Any, Any, JointAudioEvidence]:
    store, project_id, scene_id, values = _media_workspace(tmp_path)
    plan_record, bundle_asset_id, _bundle = _ready_bundle(
        store, project_id, scene_id, values
    )
    operation = JointOperationService(store).resolve(
        project_id, scene_id, "second", plan_record.asset_id,
        bundle_asset_id, 117, rights_attested=True,
    )
    attempt, _created = JointOperationService(store).authorize(
        project_id, operation.id, f"target-qc-{operation.fingerprint}",
        operation.backend_profile, consent=True,
    )
    output = store.stage_asset(
        project_id, "joint-output.mp4",
        io.BytesIO(store.resolve_asset(values["source"].asset_id).path.read_bytes()),
        role="joint_attempt_output", protected=True,
    )
    store.record_joint_attempt_output(
        project_id=project_id, operation_id=operation.id, attempt_id=attempt.id,
        provider_job_id="provider-target-qc", output_asset_id=output.asset_id,
        output_sha256=output.sha256, frame_count=8,
    )
    audio = TargetQcService(store).set_audio(project_id, operation.id, _audio())
    return store, operation, output, audio


def _record(
    operation: Any, target_id: str, output_sha256: str, verdict: str = "pass"
) -> TargetQcRecord:
    criteria = tuple(
        TargetQcCriterion(name, verdict, f"{name} {verdict} in source/output playback")
        for name in TARGET_QC_CRITERIA
    )
    payload: dict[str, object] = {
        "record_id": f"qc-{hashlib.sha256((operation.id + target_id + verdict).encode()).hexdigest()}",
        "project_id": operation.project_id,
        "joint_operation_id": operation.id,
        "target_id": target_id,
        "criteria": [item.__dict__ for item in criteria],
        "overall_verdict": verdict,
        "reviewer_name": "Jay",
        "review_medium": "RecastRoom side-by-side playback",
        "reviewed_at": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
        "output_sha256": output_sha256,
    }
    payload["record_sha256"] = TargetQcRecord.content_sha256(payload)
    return TargetQcRecord.from_json(payload)


def test_target_qc_requires_every_criterion_and_matches_overall_verdict(
    tmp_path: Path,
) -> None:
    _store, operation, output, _audio = _fixture(tmp_path)
    good = _record(operation, operation.targets[0].target_id, output.sha256)
    assert tuple(item.criterion for item in good.criteria) == TARGET_QC_CRITERIA
    with pytest.raises(ValueError, match="every required criterion"):
        TargetQcRecord.from_json({**json.loads(good.to_json()), "criteria": good.criteria[:-1]})
    changed = json.loads(good.to_json())
    changed["criteria"][0]["verdict"] = "fail"
    with pytest.raises(ValueError, match="overall verdict"):
        TargetQcRecord.from_json(changed)


def test_target_qc_history_and_canonical_pack_survive_reopen_and_tamper_attempts(
    tmp_path: Path,
) -> None:
    store, operation, output, _audio = _fixture(tmp_path)
    service = TargetQcService(store)
    first_target = operation.targets[0].target_id
    second_target = operation.targets[1].target_id

    initial = service.report(operation.project_id, operation.id)
    assert initial.status == "incomplete"
    assert initial.incomplete_target_ids == (first_target, second_target)
    service.append(
        operation.project_id, operation.id, first_target,
        _record(operation, first_target, output.sha256, "fail"),
    )
    failed = service.report(operation.project_id, operation.id)
    assert failed.status == "incomplete" and failed.incomplete_target_ids == (
        first_target, second_target,
    )
    with pytest.raises(ProvenancePackError):
        build_multi_person_pack(store, operation.project_id, operation.id)

    service.append(
        operation.project_id, operation.id, first_target,
        _record(operation, first_target, output.sha256),
    )
    service.append(
        operation.project_id, operation.id, second_target,
        _record(operation, second_target, output.sha256),
    )
    complete = service.report(operation.project_id, operation.id)
    assert complete.status == "complete" and complete.incomplete_target_ids == ()
    assert [record.overall_verdict for record in complete.records] == ["pass", "pass"]
    assert len(store.list_joint_target_qc(operation.project_id, operation.id)) == 3

    pack = build_multi_person_pack(store, operation.project_id, operation.id)
    canonical = pack.to_json()
    assert MultiPersonProvenancePack.from_json(canonical) == pack
    assert MultiPersonProvenancePack.content_sha256(json.loads(canonical)) == (
        pack.canonical_sha256
    )
    assert pack.qc == complete
    assert pack.output_sha256 == output.sha256
    assert pack.upstream.commit == "19304d8023bc4a78a4c412d1be5e156f72540852"
    assert pack.rights_legal_verification == "not_verified"
    assert "asset_id" not in canonical and str(tmp_path) not in canonical
    assert output.asset_id not in canonical and "workspace.sqlite3" not in canonical

    reopened = WorkspaceStore(store.root)
    persisted = reopened.get_joint_provenance_pack(
        operation.project_id, operation.id
    )
    assert persisted.canonical_json == canonical
    assert persisted.sha256 == hashlib.sha256(
        persisted.canonical_json.encode("utf-8")
    ).hexdigest()
    assert reopened.get_joint_audio_evidence(
        operation.project_id, operation.id
    ) == _audio
    with sqlite3.connect(reopened.root / "workspace.sqlite3") as db:
        assert db.execute(
            "SELECT version,name FROM schema_migrations WHERE version=8"
        ).fetchone() == (8, "joint_target_qc_and_provenance")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute("UPDATE joint_target_qc SET overall_verdict='fail'")
        with pytest.raises(sqlite3.IntegrityError, match="cannot be deleted"):
            db.execute("DELETE FROM joint_target_qc")


def test_real_chrome_per_target_review_api_and_pack_are_public_safe(
    tmp_path: Path,
) -> None:
    store, operation, output, _audio = _fixture(tmp_path)
    evidence = tmp_path / "browser-evidence"
    evidence.mkdir()
    browser_program = dedent(r'''
        import json, re, sys, time
        from pathlib import Path
        from playwright.sync_api import sync_playwright

        base_url, evidence_root, project_id, operation_id, first_target_id = sys.argv[1:]
        evidence_root = Path(evidence_root)
        requests, posts, errors = [], [], []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, channel="chrome")
            page = browser.new_page(viewport={"width": 1440, "height": 1400})
            page.on("request", lambda request: (
                requests.append((request.method, request.url)),
                posts.append(request.url) if request.method == "POST" else None,
            ))
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(f"{base_url}/#joint-qc={project_id}/{operation_id}", wait_until="domcontentloaded")
            page.wait_for_function("() => Boolean(window.StudioUI)")
            page.evaluate("() => window.StudioUI.finishWalkthrough()")
            page.wait_for_selector("#multi-person-qc-panel:not([hidden])")
            page.wait_for_function("() => document.querySelectorAll('.joint-qc-target').length === 2")
            page.wait_for_function("() => document.querySelectorAll('.joint-qc-target select').length === 18")
            assert page.locator("#joint-source-video").get_attribute("src").endswith("/source")
            assert page.locator("#joint-output-video").get_attribute("src").endswith("/output")
            body = page.locator("#multi-person-qc-panel").inner_text()
            visible_body = body.lower()
            assert "qc status" in visible_body and "incomplete" in visible_body, body
            assert operation_id in body, body
            assert "Original source" in body and "Joint output" in body, body
            assert "Review history" in body and first_target_id in body, body
            status = page.locator("#joint-qc-status").inner_text()
            assert status == "Per-target QC is incomplete."
            page.locator("#multi-person-qc-panel").screenshot(
                path=str(evidence_root / "multi-person-qc.png")
            )
            browser.close()
        (evidence_root / "browser.json").write_text(json.dumps({
            "requests": requests, "posts": posts, "errors": errors, "status": status
        }, indent=2), encoding="utf-8")
    ''')

    server = FoundationServer(free_loopback_port(), store.root, tmp_path / "server.log")
    server.start()
    try:
        import requests

        base = f"{server.base_url}/api/projects/{operation.project_id}/joint-operations/{operation.id}"
        initial_history_response = requests.post(
            f"{base}/targets/{operation.targets[0].target_id}/qc",
            json={
                "criteria": [
                    {"criterion": name, "verdict": "pass", "note": "Initial history record"}
                    for name in TARGET_QC_CRITERIA
                ],
                "reviewer_name": "Jay",
                "review_medium": "Initial source/output pass",
            }, timeout=10,
        )
        assert initial_history_response.status_code == 201, initial_history_response.text
        result = subprocess.run(
            [sys.executable, "-", server.base_url, str(evidence),
                 operation.project_id, operation.id, operation.targets[0].target_id],
            input=browser_program, text=True, timeout=120, capture_output=True,
            env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
                 "HOME": str(evidence), "TMPDIR": str(evidence)},
        )
        (evidence / "stdout.log").write_text(result.stdout, encoding="utf-8")
        (evidence / "stderr.log").write_text(result.stderr, encoding="utf-8")
        assert result.returncode == 0, result.stderr
        audio_response = requests.put(f"{base}/audio-evidence", json={
            "policy": "h3_generated_not_exact_source_restored",
            "measurement": "Whisper base.en CPU plus operator playback",
            "source_transcript": "Seriously? I'm right here.",
            "output_transcript": "Seriously? I'm right here.",
            "source_speech_start_seconds": 3.38,
            "source_speech_end_seconds": 5.56,
            "output_speech_start_seconds": 3.58,
            "output_speech_end_seconds": 5.54,
        }, timeout=10)
        assert audio_response.status_code == 200, audio_response.text
        for target in operation.targets:
            response = requests.post(
                f"{base}/targets/{target.target_id}/qc",
                json={
                    "criteria": [
                        {"criterion": name, "verdict": "pass", "note": "Operator reviewed playback"}
                        for name in TARGET_QC_CRITERIA
                    ],
                    "reviewer_name": "Jay",
                    "review_medium": "RecastRoom side-by-side playback",
                }, timeout=10,
            )
            assert response.status_code == 201, response.text
        pack_response = requests.post(f"{base}/provenance-pack", timeout=10)
        assert pack_response.status_code == 201, pack_response.text
    finally:
        server.stop()

    browser = json.loads((evidence / "browser.json").read_text(encoding="utf-8"))
    assert browser["errors"] == []
    assert browser["posts"] == []
    assert (evidence / "multi-person-qc.png").is_file()
    persisted = store.get_joint_provenance_pack(operation.project_id, operation.id)
    pack = json.loads(persisted.canonical_json)
    assert pack["qc"]["status"] == "complete"
    assert persisted.sha256 == hashlib.sha256(
        persisted.canonical_json.encode("utf-8")
    ).hexdigest()
