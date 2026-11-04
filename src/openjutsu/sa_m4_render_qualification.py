# SPDX-License-Identifier: MIT
"""Fail-closed qualification for an owner-gated SA-M4 live camera render."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, ValidationError

from .api_contracts import assert_public_payload
from .native_camera import CameraSourceFacts, NATIVE_CAMERA_LABELS

_HASH = r"^[0-9a-f]{64}$"
_FILENAME = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"
_JOB_ID = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"
_SECRET_KEY = re.compile(r"(?:^|[_-])(?:api[_-]?key|token|secret|password|credential)(?:$|[_-])", re.I)
_REQUIRED_SOURCE_LABELS = frozenset(NATIVE_CAMERA_LABELS)

class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

class ArtifactReference(_StrictModel): filename: StrictStr = Field(pattern=_FILENAME); sha256: StrictStr = Field(pattern=_HASH)
class OwnerAuthorization(_StrictModel): owner_approved: StrictBool; artifact: ArtifactReference | None = None
class OwnerAuthorizationArtifact(_StrictModel): schema_version: Literal[1]; scope: Literal["sa_m4_live_camera_render"]; owner_approved: Literal[True]; cap_cents: Literal[15]
class EndpointEvidence(_StrictModel): configured: StrictBool; fingerprint: StrictStr | None = Field(default=None, pattern=_HASH); probe_status: Literal["passed", "unknown", "failed"]
class BalanceEvidence(_StrictModel): status: Literal["recorded", "unknown", "failed"]; before_cents: StrictInt | None = Field(default=None, ge=0); after_cents: StrictInt | None = Field(default=None, ge=0)
class SpendEvidence(_StrictModel): status: Literal["recorded", "unknown", "failed"]; cents: StrictInt | None = Field(default=None, ge=0)
class JobEvidence(_StrictModel): status: Literal["completed", "unknown", "failed"]; id: StrictStr | None = Field(default=None, pattern=_JOB_ID); attempts: StrictInt = Field(ge=0)
class ArtifactEvidence(_StrictModel): filename: StrictStr | None = Field(default=None, pattern=_FILENAME); sha256: StrictStr | None = Field(default=None, pattern=_HASH)
class ReviewEvidence(_StrictModel): owner_reviewed: StrictBool; verdict: Literal["approved", "rejected", "pending"]
class TruthfulnessClaims(_StrictModel): reangle_equivalence_claimed: Literal[False] = False; recast_quality_claimed: Literal[False] = False; three_d_capability_claimed: Literal[False] = False
class RenderQualificationReceipt(_StrictModel):
    schema_version: Literal[1]; cap_cents: StrictInt
    wall_time_ms: StrictInt | None = Field(default=None, ge=0); receipt_sha256: StrictStr = Field(pattern=_HASH)
    authorization: OwnerAuthorization | None = None; endpoint: EndpointEvidence | None = None
    balance: BalanceEvidence | None = None; spend: SpendEvidence | None = None
    job: JobEvidence | None = None; artifact: ArtifactEvidence | None = None
    review: ReviewEvidence | None = None; source: CameraSourceFacts | None = None
    claims: TruthfulnessClaims = Field(default_factory=TruthfulnessClaims)

def _result(status: str, reasons: tuple[str, ...]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": 1, "status": status, "reasons": list(reasons), "expected_cap_cents": 15,
        "provider_calls": 0, "network_calls": 0, "evaluator_performed_render": False,
        "secret_material_exposed": False,
        "claims": {
            "reangle_equivalence": False, "recast_quality": False,
            "three_d_capability": False, "capability": "local_native_camera_viewport",
        },
    }
    assert_public_payload(payload, label="SA-M4 render qualification result")
    return payload

def _fail(reason: str | tuple[str, ...]) -> dict[str, Any]:
    return _result("FAIL", (reason,) if isinstance(reason, str) else reason)

def _blocked(reasons: tuple[str, ...]) -> dict[str, Any]:
    return _result("OWNER_BLOCKED", reasons)

def _contains_secret(value: object) -> bool:
    if isinstance(value, dict):
        return any(isinstance(key, str) and bool(_SECRET_KEY.search(key)) or _contains_secret(item) for key, item in value.items())
    if isinstance(value, list):
        return any(_contains_secret(item) for item in value)
    return False

def _receipt_hash(payload: dict[str, Any]) -> str:
    content = dict(payload)
    content.pop("receipt_sha256", None)
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

def _read_artifact(directory: Path, reference: ArtifactReference) -> bytes:
    path = directory / reference.filename
    if path.is_symlink() or path.name != reference.filename:
        raise ValueError("unsafe receipt artifact")
    try:
        resolved = path.resolve(strict=True)
        if resolved.parent != directory.resolve(strict=True) or not resolved.is_file():
            raise ValueError("receipt artifact must remain in the receipt directory")
        return resolved.read_bytes()
    except FileNotFoundError as error:
        raise FileNotFoundError from error

def _authorization_is_valid(receipt_path: Path, receipt: RenderQualificationReceipt) -> str | None:
    authorization = receipt.authorization
    if authorization is None or not authorization.owner_approved or authorization.artifact is None:
        return None
    try:
        content = _read_artifact(receipt_path.parent, authorization.artifact)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return "authorization_artifact_invalid"
    if hashlib.sha256(content).hexdigest() != authorization.artifact.sha256:
        return "authorization_artifact_hash_mismatch"
    try:
        OwnerAuthorizationArtifact.model_validate_json(content)
    except ValidationError:
        return "authorization_artifact_invalid"
    return "valid"
def _decode_receipt(receipt_path: Path, expected_cap_cents: int) -> RenderQualificationReceipt | dict[str, Any]:
    if type(expected_cap_cents) is not int or expected_cap_cents != 15:
        return _fail("wrong_hard_cap")
    try:
        raw = json.loads(receipt_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _blocked(("owner_authorization_missing",))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return _fail("receipt_malformed")
    if not isinstance(raw, dict) or _contains_secret(raw):
        return _fail("secret_material_detected" if isinstance(raw, dict) else "receipt_malformed")
    source = raw.get("source")
    if isinstance(source, dict) and isinstance(source.get("labels"), list):
        source["labels"] = tuple(source["labels"])
    try:
        receipt = RenderQualificationReceipt.model_validate(raw)
    except ValidationError:
        return _fail("receipt_malformed")
    if receipt.cap_cents != 15:
        return _fail("wrong_hard_cap")
    if receipt.receipt_sha256 != _receipt_hash(raw):
        return _fail("receipt_hash_mismatch")
    return receipt
def _owner_blockers(receipt: RenderQualificationReceipt) -> list[str]:
    blocked: list[str] = []
    if receipt.endpoint is None or not receipt.endpoint.configured:
        blocked.append("endpoint_missing")
    if receipt.balance is None:
        blocked.append("pre_render_balance_missing")
    if receipt.artifact is None:
        blocked.append("render_artifact_missing")
    if receipt.review is None or not receipt.review.owner_reviewed or receipt.review.verdict != "approved":
        blocked.append("owner_media_review_missing")
    return blocked
def _runtime_failure(receipt: RenderQualificationReceipt) -> str | None:
    if receipt.wall_time_ms is None:
        return "wall_time_missing"
    if receipt.source is None:
        return "source_facts_missing"
    labels = receipt.source.labels
    if not _REQUIRED_SOURCE_LABELS.issubset(labels) or any(
        "reangle" in label.lower() or "recast" in label.lower() for label in labels
    ):
        return "source_truth_label_invalid"
    if receipt.endpoint.fingerprint is None or receipt.endpoint.probe_status != "passed":
        return "endpoint_probe_unknown"
    return None
def _accounting_failure(receipt: RenderQualificationReceipt, cap: int) -> str | None:
    if receipt.balance.status != "recorded" or receipt.balance.before_cents is None or receipt.balance.after_cents is None:
        return "balance_incomplete"
    if receipt.spend is None or receipt.spend.status != "recorded" or receipt.spend.cents is None:
        return "spend_unknown"
    if receipt.spend.cents > cap or receipt.balance.before_cents - receipt.balance.after_cents != receipt.spend.cents:
        return "spend_over_cap" if receipt.spend.cents > cap else "spend_balance_mismatch"
    if receipt.job is None:
        return "job_missing"
    if receipt.job.status != "completed":
        return f"job_{receipt.job.status}"
    if receipt.job.id is None or receipt.job.attempts != 1:
        return "job_attempt_limit_exceeded"
    return None
def _artifact_failure(receipt_path: Path, receipt: RenderQualificationReceipt) -> str | None:
    try:
        content = _read_artifact(receipt_path.parent, receipt.artifact)
    except FileNotFoundError:
        return "render_artifact_missing"
    except (OSError, ValueError):
        return "render_artifact_invalid"
    if receipt.artifact.sha256 is None or hashlib.sha256(content).hexdigest() != receipt.artifact.sha256:
        return "artifact_hash_mismatch"
    return None
def _evidence_failure(receipt_path: Path, receipt: RenderQualificationReceipt, cap: int) -> str | None:
    return (_runtime_failure(receipt) or _accounting_failure(receipt, cap)
            or _artifact_failure(receipt_path, receipt))
def evaluate_sa_m4_render_qualification(receipt_path: Path, *, expected_cap_cents: int = 15) -> dict[str, Any]:
    """Evaluate recorded evidence only; never probe, render, spend, or retry."""
    decoded = _decode_receipt(receipt_path, expected_cap_cents)
    if isinstance(decoded, dict):
        return decoded
    receipt = decoded
    authorization_state = _authorization_is_valid(receipt_path, receipt)
    if authorization_state == "valid":
        blocked = _owner_blockers(receipt)
        if blocked:
            return _blocked(tuple(blocked))
    elif authorization_state is None:
        return _blocked(("owner_authorization_missing",))
    else:
        return _fail((authorization_state,))
    failure = _evidence_failure(receipt_path, receipt, expected_cap_cents)
    if failure == "render_artifact_missing":
        return _blocked((failure,))
    if failure is not None:
        return _fail(failure)
    return _result("PASS", ())
