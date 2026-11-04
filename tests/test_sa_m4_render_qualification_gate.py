# SPDX-License-Identifier: MIT
"""Local fail-closed proofs for the owner-gated SA-M4 render qualification."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import socket
from typing import Any

import pytest

from openjutsu.sa_m4_render_qualification import evaluate_sa_m4_render_qualification
from openjutsu.native_camera import NATIVE_CAMERA_LABELS

def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()

def _write(receipt_path: Path, payload: dict[str, Any], *, reseal: bool = True) -> None:
    if reseal:
        content = dict(payload)
        content.pop("receipt_sha256", None)
        canonical = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        payload["receipt_sha256"] = hashlib.sha256(canonical.encode()).hexdigest()
    receipt_path.write_text(json.dumps(payload), encoding="utf-8")

def _complete(root: Path) -> tuple[Path, dict[str, Any]]:
    root.mkdir(parents=True, exist_ok=True)
    approval = json.dumps({"schema_version": 1, "scope": "sa_m4_live_camera_render", "owner_approved": True, "cap_cents": 15}).encode()
    render = b"recorded-render-evidence"
    (root / "owner-approval.json").write_bytes(approval)
    (root / "render.mp4").write_bytes(render)
    payload: dict[str, Any] = {
        "schema_version": 1, "cap_cents": 15, "wall_time_ms": 1_234, "receipt_sha256": "",
        "authorization": {"owner_approved": True, "artifact": {"filename": "owner-approval.json", "sha256": _digest(approval)}},
        "endpoint": {"configured": True, "fingerprint": _digest(b"endpoint"), "probe_status": "passed"},
        "balance": {"status": "recorded", "before_cents": 1_000, "after_cents": 990},
        "spend": {"status": "recorded", "cents": 10},
        "job": {"status": "completed", "id": "job-001", "attempts": 1},
        "artifact": {"filename": "render.mp4", "sha256": _digest(render)},
        "review": {"owner_reviewed": True, "verdict": "approved"},
        "source": {
            "project_id": "project", "asset_id": "asset", "sha256": _digest(b"source"),
            "media_type": "video/mp4", "width": 640, "height": 480, "frame_count": 30,
            "timebase": {"num": 30, "den": 1}, "cfr": True, "has_audio": True,
            "labels": list(NATIVE_CAMERA_LABELS),
        },
    }
    path = root / "receipt.json"
    _write(path, payload)
    return path, payload

@pytest.fixture
def forbid_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(*args: object, **kwargs: object) -> None: raise AssertionError("network call attempted")
    monkeypatch.setattr(socket, "socket", denied)
    monkeypatch.setattr(socket, "create_connection", denied)

def _expect(path: Path, status: str, reasons: list[str]) -> dict[str, Any]:
    result = evaluate_sa_m4_render_qualification(path); assert result["status"] == status and result["reasons"] == reasons; return result

def test_current_absent_authorization_is_owner_blocked_without_network(forbid_network: None, tmp_path: Path) -> None:
    missing = evaluate_sa_m4_render_qualification(tmp_path / "absent.json")
    assert missing["status"] == "OWNER_BLOCKED" and missing["reasons"] == ["owner_authorization_missing"]
    assert missing["provider_calls"] == missing["network_calls"] == 0 and missing["evaluator_performed_render"] is False

def test_fail_closed_receipts_never_render_probe_or_overclaim(forbid_network: None, tmp_path: Path) -> None:
    cases: list[tuple[str, str, str, Any, str, list[str], bool]] = [
        ("remove", "endpoint", "", None, "OWNER_BLOCKED", ["endpoint_missing"], True), ("remove", "balance", "", None, "OWNER_BLOCKED", ["pre_render_balance_missing"], True), ("remove", "artifact", "", None, "OWNER_BLOCKED", ["render_artifact_missing"], True),
        ("set", "", "authorization", {"owner_approved": "yes"}, "FAIL", ["receipt_malformed"], True), ("set", "", "cap_cents", 14, "FAIL", ["wrong_hard_cap"], True), ("set", "", "api_key", "credential-value-must-not-escape", "FAIL", ["secret_material_detected"], True),
        ("set", "spend", "cents", 11, "FAIL", ["receipt_hash_mismatch"], False), ("set", "endpoint", "probe_status", "unknown", "FAIL", ["endpoint_probe_unknown"], True), ("set", "spend", "status", "unknown", "FAIL", ["spend_unknown"], True),
        ("set", "spend", "cents", 16, "FAIL", ["spend_over_cap"], True), ("set", "balance", "after_cents", 991, "FAIL", ["spend_balance_mismatch"], True), ("set", "job", "status", "failed", "FAIL", ["job_failed"], True),
        ("set", "job", "attempts", 2, "FAIL", ["job_attempt_limit_exceeded"], True), ("set", "artifact", "sha256", _digest(b"changed"), "FAIL", ["artifact_hash_mismatch"], True), ("set", "", "claims", {"three_d_capability_claimed": True}, "FAIL", ["receipt_malformed"], True),
    ]
    for kind, section, key, value, status, reasons, reseal in cases:
        path, payload = _complete(tmp_path)
        if kind == "remove": payload.pop(section)
        else: (payload if section == "" else payload[section])[key] = value
        _write(path, payload, reseal=reseal)
        result = _expect(path, status, reasons)
        assert result["provider_calls"] == result["network_calls"] == 0
        assert result["evaluator_performed_render"] is False
        assert "credential-value-must-not-escape" not in json.dumps(result)
        assert result["claims"] == {"reangle_equivalence": False, "recast_quality": False, "three_d_capability": False, "capability": "local_native_camera_viewport"}
    assert evaluate_sa_m4_render_qualification(path, expected_cap_cents=14)["reasons"] == ["wrong_hard_cap"]

def test_complete_json_receipt_source_labels_pass(forbid_network: None, tmp_path: Path) -> None:
    path, _payload = _complete(tmp_path)
    assert evaluate_sa_m4_render_qualification(path)["status"] == "PASS"
