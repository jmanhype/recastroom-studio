# SPDX-License-Identifier: MIT
"""Typed HTTP boundary for M1 source upload and immutable scene confirmation."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import shutil
import subprocess
import tempfile
import os
import time
from pathlib import Path
from typing import Any, Literal
from fractions import Fraction
import uuid

from fastapi import APIRouter, File, HTTPException, Query, Request, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, model_validator
from fastapi.responses import FileResponse, JSONResponse

from openjutsu.m1_types import (
    AttemptState,
    AudioPolicy, CastPlan, EditItem, ExecutionMode, FrameRange, RecipePin, ShotSpec,
    JointAudioEvidence, MultiPersonProvenancePack, TargetQcRecord,
    Readiness, Timebase, WordTiming, dto_json,
)
from openjutsu.attempt_service import AttemptService
from openjutsu.native_effect import NATIVE_EFFECT_MANIFEST, NativeEffectAdapter, NativeEffectRequest, NativeEffectService, PixelRegion
from openjutsu.native_camera import (
    NATIVE_CAMERA_PIN,
    NATIVE_CAMERA_LABELS,
    NativeCameraAdapter,
    NativeCameraPreviewRequest,
    NativeCameraRequest,
    NativeCameraService,
    native_camera_comparison_filter,
)
from openjutsu.native_effect_contract import NativeEffectContract, NativeEffectContractError, validate_effect_compatibility
from openjutsu.casting import CASTING_NOT_QUALIFIED_MESSAGE
from openjutsu.casting_service import CastingPlanError, CastingService
from openjutsu.edit_service import EditService
from openjutsu.joint_recast_graph import JOINT_RECAST_GRAPH_PATH, load_joint_recast_graph
from openjutsu.joint_recast_preparation import (
    JointRecastPreparation,
    JointRecastPreparationError,
)
from openjutsu.joint_operation_service import JointOperationService, JointOperationServiceError
from openjutsu.joint_sdk_runner import JointSdkConfigurationError, JointSdkRunner
from openjutsu.managed_adapters import CPUManagedAdapter
from openjutsu.provenance_pack import ProvenancePackError, build_multi_person_pack
from openjutsu.queue_service import QueueService, public_queue_json
from openjutsu.recipe_manifest import RecipeRuntimeRole
from openjutsu.recipe_manifest_service import RecipeManifestService
from openjutsu.recipe_service import (
    CastingNotQualifiedError,
    OFFLINE_PIN,
    RecipeResolutionError,
    RecipeService,
    recipe_catalog,
)
from openjutsu.scene_service import SceneService, SceneServiceError, UnsupportedSourceError
from openjutsu.scene_reference_service import (
    SceneReferenceService,
    SceneReferenceServiceError,
)
from openjutsu.studio_catalog import BUILTIN_MANIFESTS
from openjutsu.target_qc_service import TargetQcService, TargetQcServiceError
from openjutsu.m1_types import ReplayReceipt, ReviewVerdict, WindowMap
from openjutsu.take_service import TakeService
from openjutsu.timeline_service import TimelineService
from openjutsu.workspace_store import (
    AssetIntegrityError,
    AttemptConflictError,
    NotFoundError,
    UnsafePathError,
    ValidationError,
    WorkspaceStore,
    WorkspaceStoreError,
)


def _active_store(request: Request, default: WorkspaceStore) -> WorkspaceStore:
    active = getattr(request.app.state, "workspace_store", None)
    return active if isinstance(active, WorkspaceStore) else default


def _error(error: Exception) -> HTTPException:
    if isinstance(error, NotFoundError):
        return HTTPException(status_code=404, detail=str(error))
    if isinstance(
        error,
        (
            ValidationError,
            UnsafePathError,
            SceneServiceError,
            RecipeResolutionError,
            CastingPlanError,
            JointRecastPreparationError,
            SceneReferenceServiceError,
            JointOperationServiceError,
            ValueError,
        ),
    ):
        return HTTPException(status_code=422, detail=str(error))
    if isinstance(error, AssetIntegrityError):
        return HTTPException(status_code=409, detail=str(error))
    return HTTPException(status_code=503, detail="Managed scene operation failed.")


def _service(store: WorkspaceStore, ffprobe: str) -> SceneService:
    try:
        return SceneService(store, ffprobe=ffprobe)
    except WorkspaceStoreError as error:
        raise _error(error) from error


def _joint_image_filename(upload: UploadFile) -> str:
    filename = upload.filename or ""
    suffix = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    content_type = (upload.content_type or "").split(";", 1)[0].lower()
    if "/" in filename or "\\" in filename or filename in {"", ".", ".."}:
        raise HTTPException(status_code=422, detail="joint reference must be a safe filename")
    if f".{suffix}" not in {".jpeg", ".jpg", ".png"} or content_type not in {
        "image/jpeg", "image/png",
    }:
        raise HTTPException(status_code=422, detail="joint reference must be a PNG or JPEG image")
    try:
        prefix = upload.file.read(8)
        upload.file.seek(0)
    except (OSError, ValueError) as error:
        raise HTTPException(status_code=422, detail="joint reference could not be read") from error
    if not any(prefix.startswith(signature) for signature in (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
        raise HTTPException(status_code=422, detail="joint reference image bytes do not match PNG or JPEG")
    return filename


def _bundle_response(
    service: SceneReferenceService, project_id: str, bundle_asset_id: str
) -> dict[str, object]:
    bundle = service.load_bundle(project_id, bundle_asset_id)
    bundle_id = service.bundle_locator(project_id, bundle_asset_id)
    return {
        "bundle_id": bundle_id,
        "bundle": dto_json(bundle),
        "provenance": service.provenance(project_id, bundle_asset_id),
        "image_preview_url": (
            f"/api/projects/{project_id}/joint-scene-reference-bundles/"
            f"{bundle_id}/image"
        ),
    }


def _comparison_geometry(window: WindowMap) -> tuple[int, int, int, int, str]:
    """Return the immutable typed-window source/decoder projection for FFmpeg."""
    TakeService._validated_window(window)
    rate = Fraction(window.source_timebase.den, window.source_timebase.num)
    return (
        window.source_range.start, window.source_range.end,
        window.decoder_keep.start, window.decoder_keep.end,
        f"{rate.numerator}/{rate.denominator}",
    )


def _comparison_window(store: WorkspaceStore, take: object) -> WindowMap:
    from openjutsu.m1_types import TakeRecord
    if not isinstance(take, TakeRecord) or take.scene_revision_id is None:
        raise ValidationError("comparison requires an attached take")
    with store._connect() as db:
        row = db.execute(
            """SELECT window_json FROM qualified_replay_receipts
               WHERE take_id=? AND project_id=? AND scene_revision_id=? AND shot_id=?""",
            (take.id, take.project_id, take.scene_revision_id, take.shot_id),
        ).fetchone()
    if row is None:
        if take.operation_id is None or take.origin != "dry_run":
            raise ValidationError("attached take lacks immutable qualified window authority")
        operation = store.get_operation(take.project_id, take.operation_id)
        if (operation.scene_revision_id, operation.shot_id) != (
            take.scene_revision_id, take.shot_id
        ):
            raise ValidationError("comparison operation scope mismatch")
        return operation.window
    if take.operation_id is None:
        raise ValidationError(
            "EVIDENCE_UNAVAILABLE: NULL-operation carrier storage is not a "
            "trusted historical comparison verifier"
        )
    try:
        carrier_window = WindowMap.from_json(str(row["window_json"]))
    except (TypeError, ValueError) as error:
        raise ValidationError("qualified replay window authority is malformed") from error
    if take.operation_id is None:
        return carrier_window
    operation = store.get_operation(take.project_id, take.operation_id)
    if (operation.scene_revision_id, operation.shot_id) != (
        take.scene_revision_id, take.shot_id
    ) or operation.window != carrier_window:
        raise ValidationError("comparison operation and carrier windows disagree")
    return carrier_window


class RecipePinPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    recipe_id: StrictStr = Field(min_length=1, max_length=128)
    version: StrictStr = Field(min_length=1, max_length=128)
    raw_graph_sha256: StrictStr = Field(min_length=64, max_length=64, pattern=r"[0-9a-f]{64}")
    profile_id: StrictStr = Field(min_length=1, max_length=128)
    adapter_version: StrictStr = Field(min_length=1, max_length=128)
    endpoint_fingerprint: StrictStr = Field(min_length=64, max_length=64, pattern=r"[0-9a-f]{64}")


class WordTimingIntervalPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    start: float
    end: float
    word: StrictStr


class WordTimingPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source_asset_id: StrictStr
    source_sha256: StrictStr
    words: list[WordTimingIntervalPayload]

    @model_validator(mode="before")
    @classmethod
    def validate_domain(cls, value: Any) -> dict[str, Any]:
        try:
            return dto_json(WordTiming.from_json(value))
        except (TypeError, ValueError, OverflowError) as error:
            # Do not reflect malformed text or non-JSON finite numbers in errors.
            raise HTTPException(422, "Invalid word timing payload") from error


class ResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scene_revision_id: StrictStr = Field(min_length=1, max_length=128)
    shot_id: StrictStr = Field(min_length=1, max_length=128)
    pin: RecipePinPayload
    character_version: tuple[StrictStr, StrictInt]
    seed: StrictInt = Field(ge=0, le=2**53 - 1)
    rights_attested: StrictBool = False
    word_timing: WordTimingPayload | None = None
    cast_plan_asset_id: StrictStr | None = Field(default=None, min_length=1, max_length=128)


class RecipeOperationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recipe_id: StrictStr = Field(min_length=1, max_length=128)
    recipe_version: StrictStr = Field(min_length=1, max_length=128)
    recipe_manifest_sha256: StrictStr = Field(min_length=64, max_length=64, pattern=r"[0-9a-f]{64}")
    scene_revision_id: StrictStr = Field(min_length=1, max_length=128)
    shot_id: StrictStr = Field(min_length=1, max_length=128)
    character_version: tuple[StrictStr, StrictInt]
    seed: StrictInt = Field(ge=0, le=2**53 - 1)
    rights_attested: StrictBool = False


class AuthorizeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: StrictStr = Field(min_length=1, max_length=128)
    client_request_id: StrictStr = Field(min_length=1, max_length=128)
    mode: Literal["dry_run", "retained_replay", "comfy", "sdk"]
    challenger_of: StrictStr | None = None


class ReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    verdict: Literal["keeper", "reject", "needs_review"]
    note: StrictStr = Field(min_length=1, max_length=4000)


class SelectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    take_id: StrictStr | None = None
    expected_revision: StrictInt = Field(ge=0)


class FrameRangePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    start: StrictInt = Field(ge=0)
    end: StrictInt = Field(gt=0)


class EditItemPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    shot_id: StrictStr = Field(min_length=1, max_length=128)
    take_id: StrictStr | None = Field(default=None, min_length=1, max_length=128)
    source_range: FrameRangePayload
    decoder_keep: FrameRangePayload | None = None
    timeline_range: FrameRangePayload


class TimebasePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    num: StrictInt = Field(ge=1)
    den: StrictInt = Field(ge=1)


class EditRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    scene_revision_id: StrictStr = Field(min_length=1, max_length=128)
    items: list[EditItemPayload] = Field(min_length=1)
    audio: Literal["source_edit_map", "mute", "source_stream_copy"]
    timebase: TimebasePayload | None = None


class HumanInspectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    state: Literal["unreviewed", "accepted", "rejected"]


class TargetRightsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source_performer_authority: StrictBool
    replacement_likeness_consent: StrictBool
    license_reference: StrictStr = Field(min_length=1, max_length=4000)
    reviewer_name: StrictStr = Field(min_length=1, max_length=200)
    state: Literal["unreviewed", "accepted", "rejected"]


class JointOperationResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    scene_revision_id: StrictStr = Field(min_length=1, max_length=128)
    shot_id: StrictStr = Field(min_length=1, max_length=128)
    bundle_id: StrictStr = Field(min_length=1, max_length=128)
    cast_plan_sha256: StrictStr = Field(min_length=64, max_length=64)
    seed: StrictInt = Field(ge=0, lt=2**63)
    backend_profile: Literal["sdk"]
    rights_attested: StrictBool


class JointAuthorizeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    client_request_id: StrictStr = Field(min_length=1, max_length=128)
    backend_profile: Literal["sdk"]
    consent: StrictBool


class TargetQcCriterionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    criterion: Literal[
        "face_identity", "eyes_gaze", "mouth_lip_sync", "hands",
        "body_ownership", "mask_seam_boundary", "background_preservation",
        "motion_continuity", "audio",
    ]
    verdict: Literal["pass", "needs_review", "fail"]
    note: StrictStr = Field(min_length=1, max_length=2000)


class TargetQcRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    criteria: list[TargetQcCriterionPayload] = Field(min_length=9, max_length=9)
    reviewer_name: StrictStr = Field(min_length=1, max_length=200)
    review_medium: StrictStr = Field(min_length=1, max_length=2000)


class JointAudioEvidenceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    policy: Literal[
        "h3_generated_not_exact_source_restored", "source_stream_copy",
        "source_edit_map", "mute",
    ]
    measurement: StrictStr = Field(min_length=1, max_length=200)
    source_transcript: StrictStr = Field(min_length=1, max_length=4000)
    output_transcript: StrictStr = Field(min_length=1, max_length=4000)
    source_speech_start_seconds: float = Field(ge=0)
    source_speech_end_seconds: float = Field(gt=0)
    output_speech_start_seconds: float = Field(ge=0)
    output_speech_end_seconds: float = Field(gt=0)


def _attempt_error(error: Exception) -> HTTPException:
    # No raw exception, path, credentials, transport body, or arbitrary event payload.
    status, code = (503, "ATTEMPT_UNAVAILABLE")
    if isinstance(error, NotFoundError):
        status, code = 404, "ATTEMPT_OR_OPERATION_NOT_FOUND"
    elif isinstance(error, (AttemptConflictError, AssetIntegrityError)):
        status, code = 409, "ATTEMPT_CONFLICT"
    elif isinstance(error, (ValidationError, ValueError)):
        status, code = 422, "INVALID_ATTEMPT_REQUEST"
    return HTTPException(status_code=status, detail=code)


def _joint_error(error: Exception) -> HTTPException:
    if isinstance(error, JointSdkConfigurationError):
        return HTTPException(status_code=503, detail=error.as_dict()["error"])
    if isinstance(error, NotFoundError):
        return HTTPException(status_code=404, detail="JOINT_OPERATION_NOT_FOUND")
    if isinstance(error, AttemptConflictError):
        return HTTPException(status_code=409, detail="JOINT_REQUEST_KEY_CONFLICT")
    if isinstance(error, (ValidationError, JointOperationServiceError, ValueError)):
        return HTTPException(status_code=422, detail="INVALID_JOINT_OPERATION_REQUEST")
    return HTTPException(status_code=503, detail="JOINT_OPERATION_UNAVAILABLE")


def _provenance_error(error: Exception) -> HTTPException:
    if isinstance(error, NotFoundError):
        return HTTPException(status_code=404, detail="JOINT_PROVENANCE_NOT_FOUND")
    if isinstance(error, (ProvenancePackError, TargetQcServiceError)):
        return HTTPException(status_code=409, detail="JOINT_QC_INCOMPLETE")
    if isinstance(error, (ValidationError, ValueError)):
        return HTTPException(status_code=422, detail="INVALID_JOINT_PROVENANCE_REQUEST")
    return HTTPException(status_code=503, detail="JOINT_PROVENANCE_UNAVAILABLE")


def _joint_operation_response(
    service: JointOperationService, operation: object
) -> dict[str, object]:
    from openjutsu.m1_types import JointResolvedOperation
    if not isinstance(operation, JointResolvedOperation):
        raise ValidationError("joint operation response is malformed")
    attempts = service.attempts(operation.project_id, operation.id)
    return operation.public_json() | {
        "attempts": [dto_json(attempt) for attempt in attempts],
        "provider_attempt_submitted": False,
    }


def create_m1_router(store: WorkspaceStore, *, ffprobe: str = "ffprobe", ffmpeg: str = "ffmpeg") -> APIRouter:
    """Mount the active-store M1 scene API without exposing local paths."""
    router = APIRouter()

    @router.post("/api/projects/{project_id}/attempts")
    def authorize_attempt(project_id: str, request: Request, payload: AuthorizeRequest) -> JSONResponse:
        active = _active_store(request, store)
        try:
            operation = active.get_operation(project_id, payload.operation_id)
            attempt, created = active._authorize_attempt(operation, payload.client_request_id,
                ExecutionMode(payload.mode), payload.challenger_of)
        except (WorkspaceStoreError, ValueError) as error:
            raise _attempt_error(error) from error
        return JSONResponse(dto_json(attempt), status_code=201 if created else 200)

    @router.get(
        "/api/projects/{project_id}/scene-revisions/{scene_revision_id}/"
        "shots/{shot_id}/native-camera"
    )
    def inspect_native_camera(
        project_id: str, scene_revision_id: str, shot_id: str, request: Request
    ) -> JSONResponse:
        try:
            facts = NativeCameraService(
                _active_store(request, store), ffprobe=ffprobe
            ).inspect(project_id, scene_revision_id, shot_id)
        except (WorkspaceStoreError, ValueError, RuntimeError, OSError) as error:
            raise _error(error) from error
        return JSONResponse(facts.model_dump(mode="json"))

    @router.post(
        "/api/projects/{project_id}/scene-revisions/{scene_revision_id}/"
        "shots/{shot_id}/native-camera/preview"
    )
    def preview_native_camera(
        project_id: str,
        scene_revision_id: str,
        shot_id: str,
        payload: NativeCameraPreviewRequest,
        request: Request,
    ) -> Response:
        try:
            preview = NativeCameraService(
                _active_store(request, store), ffprobe=ffprobe
            ).preview(project_id, scene_revision_id, shot_id, payload, ffmpeg=ffmpeg)
        except (WorkspaceStoreError, ValueError, RuntimeError, OSError) as error:
            raise _error(error) from error
        return Response(
            preview,
            media_type="video/mp4",
            headers={
                "X-Operation-Kind": "native_camera_transform",
                "X-Runtime": "local_ffmpeg",
                "X-Is-3D": "false",
                "X-Novel-View": "NOT 3D novel-view",
            },
        )

    @router.post("/api/projects/{project_id}/native-cameras")
    def run_native_camera(
        project_id: str, payload: NativeCameraRequest, request: Request
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            service = NativeCameraService(active, ffprobe=ffprobe)
            adapter = NativeCameraAdapter(active, ffmpeg=ffmpeg, ffprobe=ffprobe)
            operation = service.resolve(
                project_id, payload.scene_revision_id, payload.shot_id, payload
            )
            adapter.preflight(operation)
            attempt = active.authorize_attempt(
                operation, payload.client_request_id, ExecutionMode.DRY_RUN, None
            )
            deadline = time.monotonic() + 10.0
            while attempt.state not in {
                AttemptState.COMPLETED, AttemptState.FAILED,
                AttemptState.PROVIDER_CONFIRMED_CANCELLED,
            }:
                if time.monotonic() >= deadline:
                    raise RuntimeError("native camera worker did not finish")
                if getattr(request.app.state, "worker_error", None):
                    raise RuntimeError("native camera worker failed")
                time.sleep(0.01)
                attempt = active.get_attempt(project_id, attempt.id)
            if attempt.state is not AttemptState.COMPLETED:
                raise RuntimeError("native camera worker failed")
            take = next(
                item
                for item in active.list_attached_takes(
                    project_id, payload.scene_revision_id, payload.shot_id
                )
                if item.attempt_id == attempt.id
            )
            with active._connect() as db:
                measured_row = db.execute(
                    """SELECT payload_json FROM attempt_events WHERE attempt_id=?
                       AND kind='native_camera_measurement' ORDER BY sequence DESC LIMIT 1""",
                    (attempt.id,),
                ).fetchone()
                receipt_row = db.execute(
                    """SELECT payload_json FROM attempt_events WHERE attempt_id=?
                       AND kind='native_camera_receipt' ORDER BY sequence DESC LIMIT 1""",
                    (attempt.id,),
                ).fetchone()
            if measured_row is None or receipt_row is None:
                raise ValueError("native camera output measurement is missing")
            measurement = json.loads(measured_row[0])
            receipt = json.loads(receipt_row[0])
            output = take.output
        except (WorkspaceStoreError, ValueError, RuntimeError, OSError) as error:
            raise _error(error) from error
        return JSONResponse(
            {
                "take": dto_json(take),
                "operation_id": operation.id,
                "attempt_id": attempt.id,
                "output": dto_json(output),
                "measurement": measurement,
                "operation": json.loads(operation.canonical_json)["public"],
                "receipt": receipt,
                "labels": list(NATIVE_CAMERA_LABELS),
            },
            status_code=201,
        )

    @router.get("/api/projects/{project_id}/attempts")
    def list_attempts(project_id: str, request: Request) -> JSONResponse:
        try:
            return JSONResponse([dto_json(item) for item in _active_store(request, store).list_attempts(project_id)])
        except WorkspaceStoreError as error:
            raise _attempt_error(error) from error

    @router.get(
        "/api/projects/{project_id}/scene-revisions/{scene_revision_id}/"
        "shots/{shot_id}/native-effect-readiness"
    )
    def native_effect_readiness(
        project_id: str,
        scene_revision_id: str,
        shot_id: str,
        request: Request,
        preset: Literal["warm_film", "cool_noir"],
        rights_attested: bool,
        source_asset_id: str = Query(min_length=1, max_length=128),
        recipe_manifest_sha256: str = Query(pattern=r"^[0-9a-f]{64}$"),
        x: int = Query(ge=0),
        y: int = Query(ge=0),
        width: int = Query(gt=0),
        height: int = Query(gt=0),
    ) -> JSONResponse:
        """Measure source geometry and validate a native request without mutation."""
        active = _active_store(request, store)

        def refused(code: str, detail: str, facts: dict[str, object] | None = None
                    ) -> JSONResponse:
            return JSONResponse({
                "ready": False,
                "code": code,
                "detail": detail,
                "source_facts": facts,
                "expected_region": None,
                "runtime": "local-ffmpeg",
                "labels": ["Local FFmpeg", "No model", "No provider", "No GPU"],
            })

        try:
            scene = active.get_scene_revision(project_id, scene_revision_id)
            shot = next((item for item in scene.shots if item.id == shot_id), None)
            if shot is None or shot.kind != "render":
                return refused("invalid_shot", "A frozen render shot is required.")
            manifests = RecipeManifestService(active).list(project_id)
            manifest = next(
                (item for item in manifests
                 if item == NATIVE_EFFECT_MANIFEST
                 and item.canonical_sha256 == recipe_manifest_sha256),
                None,
            )
            if manifest is None:
                return refused(
                    "recipe_not_imported",
                    "The validated native recipe must be imported into this project.",
                )
            try:
                contract = NativeEffectContract.from_recipe(manifest)
            except NativeEffectContractError:
                return refused("invalid_contract", "The native recipe contract is invalid.")
            if not rights_attested:
                return refused(
                    "rights_not_attested",
                    "Explicit source and likeness rights attestation is required.",
                )
            if source_asset_id != scene.source.asset_id:
                return refused(
                    "source_scope_mismatch",
                    "The selected source must own the frozen scene revision.",
                )
            resolved_source = active.resolve_asset(scene.source.asset_id)
            source = resolved_source.record
            timing = SceneService(active, ffprobe=ffprobe).probe_source(source.asset_id)
            probe_tool = shutil.which(ffprobe)
            if probe_tool is None:
                return refused("local_tool_unavailable", "The local ffprobe executable is unavailable.")
            measurement = subprocess.run(
                [probe_tool, "-v", "error", "-show_entries", "stream=codec_type,width,height",
                 "-of", "json", str(resolved_source.path)],
                check=True, capture_output=True, timeout=30, env={},
            )
            streams = json.loads(measurement.stdout).get("streams", [])
            video = next((item for item in streams if item.get("codec_type") == "video"), None)
            if video is None:
                return refused("source_measurement_failed", "Measured video dimensions are missing.")
            facts: dict[str, object] = {
                "project_id": project_id,
                "asset_id": source.asset_id,
                "sha256": source.sha256,
                "media_type": source.media_type,
                "width": int(video["width"]),
                "height": int(video["height"]),
                "frame_count": timing.frame_count,
                "timebase": dto_json(timing.timebase),
                "cfr": timing.cfr,
            }
            expected_region = PixelRegion(x=0, y=0, width=int(video["width"]), height=int(video["height"]))
            readiness = validate_effect_compatibility(
                contract, scene, facts, PixelRegion(x=x, y=y, width=width, height=height)
            )
            return JSONResponse({
                "ready": readiness.ready,
                "code": readiness.code,
                "detail": readiness.detail,
                "source_facts": facts,
                "expected_region": expected_region.model_dump(mode="json"),
                "runtime": "local-ffmpeg",
                "labels": ["Local FFmpeg", "No model", "No provider", "No GPU"],
            })
        except (WorkspaceStoreError, ValueError, KeyError, TypeError,
                UnicodeError, json.JSONDecodeError, subprocess.SubprocessError, OSError) as error:
            raise _error(error) from error

    @router.post("/api/projects/{project_id}/native-effects")
    def run_native_effect(
        project_id: str, payload: NativeEffectRequest, request: Request
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            operation = NativeEffectService(active, ffprobe=ffprobe).resolve(
                project_id, payload.scene_revision_id, payload.shot_id,
                NATIVE_EFFECT_MANIFEST, payload,
            )
            attempt = active.authorize_attempt(
                operation, payload.client_request_id, ExecutionMode.DRY_RUN, None
            )
            adapter = NativeEffectAdapter(active, ffmpeg=ffmpeg, ffprobe=ffprobe)
            output = adapter.execute(operation)
            take = next(item for item in active.list_attached_takes(
                project_id, payload.scene_revision_id, payload.shot_id)
                if item.attempt_id == attempt.id)
            measurement = adapter.last_measurement
            if measurement is None:
                raise ValueError("native output measurement is missing")
        except (WorkspaceStoreError, ValueError, RuntimeError, OSError) as error:
            raise _error(error) from error
        return JSONResponse({"take": dto_json(take), "operation_id": operation.id,
                             "attempt_id": attempt.id, "output": dto_json(output),
                             "measurement": measurement}, status_code=201)

    @router.post("/api/projects/{project_id}/attempts/{attempt_id}/{action}")
    def control_attempt(project_id: str, attempt_id: str, action: Literal["cancel", "reconcile"],
                        request: Request) -> JSONResponse:
        active = _active_store(request, store)
        try:
            active.get_attempt(project_id, attempt_id)
            service = AttemptService(active)
            result = service.request_cancel(attempt_id) if action == "cancel" else service.reconcile(attempt_id)
        except (WorkspaceStoreError, ValueError) as error:
            raise _attempt_error(error) from error
        return JSONResponse(dto_json(result))

    @router.post("/api/projects/{project_id}/sources")
    async def upload_source(
        project_id: str,
        request: Request,
        file: UploadFile = File(...),
    ) -> JSONResponse:
        active = _active_store(request, store)
        filename = file.filename or ""
        if not filename:
            raise HTTPException(status_code=422, detail="A source video file is required.")
        try:
            active.get_project(project_id)
            staged = active.stage_asset(
                project_id,
                filename,
                file.file,
                role="source",
                protected=True,
            )
            timing = _service(active, ffprobe).probe_source(staged.asset_id)
        except (WorkspaceStoreError, SceneServiceError) as error:
            raise _error(error) from error
        finally:
            await file.close()
        return JSONResponse(dto_json(timing), status_code=201)

    @router.get("/api/projects/{project_id}/scenes")
    async def list_scenes(project_id: str, request: Request) -> JSONResponse:
        active = _active_store(request, store)
        try:
            scenes = active.list_scene_revisions(project_id)
        except WorkspaceStoreError as error:
            raise _error(error) from error
        return JSONResponse([dto_json(scene) for scene in scenes])

    @router.post("/api/projects/{project_id}/scenes")
    async def confirm_scene(project_id: str, request: Request, payload: dict[str, Any]) -> JSONResponse:
        active = _active_store(request, store)
        source_asset_id = payload.get("source_asset_id")
        raw_shots = payload.get("shots")
        if not isinstance(source_asset_id, str):
            raise HTTPException(status_code=422, detail="source_asset_id is required.")
        if not isinstance(raw_shots, list) or not raw_shots:
            raise HTTPException(status_code=422, detail="shots must be a non-empty array.")
        shots: list[ShotSpec] = []
        for index, raw_shot in enumerate(raw_shots):
            try:
                shots.append(ShotSpec.from_json(raw_shot))
            except (TypeError, ValueError) as error:
                raise HTTPException(
                    status_code=422,
                    detail=f"shots[{index}] is invalid: {error}",
                ) from error
        try:
            scene = _service(active, ffprobe).confirm_shots(
                project_id,
                source_asset_id,
                tuple(shots),
            )
        except (WorkspaceStoreError, SceneServiceError) as error:
            raise _error(error) from error
        return JSONResponse(dto_json(scene), status_code=201)

    @router.get("/api/projects/{project_id}/recipes")
    async def recipes(project_id: str, request: Request) -> JSONResponse:
        active = _active_store(request, store)
        try:
            active.get_project(project_id)
        except WorkspaceStoreError as error:
            raise _error(error) from error
        return JSONResponse(recipe_catalog())

    @router.post("/api/projects/{project_id}/cast-plans")
    async def create_cast_plan(
        project_id: str, request: Request, payload: dict[str, Any]
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            plan = CastPlan.from_json(payload)
            record = CastingService(active).create_plan(plan)
        except (ValueError, WorkspaceStoreError) as error:
            raise _error(error) from error
        return JSONResponse(
            {"asset_id": record.asset_id, "plan": dto_json(plan)}, status_code=201
        )

    @router.get("/api/projects/{project_id}/cast-plans/{asset_id}")
    async def get_cast_plan(project_id: str, asset_id: str, request: Request) -> JSONResponse:
        active = _active_store(request, store)
        try:
            plan, record = CastingService(active).load_plan(project_id, asset_id)
        except (ValueError, WorkspaceStoreError) as error:
            raise _error(error) from error
        return JSONResponse({"asset_id": record.asset_id, "plan": dto_json(plan)})

    @router.get("/api/projects/{project_id}/joint-scene-reference/cast-plans")
    async def joint_cast_plans(
        project_id: str,
        request: Request,
        *,
        scene_revision_id: str,
        shot_id: str,
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            plans = SceneReferenceService(active).list_cast_plans(
                project_id, scene_revision_id, shot_id
            )
        except WorkspaceStoreError as error:
            raise _error(error) from error
        return JSONResponse(plans)

    @router.post("/api/projects/{project_id}/joint-scene-reference-bundles")
    async def bind_joint_scene_reference(
        project_id: str, request: Request
    ) -> JSONResponse:
        active = _active_store(request, store)
        form = await request.form()
        scene_revision_id = form.get("scene_revision_id")
        shot_id = form.get("shot_id")
        cast_plan_sha256 = form.get("cast_plan_sha256")
        existing_asset_id = form.get("scene_reference_asset_id")
        upload = form.get("scene_reference")
        has_existing_asset = isinstance(existing_asset_id, str) and bool(existing_asset_id)
        if not all(isinstance(value, str) and value for value in (
            scene_revision_id, shot_id, cast_plan_sha256,
        )):
            raise HTTPException(
                status_code=422,
                detail="scene revision, shot, and cast plan are required",
            )
        if (upload is None or not getattr(upload, "filename", "")) and not has_existing_asset:
            raise HTTPException(
                status_code=422,
                detail="Upload a joint reference or choose an existing protected image",
            )
        if upload is not None and getattr(upload, "filename", "") and has_existing_asset:
            raise HTTPException(
                status_code=422,
                detail="Choose either an uploaded joint reference or an existing one",
            )
        source_frame: FrameRange | None = None
        start_text = form.get("source_frame_start")
        end_text = form.get("source_frame_end")
        if start_text is not None or end_text is not None:
            try:
                source_frame = FrameRange(int(start_text), int(end_text))
            except (TypeError, ValueError) as error:
                raise HTTPException(
                    status_code=422, detail="Optional source frame is invalid"
                ) from error
        staged_reference = None
        try:
            cast_plan_asset_id = SceneReferenceService(active).resolve_plan_asset_id(
                project_id,
                str(cast_plan_sha256),
                str(scene_revision_id),
                str(shot_id),
            )
            if has_existing_asset:
                scene_reference_asset_id = existing_asset_id
            else:
                filename = _joint_image_filename(upload)
                staged_reference = active.stage_asset(
                    project_id,
                    filename,
                    upload.file,
                    role="joint_scene_reference",
                    protected=True,
                )
                scene_reference_asset_id = staged_reference.asset_id
            service = SceneReferenceService(active)
            bundle = service.validate_and_bind(
                project_id,
                str(scene_revision_id),
                str(shot_id),
                cast_plan_asset_id,
                scene_reference_asset_id,
                source_frame,
            )
            bundle_asset_id = service.bundle_asset_by_binding(
                project_id, bundle.binding_sha256
            )
        except (WorkspaceStoreError, ValueError) as error:
            raise _error(error) from error
        finally:
            if upload is not None and getattr(upload, "filename", ""):
                await upload.close()
        return JSONResponse(
            _bundle_response(SceneReferenceService(active), project_id, bundle_asset_id),
            status_code=201,
        )

    @router.get("/api/projects/{project_id}/joint-scene-reference-bundles/{bundle_id}")
    async def get_joint_scene_reference(
        project_id: str, bundle_id: str, request: Request
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            service = SceneReferenceService(active)
            bundle_asset_id = service.bundle_asset_id(project_id, bundle_id)
            payload = _bundle_response(service, project_id, bundle_asset_id)
        except WorkspaceStoreError as error:
            raise _error(error) from error
        return JSONResponse(payload)

    @router.get(
        "/api/projects/{project_id}/joint-scene-reference-bundles/{bundle_id}/image"
    )
    def joint_scene_reference_image(
        project_id: str, bundle_id: str, request: Request
    ) -> Response:
        active = _active_store(request, store)
        try:
            service = SceneReferenceService(active)
            bundle_asset_id = service.bundle_asset_id(project_id, bundle_id)
            service.load_bundle(project_id, bundle_asset_id)
            image_asset_id = service.scene_reference_asset_id(
                project_id, bundle_asset_id
            )
            resolved = active.resolve_asset(image_asset_id)
            image = resolved.path.read_bytes()
        except (WorkspaceStoreError, OSError) as error:
            raise _error(error) from error
        return Response(image, media_type=resolved.record.media_type)

    @router.put(
        "/api/projects/{project_id}/joint-scene-reference-bundles/{bundle_id}/human-inspection"
    )
    async def review_joint_scene_reference(
        project_id: str, bundle_id: str, payload: HumanInspectionRequest,
        request: Request,
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            service = SceneReferenceService(active)
            bundle_asset_id = service.bundle_asset_id(project_id, bundle_id)
            service.set_human_inspection(
                project_id, bundle_asset_id, payload.state
            )
            result = _bundle_response(service, project_id, bundle_asset_id)
        except (WorkspaceStoreError, ValueError) as error:
            raise _error(error) from error
        return JSONResponse(result)

    @router.put(
        "/api/projects/{project_id}/joint-scene-reference-bundles/{bundle_id}/targets/{target_id}/rights"
    )
    async def review_target_rights(
        project_id: str, bundle_id: str, target_id: str,
        payload: TargetRightsRequest, request: Request,
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            service = SceneReferenceService(active)
            bundle_asset_id = service.bundle_asset_id(project_id, bundle_id)
            service.append_rights_record(
                project_id,
                bundle_asset_id,
                target_id,
                source_performer_authority=payload.source_performer_authority,
                replacement_likeness_consent=payload.replacement_likeness_consent,
                license_reference=payload.license_reference,
                reviewer_name=payload.reviewer_name,
                state=payload.state,
            )
            result = _bundle_response(service, project_id, bundle_asset_id)
        except (WorkspaceStoreError, ValueError) as error:
            raise _error(error) from error
        return JSONResponse(result)

    @router.post("/api/projects/{project_id}/joint-operations")
    async def resolve_joint_operation(
        project_id: str,
        request: Request,
        payload: JointOperationResolveRequest,
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            references = SceneReferenceService(active)
            bundle_asset_id = references.bundle_asset_id(project_id, payload.bundle_id)
            cast_plan_asset_id = references.resolve_plan_asset_id(
                project_id,
                payload.cast_plan_sha256,
                payload.scene_revision_id,
                payload.shot_id,
            )
            service = JointOperationService(active)
            operation = service.resolve(
                project_id,
                payload.scene_revision_id,
                payload.shot_id,
                cast_plan_asset_id,
                bundle_asset_id,
                payload.seed,
                rights_attested=payload.rights_attested,
            )
            result = _joint_operation_response(service, operation)
        except (WorkspaceStoreError, ValueError) as error:
            raise _joint_error(error) from error
        return JSONResponse(result, status_code=201)

    @router.get("/api/projects/{project_id}/joint-operations/{operation_id}")
    async def joint_operation_status(
        project_id: str, operation_id: str, request: Request
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            service = JointOperationService(active)
            operation = service.get(project_id, operation_id)
            result = _joint_operation_response(service, operation)
        except (WorkspaceStoreError, ValueError) as error:
            raise _joint_error(error) from error
        return JSONResponse(result)

    @router.post(
        "/api/projects/{project_id}/joint-operations/{operation_id}/authorize"
    )
    async def authorize_joint_operation(
        project_id: str,
        operation_id: str,
        request: Request,
        payload: JointAuthorizeRequest,
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            service = JointOperationService(active)
            # Local configuration is the submission boundary guard. It runs before
            # a durable attempt is inserted and never contacts the provider.
            JointSdkRunner(
                api_key=os.environ.get("COMFY_API_KEY"),
                base_url=os.environ.get("COMFY_BASE_URL"),
                asset_bridge=os.environ.get("COMFY_SDK_ASSET_BRIDGE"),
            )
            attempt, created = service.authorize(
                project_id,
                operation_id,
                payload.client_request_id,
                payload.backend_profile,
                consent=payload.consent,
            )
            operation = service.get(project_id, attempt.operation_id)
            result = _joint_operation_response(service, operation)
        except (WorkspaceStoreError, JointSdkConfigurationError, ValueError) as error:
            raise _joint_error(error) from error
        return JSONResponse(result, status_code=201 if created else 200)

    @router.get(
        "/api/projects/{project_id}/joint-operations/{operation_id}/target-qc"
    )
    def joint_target_qc_report(
        project_id: str, operation_id: str, request: Request
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            report = TargetQcService(active).report(project_id, operation_id)
        except (WorkspaceStoreError, TargetQcServiceError) as error:
            raise _joint_error(error) from error
        return JSONResponse(dto_json(report))

    @router.post(
        "/api/projects/{project_id}/joint-operations/{operation_id}/targets/{target_id}/qc"
    )
    def append_joint_target_qc(
        project_id: str, operation_id: str, target_id: str,
        payload: TargetQcRequest, request: Request,
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            output = active.get_joint_output_for_operation(project_id, operation_id)
            raw_record = {
                "record_id": "joint-qc-" + uuid.uuid4().hex,
                "project_id": project_id,
                "joint_operation_id": operation_id,
                "target_id": target_id,
                "criteria": [item.model_dump() for item in payload.criteria],
                "overall_verdict": (
                    "fail" if any(item.verdict == "fail" for item in payload.criteria)
                    else "needs_review" if any(item.verdict == "needs_review" for item in payload.criteria)
                    else "pass"
                ),
                "reviewer_name": payload.reviewer_name,
                "review_medium": payload.review_medium,
                "reviewed_at": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                "output_sha256": output.output_sha256,
            }
            raw_record["record_sha256"] = TargetQcRecord.content_sha256(raw_record)
            record = TargetQcRecord.from_json(raw_record)
            service = TargetQcService(active)
            service.append(project_id, operation_id, target_id, record)
            report = service.report(project_id, operation_id)
        except (WorkspaceStoreError, TargetQcServiceError, ValueError) as error:
            raise _joint_error(error) from error
        return JSONResponse(dto_json(report), status_code=201)

    @router.put(
        "/api/projects/{project_id}/joint-operations/{operation_id}/audio-evidence"
    )
    def set_joint_audio_evidence(
        project_id: str, operation_id: str,
        payload: JointAudioEvidenceRequest, request: Request,
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            evidence = JointAudioEvidence.from_json(payload.model_dump())
            TargetQcService(active).set_audio(project_id, operation_id, evidence)
            report = TargetQcService(active).report(project_id, operation_id)
        except (WorkspaceStoreError, TargetQcServiceError, ValueError) as error:
            raise _joint_error(error) from error
        return JSONResponse(dto_json(report))

    @router.post(
        "/api/projects/{project_id}/joint-operations/{operation_id}/provenance-pack"
    )
    def build_joint_provenance_pack(
        project_id: str, operation_id: str, request: Request
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            pack = build_multi_person_pack(active, project_id, operation_id)
        except (WorkspaceStoreError, ProvenancePackError, TargetQcServiceError, ValueError) as error:
            raise _provenance_error(error) from error
        return JSONResponse(dto_json(pack), status_code=201)

    @router.get(
        "/api/projects/{project_id}/joint-operations/{operation_id}/provenance-pack"
    )
    def get_joint_provenance_pack(
        project_id: str, operation_id: str, request: Request
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            record = active.get_joint_provenance_pack(project_id, operation_id)
            pack = MultiPersonProvenancePack.from_json(record.canonical_json)
        except (WorkspaceStoreError, ValueError) as error:
            raise _provenance_error(error) from error
        return JSONResponse(dto_json(pack))

    @router.get(
        "/api/projects/{project_id}/joint-operations/{operation_id}/provenance-pack/export"
    )
    def export_joint_provenance_pack(
        project_id: str, operation_id: str, request: Request
    ) -> Response:
        active = _active_store(request, store)
        try:
            record = active.get_joint_provenance_pack(project_id, operation_id)
        except WorkspaceStoreError as error:
            raise _provenance_error(error) from error
        return Response(
            record.canonical_json,
            media_type="application/json",
            headers={"X-OpenJutsu-Sha256": record.sha256},
        )

    @router.get("/api/projects/{project_id}/joint-operations/{operation_id}/source")
    def joint_operation_source(
        project_id: str, operation_id: str, request: Request
    ) -> FileResponse:
        active = _active_store(request, store)
        try:
            operation = active.get_joint_operation(project_id, operation_id)
            resolved = active.resolve_asset(operation.source_asset_id)
        except WorkspaceStoreError as error:
            raise _joint_error(error) from error
        return FileResponse(resolved.path, media_type=resolved.record.media_type)

    @router.get("/api/projects/{project_id}/joint-operations/{operation_id}/output")
    def joint_operation_output(
        project_id: str, operation_id: str, request: Request
    ) -> FileResponse:
        active = _active_store(request, store)
        try:
            output = active.get_joint_output_for_operation(project_id, operation_id)
            resolved = active.resolve_asset(output.output_asset_id)
        except WorkspaceStoreError as error:
            raise _joint_error(error) from error
        return FileResponse(resolved.path, media_type=resolved.record.media_type)

    @router.get("/api/projects/{project_id}/joint-recast/preflight")
    async def joint_recast_preflight(
        project_id: str,
        request: Request,
        *,
        cast_plan_asset_id: str,
        scene_reference_asset_id: str,
        source_asset_id: str,
        seed: int,
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            plan, _record = CastingService(active).load_plan(
                project_id, cast_plan_asset_id
            )
            preparation = JointRecastPreparation(active)
            prepared = preparation.prepare(
                plan,
                scene_reference_asset_id=scene_reference_asset_id,
                source_asset_id=source_asset_id,
                seed=seed,
            )
            graph = load_joint_recast_graph(JOINT_RECAST_GRAPH_PATH)
        except (ValueError, WorkspaceStoreError) as error:
            raise _error(error) from error
        return JSONResponse({
            "graph": graph.facts(),
            "preflight": prepared.public_json(),
            "offline_only": True,
            "provider_attempt_created": False,
        })

    @router.post("/api/projects/{project_id}/operations/resolve")
    async def resolve_operation(
        project_id: str, request: Request, payload: ResolveRequest
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            pin = RecipePin(
                payload.pin.recipe_id,
                payload.pin.version,
                payload.pin.raw_graph_sha256,
                payload.pin.profile_id,
                payload.pin.adapter_version,
                payload.pin.endpoint_fingerprint,
            )
            operation = RecipeService(active).resolve(
                project_id,
                payload.scene_revision_id,
                payload.shot_id,
                pin,
                payload.character_version,
                payload.seed,
                rights_attested=payload.rights_attested,
                word_timing=(WordTiming.from_json(payload.word_timing.model_dump())
                             if payload.word_timing is not None else None),
                cast_plan_asset_id=payload.cast_plan_asset_id,
            )
        except (ValueError, WorkspaceStoreError, RecipeResolutionError) as error:
            if isinstance(error, CastingNotQualifiedError):
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": "CASTING_NOT_QUALIFIED",
                        "message": CASTING_NOT_QUALIFIED_MESSAGE,
                    },
                ) from error
            raise _error(error) from error
        return JSONResponse(dto_json(operation), status_code=201)

    @router.post("/api/projects/{project_id}/recipe-operations")
    def resolve_recipe_operation(
        project_id: str, payload: RecipeOperationRequest, request: Request
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            active.get_project(project_id)
            manifest = next(
                (item for item in BUILTIN_MANIFESTS
                 if item.recipe_id == payload.recipe_id
                 and item.version == payload.recipe_version
                 and item.canonical_sha256 == payload.recipe_manifest_sha256),
                None,
            )
            if manifest is None or manifest.runtime.graph_sha256 is None:
                raise ValidationError("recipe manifest identity is unsupported for this desk")
            manifest_readiness = RecipeManifestService(active, readiness_by_role={
                RecipeRuntimeRole.LOCAL_COMFYUI: Readiness(
                    True,
                    "production_desk_dry_run",
                    "The deterministic CPU profile is ready; this desk does not contact a provider.",
                )
            }).validate(manifest)
            operation = RecipeService(active).resolve(
                project_id,
                payload.scene_revision_id,
                payload.shot_id,
                OFFLINE_PIN,
                payload.character_version,
                payload.seed,
                rights_attested=payload.rights_attested,
                typed_recipe=manifest,
            )
            if manifest.runtime.graph_sha256 != operation.pin.raw_graph_sha256:
                raise ValidationError("recipe graph hash does not match the pinned operation")
            execution_readiness = CPUManagedAdapter(active).preflight(operation)
            queue = public_queue_json(QueueService(active).list(project_id))
        except (ValueError, WorkspaceStoreError, RecipeResolutionError) as error:
            raise _error(error) from error
        return JSONResponse({
            "operation": dto_json(operation),
            "recipe": manifest.as_dict(),
            "job_kind": "one_person_dry_run",
            "runtime_mode": "dry_run",
            "readiness": dto_json(execution_readiness),
            "manifest_readiness": dto_json(manifest_readiness),
            "missing_dependency": None if execution_readiness.ready else execution_readiness.detail,
            "estimate_basis": manifest.cost.basis,
            "estimate_uncertainty": manifest.cost.uncertainty,
            "queue": queue,
            "provider_attempt_created": False,
        }, status_code=201)

    @router.post("/api/projects/{project_id}/replay-import")
    async def replay_import(project_id: str, request: Request) -> JSONResponse:
        active = _active_store(request, store)
        form = await request.form()
        items = form.multi_items()
        if (len(items) != 2 or [name for name, _value in items].count("file") != 1
                or [name for name, _value in items].count("receipt") != 1):
            raise HTTPException(status_code=422, detail="Exactly one file and one receipt part are required.")
        values = {name: value for name, value in items}
        upload = values.get("file")
        receipt_text = values.get("receipt")
        if (not callable(getattr(upload, "read", None)) or not getattr(upload, "filename", "")
                or not isinstance(receipt_text, str)):
            raise HTTPException(status_code=422, detail="Replay file and strict UTF-8 receipt are required.")
        try:
            receipt = ReplayReceipt.from_json(receipt_text)
            take = TakeService(active).import_replay(project_id, receipt, upload.file)
        except (WorkspaceStoreError, ValueError, UnicodeError, subprocess.SubprocessError) as error:
            raise _error(error) from error
        finally:
            await upload.close()
        return JSONResponse(dto_json(take), status_code=201)

    @router.post("/api/projects/{project_id}/unqualified-import")
    async def unqualified_import(project_id: str, request: Request) -> JSONResponse:
        active = _active_store(request, store)
        form = await request.form()
        items = form.multi_items()
        names = [name for name, _value in items]
        if len(items) != 2 or names.count("file") != 1 or names.count("shot_id") != 1:
            raise HTTPException(status_code=422, detail="Exactly one file and one shot_id part are required; historical metadata is forbidden.")
        values = {name: value for name, value in items}
        upload = values.get("file")
        shot_id = values.get("shot_id")
        if (not callable(getattr(upload, "read", None)) or not getattr(upload, "filename", "")
                or not isinstance(shot_id, str) or not shot_id):
            raise HTTPException(status_code=422, detail="Binary file and strict UTF-8 shot_id are required.")
        try:
            take = TakeService(active).import_unqualified(
                project_id, shot_id, None, upload.file
            )
        except (WorkspaceStoreError, ValueError, UnicodeError) as error:
            raise _error(error) from error
        finally:
            await upload.close()
        return JSONResponse(dto_json(take), status_code=201)

    @router.get("/api/projects/{project_id}/scene-revisions/{scene_revision_id}/takes")
    def list_attached_takes(
        project_id: str, scene_revision_id: str, shot_id: str, request: Request
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            takes = active.list_attached_takes(project_id, scene_revision_id, shot_id)
        except WorkspaceStoreError as error:
            raise _error(error) from error
        return JSONResponse([dto_json(take) for take in takes])

    @router.get("/api/projects/{project_id}/scene-revisions/{scene_revision_id}/timeline")
    def scene_timeline(
        project_id: str, scene_revision_id: str, request: Request
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            snapshot = TimelineService(active).snapshot(project_id, scene_revision_id)
        except WorkspaceStoreError as error:
            raise _error(error) from error
        return JSONResponse(dto_json(snapshot))

    @router.get(
        "/api/projects/{project_id}/scene-revisions/{scene_revision_id}/timeline/provenance"
    )
    def scene_timeline_provenance(
        project_id: str, scene_revision_id: str, request: Request
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            snapshot = TimelineService(active).provenance_snapshot(
                project_id, scene_revision_id
            )
        except WorkspaceStoreError as error:
            raise _error(error) from error
        return JSONResponse(dto_json(snapshot))

    @router.get("/api/projects/{project_id}/takes/unqualified")
    def list_unqualified_takes(project_id: str, request: Request) -> JSONResponse:
        active = _active_store(request, store)
        try:
            takes = active.list_unqualified_takes(project_id)
        except WorkspaceStoreError as error:
            raise _error(error) from error
        return JSONResponse([dto_json(take) for take in takes])

    @router.get("/api/projects/{project_id}/takes/{take_id}/comparison")
    def comparison_video(project_id: str, take_id: str, request: Request) -> Response:
        active = _active_store(request, store)
        try:
            take = active.get_take(project_id, take_id)
            scene = active.get_scene_revision(project_id, str(take.scene_revision_id))
            source = active.resolve_asset(scene.source.asset_id)
            output = active.resolve_asset(take.output.asset_id)
            shot = next((item for item in scene.shots if item.id == take.shot_id), None)
            window = _comparison_window(active, take)
            if shot is None or window.source_range != shot.source_range:
                raise ValidationError("typed comparison window does not match the scene shot")
            if window.source_timebase != scene.source.timebase:
                raise ValidationError("typed comparison source timebase does not match the scene")
            authority_operation = (
                active.get_operation(take.project_id, take.operation_id)
                if take.operation_id is not None else None
            )
            authority_pin = authority_operation.pin if authority_operation is not None else None
            TakeService._validated_current_cpu_window(
                active, shot, window, pin=authority_pin
            )
            if take.output.frame_count != window.expected_decoder_frames:
                raise ValidationError("typed comparison output decoder count mismatch")
            if take.output.timebase != window.render_timebase:
                raise ValidationError("typed comparison output timebase mismatch")
            start, end, keep_start, keep_end, rate = _comparison_geometry(window)
            filter_complex = (
                native_camera_comparison_filter(authority_operation, rate)
                if authority_operation is not None and authority_pin == NATIVE_CAMERA_PIN
                else (
                    f"[0:v]trim=start_frame={start}:end_frame={end},setpts=PTS-STARTPTS,"
                    f"fps={rate}[source];"
                    f"[1:v]trim=start_frame={keep_start}:end_frame={keep_end},"
                    f"setpts=PTS-STARTPTS,fps={rate}[candidate];"
                    f"[source][candidate]hstack[v]"
                )
            )
            with tempfile.TemporaryDirectory(prefix="comparison-") as temporary_directory:
                comparison_path = Path(temporary_directory) / "comparison.mp4"
                ffmpeg_tool = shutil.which(ffmpeg)
                if ffmpeg_tool is None:
                    raise ValidationError("local comparison executable is unavailable")
                video = subprocess.run(
                    [ffmpeg_tool, "-nostdin", "-loglevel", "error", "-i", str(source.path),
                     "-i", str(output.path), "-filter_complex",
                     filter_complex,
                     "-map", "[v]", "-frames:v", str(end - start), "-c:v", "libx264",
                     "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-y", str(comparison_path)],
                    check=True, capture_output=True, timeout=30, env={},
                )
                video_bytes = comparison_path.read_bytes()
        except (WorkspaceStoreError, ValueError, subprocess.SubprocessError, OSError) as error:
            raise _error(error) from error
        return Response(video_bytes, media_type="video/mp4")

    @router.post("/takes/{take_id}/reviews")
    def review_take(take_id: str, payload: ReviewRequest, request: Request) -> JSONResponse:
        try:
            record = TakeService(_active_store(request, store)).review(
                take_id, ReviewVerdict(payload.verdict), payload.note
            )
        except (WorkspaceStoreError, ValueError) as error:
            raise _error(error) from error
        return JSONResponse(dto_json(record), status_code=201)

    @router.put("/api/projects/{project_id}/scene-revisions/{scene_revision_id}/shots/{shot_id}/selection")
    def select_take(
        project_id: str, scene_revision_id: str, shot_id: str,
        payload: SelectionRequest,
        request: Request,
    ) -> JSONResponse:
        try:
            record = TakeService(_active_store(request, store)).select(
                project_id, scene_revision_id, shot_id, payload.take_id,
                payload.expected_revision,
            )
        except (WorkspaceStoreError, ValueError) as error:
            error_value = _error(error)
            if isinstance(error, AttemptConflictError):
                error_value.status_code = 409
                error_value.detail = "SELECTION_REVISION_CONFLICT"
            raise error_value from error
        return JSONResponse(dto_json(record))

    @router.post("/api/projects/{project_id}/edit-revisions")
    def create_edit_revision(
        project_id: str, payload: EditRevisionRequest, request: Request
    ) -> JSONResponse:
        active = _active_store(request, store)
        try:
            scene = active.get_scene_revision(project_id, payload.scene_revision_id)
            if payload.timebase is not None:
                requested_timebase = Timebase(payload.timebase.num, payload.timebase.den)
                if requested_timebase != scene.source.timebase:
                    raise ValidationError("edit timebase must match the frozen scene source")
            items = tuple(
                EditItem(
                    item.shot_id, item.take_id,
                    FrameRange(item.source_range.start, item.source_range.end),
                    None if item.decoder_keep is None else FrameRange(
                        item.decoder_keep.start, item.decoder_keep.end),
                    FrameRange(item.timeline_range.start, item.timeline_range.end),
                ) for item in payload.items
            )
            revision = EditService(active).create_revision(
                project_id, payload.scene_revision_id, items, AudioPolicy(payload.audio)
            )
        except (WorkspaceStoreError, ValueError) as error:
            raise _error(error) from error
        return JSONResponse(dto_json(revision), status_code=201)

    @router.post("/edit-revisions/{revision_id}/exports")
    def export_edit_revision(revision_id: str, request: Request) -> JSONResponse:
        active = _active_store(request, store)
        try:
            exported = EditService(active).export_revision(revision_id)
        except (WorkspaceStoreError, ValueError, subprocess.SubprocessError, OSError) as error:
            raise _error(error) from error
        return JSONResponse(dto_json(exported), status_code=200)

    @router.get("/exports/{export_id}")
    def get_export(export_id: str, request: Request) -> JSONResponse:
        active = _active_store(request, store)
        try:
            revision = active.get_edit_revision_by_id(
                active._export_revision_id(export_id)
            )
            exported = active.get_export(revision.project_id, export_id)
        except WorkspaceStoreError as error:
            raise _error(error) from error
        return JSONResponse(dto_json(exported))

    @router.get("/exports/{export_id}/artifact")
    def export_artifact(export_id: str, request: Request) -> Response:
        active = _active_store(request, store)
        try:
            revision = active.get_edit_revision_by_id(
                active._export_revision_id(export_id)
            )
            exported = active.get_export(revision.project_id, export_id)
            if exported.state != "completed" or exported.asset_id is None:
                raise ValidationError("export artifact is unavailable")
            content = active.resolve_asset(exported.asset_id).path.read_bytes()
        except (WorkspaceStoreError, OSError) as error:
            raise _error(error) from error
        return Response(
            content, media_type="video/mp4",
            headers={"Content-Disposition": 'attachment; filename="managed-edit-export.mp4"'},
        )

    return router
