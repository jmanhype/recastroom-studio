# SPDX-License-Identifier: MIT
"""Fail-closed promotion gate for the complete multi-person M2 milestone."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
from typing import Any

from openjutsu.m1_types import TARGET_QC_CRITERIA, MultiPersonProvenancePack
from openjutsu.scene_reference_service import SceneReferenceService
from openjutsu.target_qc_service import TargetQcService
from openjutsu.workspace_store import WorkspaceStore, WorkspaceStoreError


_REQUIRED_CRITERIA = frozenset(TARGET_QC_CRITERIA)


def _json(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return payload


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open(mode="rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _probe(path: Path, ffprobe: str) -> dict[str, Any]:
    result = subprocess.run(
        [ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        check=True, capture_output=True, text=True, timeout=30,
    )
    payload = json.loads(result.stdout)
    if not isinstance(payload, dict):
        raise ValueError("ffprobe output is malformed")
    return payload


def _check(name: str, passed: bool, evidence: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "status": "pass" if passed else "fail", "evidence": evidence}


def _operator_acceptance(
    path: Path, output_sha256: str, pack_sha256: str
) -> tuple[bool, dict[str, Any]]:
    if not path.is_file():
        return False, {"recorded": False}
    try:
        payload = _json(path)
        valid = (
            payload.get("schema_version") == 1
            and payload.get("operator") == "Jay"
            and payload.get("verdict") == "accepted"
            and isinstance(payload.get("accepted_at"), str)
            and payload["accepted_at"].endswith("Z")
            and payload.get("final_output_sha256") == output_sha256
            and payload.get("provenance_pack_sha256") == pack_sha256
            and isinstance(payload.get("review_medium"), str)
            and bool(payload["review_medium"].strip())
        )
        return valid, {
            "recorded": True,
            "verdict": payload.get("verdict"),
            "accepted_at": payload.get("accepted_at"),
            "output_hash_matches": payload.get("final_output_sha256") == output_sha256,
            "pack_hash_matches": payload.get("provenance_pack_sha256") == pack_sha256,
        }
    except (OSError, ValueError, json.JSONDecodeError) as error:
        return False, {"recorded": True, "error": type(error).__name__}


def _output_check(operation, output, status, output_facts, output_sha256):
    passed = (
        len(operation.targets) == 3
        and output.provider_job_id == status.get("backend", {}).get("provider_job_id")
        and output.output_sha256 == output_facts.get("sha256") == output_sha256
        and output.frame_count == output_facts.get("frames")
    )
    return _check("real_multi_person_output", passed, {
        "target_count": len(operation.targets),
        "provider_job_id": output.provider_job_id,
        "output_sha256": output_sha256,
        "durable_output_id": output.output_id,
    })


def _qc_check(report, operation, output_sha256):
    passed = (
        report.status == "complete"
        and report.incomplete_target_ids == ()
        and len(report.records) == len(operation.targets)
        and all(record.overall_verdict == "pass" for record in report.records)
        and all(
            frozenset(item.criterion for item in record.criteria) == _REQUIRED_CRITERIA
            and len(record.criteria) == len(_REQUIRED_CRITERIA)
            for record in report.records
        )
        and all(record.output_sha256 == output_sha256 for record in report.records)
    )
    return _check("independent_target_qc", passed, {
        "status": report.status,
        "record_count": len(report.records),
        "target_ids": [record.target_id for record in report.records],
        "criteria_per_target": (
            len(next(iter(report.records)).criteria) if report.records else 0
        ),
    })


def _rights_check(bundle, qc_status, operation):
    passed = (
        bundle.get("human_inspection_state") == "accepted"
        and bundle.get("automated_legal_verification") is False
        and len(bundle.get("rights_record_hashes", [])) == len(operation.targets)
        and qc_status.get("provenance_pack", {}).get(
            "rights_legal_verification"
        ) == "not_verified"
    )
    return _check("independent_target_rights", passed, {
        "human_inspection_state": bundle.get("human_inspection_state"),
        "rights_record_count": len(bundle.get("rights_record_hashes", [])),
        "automated_legal_verification": bundle.get("automated_legal_verification"),
    })


def _pack_check(pack, pack_bytes, pack_sha256, qc_status, db_pack, operation, output_sha256):
    expected = (pack.source_sha256, pack.scene_reference_sha256, pack.graph_sha256,
                pack.effective_graph_sha256, pack.output_sha256)
    actual = (operation.source_sha256, operation.scene_reference_sha256,
              operation.graph_sha256, operation.effective_graph_sha256, output_sha256)
    passed = (
        pack_sha256 == qc_status.get("provenance_pack", {}).get("canonical_bytes_sha256")
        and pack.canonical_sha256 == qc_status.get("provenance_pack", {}).get("content_sha256")
        and db_pack.canonical_json.encode("utf-8") == pack_bytes
        and db_pack.sha256 == pack_sha256
        and pack.qc.status == "complete"
        and pack.rights_legal_verification == "not_verified"
        and expected == actual
    )
    return _check("canonical_provenance_pack", passed, {
        "export_sha256": pack_sha256,
        "content_sha256": pack.canonical_sha256,
        "output_sha256": pack.output_sha256,
        "rights_legal_verification": pack.rights_legal_verification,
    })


def _media_check(output_path, review_path, output, output_facts, qc_status, output_sha256, ffprobe):
    probe = _probe(output_path, ffprobe)
    streams = probe.get("streams", [])
    video = next((item for item in streams if item.get("codec_type") == "video"), {})
    audio = next((item for item in streams if item.get("codec_type") == "audio"), {})
    audio_evidence = qc_status.get("audio", {})
    passed = (
        review_path.is_file()
        and video.get("codec_name") == output_facts.get("video_codec")
        and audio.get("codec_name") == output_facts.get("audio_codec")
        and int(video.get("nb_frames", 0)) == output.frame_count
        and int(audio.get("channels", 0)) == output_facts.get("audio_channels")
        and audio_evidence.get("policy") == "h3_generated_not_exact_source_restored"
        and audio_evidence.get("source_transcript") is not None
        and audio_evidence.get("output_transcript") is not None
    )
    return _check("probe_and_review_media", passed, {
        "output_sha256": output_sha256,
        "side_by_side_sha256": _sha256(review_path) if review_path.is_file() else None,
        "video_codec": video.get("codec_name"),
        "audio_codec": audio.get("codec_name"),
        "frame_count": video.get("nb_frames"),
        "audio_policy": audio_evidence.get("policy"),
    })


def _restart_check(root, project_id, operation_id, operation, output, report, db_pack):
    reopened = WorkspaceStore(root / "workspace")
    passed = (
        reopened.get_joint_operation(project_id, operation_id) == operation
        and reopened.get_joint_output_for_operation(project_id, operation_id) == output
        and TargetQcService(reopened).report(project_id, operation_id) == report
        and reopened.get_joint_provenance_pack(project_id, operation_id) == db_pack
    )
    return _check("restart_persistence", passed, {
        "operation_id": operation_id,
        "target_qc_records": len(report.records),
        "provenance_pack_rows": 1,
    })


def evaluate_m2_completion(root: Path, *, ffprobe: str = "ffprobe") -> dict[str, Any]:
    """Return a public-safe gate; malformed or missing evidence fails closed."""
    try:
        return _evaluate(root, ffprobe=ffprobe)
    except (
        OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError,
        WorkspaceStoreError,
    ) as error:
        return {
            "schema_version": 1,
            "state": "incomplete",
            "failed_checks": ["evidence_readable"],
            "checks": [_check("evidence_readable", False, {
                "error": type(error).__name__,
            })],
            "hashes": {},
        }


def _evaluate(root: Path, *, ffprobe: str) -> dict[str, Any]:
    root = root.resolve(strict=True)
    status = _json(root / "status.json")
    qc_status = _json(root / "qc" / "status.json")
    operation_facts = status.get("operation", {})
    output_facts = status.get("output", {})
    pack_path = root / "qc" / "provenance-pack.json"
    pack_bytes = pack_path.read_bytes()
    pack_sha256 = hashlib.sha256(pack_bytes).hexdigest()
    pack = MultiPersonProvenancePack.from_json(json.loads(pack_bytes))

    store = WorkspaceStore(root / "workspace")
    project_id = str(operation_facts.get("project_id", ""))
    operation_id = str(operation_facts.get("operation_id", ""))
    operation = store.get_joint_operation(project_id, operation_id)
    output = store.get_joint_output_for_operation(project_id, operation_id)
    report = TargetQcService(store).report(project_id, operation_id)
    bundle = SceneReferenceService(store).provenance(
        project_id, operation.bundle_asset_id
    )
    output_path = root / "run" / "joint-three-person.mp4"
    output_sha256 = _sha256(output_path)
    review_path = root / "review" / "source_vs_output.mp4"
    checks = [
        _output_check(operation, output, status, output_facts, output_sha256),
        _qc_check(report, operation, output_sha256),
        _rights_check(bundle, qc_status, operation),
    ]
    db_pack = store.get_joint_provenance_pack(project_id, operation_id)
    checks.extend([
        _pack_check(
            pack, pack_bytes, pack_sha256, qc_status, db_pack, operation, output_sha256
        ),
        _media_check(
            output_path, review_path, output, output_facts, qc_status,
            output_sha256, ffprobe,
        ),
        _restart_check(
            root, project_id, operation_id, operation, output, report, db_pack
        ),
    ])

    accepted, acceptance_evidence = _operator_acceptance(
        root / "final" / "operator-acceptance.json", output_sha256, pack_sha256
    )
    checks.append(_check("operator_final_acceptance", accepted, acceptance_evidence))

    failed = [item["name"] for item in checks if item["status"] != "pass"]
    return {
        "schema_version": 1,
        "state": "complete" if not failed else "incomplete",
        "failed_checks": failed,
        "checks": checks,
        "hashes": {
            "output_sha256": output_sha256,
            "provenance_pack_export_sha256": pack_sha256,
            "provenance_pack_content_sha256": pack.canonical_sha256,
        },
    }
