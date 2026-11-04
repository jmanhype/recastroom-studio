# SPDX-License-Identifier: MIT
"""Truthful local camera-viewport transforms for the SA-M4 walking skeleton."""
from __future__ import annotations

from fractions import Fraction
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, model_validator

from .m1_types import (
    AttemptEvent,
    AttemptState,
    ExecutionMode,
    Fence,
    FrameRange,
    OutputEvidence,
    RecipePin,
    ResolvedOperation,
    Timebase,
    WindowMap,
    dto_json,
)
from .scene_service import SceneService
from .take_service import TakeService
from .workspace_store import WorkspaceStore


class NativeCameraError(ValueError):
    """A camera request failed closed before local execution."""


class NativeCameraExecutionError(RuntimeError):
    """Real local media execution failed; diagnostics are not public."""


NATIVE_CAMERA_ALLOWLIST_VERSION = "sa-m4-native-camera-viewport-v1"
NATIVE_CAMERA_ENDPOINT_FINGERPRINT = hashlib.sha256(
    NATIVE_CAMERA_ALLOWLIST_VERSION.encode("utf-8")
).hexdigest()
NATIVE_CAMERA_PIN = RecipePin(
    "native-camera-viewport",
    "sa-m4-v1",
    NATIVE_CAMERA_ENDPOINT_FINGERPRINT,
    "camera-viewport",
    "local-ffmpeg-v1",
    NATIVE_CAMERA_ENDPOINT_FINGERPRINT,
)
NATIVE_CAMERA_LABELS = (
    "native_camera_transform",
    "local_ffmpeg",
    "is_3d=false",
    "NOT 3D novel-view",
)
_HASH = r"^[0-9a-f]{64}$"
_MAX_DIMENSION = 4096


class TimebaseFacts(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    num: StrictInt = Field(ge=1)
    den: StrictInt = Field(ge=1)


class CameraSourceFacts(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    project_id: StrictStr = Field(min_length=1, max_length=128)
    asset_id: StrictStr = Field(min_length=1, max_length=128)
    sha256: StrictStr = Field(pattern=_HASH)
    media_type: StrictStr = Field(min_length=1, max_length=128)
    width: StrictInt = Field(gt=0, le=_MAX_DIMENSION)
    height: StrictInt = Field(gt=0, le=_MAX_DIMENSION)
    frame_count: StrictInt = Field(gt=0)
    timebase: TimebaseFacts
    cfr: StrictBool
    has_audio: StrictBool
    labels: tuple[StrictStr, ...] = Field(default_factory=lambda: NATIVE_CAMERA_LABELS)


class CameraViewport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    x: StrictInt = Field(ge=0, le=_MAX_DIMENSION)
    y: StrictInt = Field(ge=0, le=_MAX_DIMENSION)
    width: StrictInt = Field(gt=0, le=_MAX_DIMENSION)
    height: StrictInt = Field(gt=0, le=_MAX_DIMENSION)
    output_width: StrictInt = Field(gt=0, le=_MAX_DIMENSION)
    output_height: StrictInt = Field(gt=0, le=_MAX_DIMENSION)

    @model_validator(mode="after")
    def _even_bounded_geometry(self) -> "CameraViewport":
        for name in ("width", "height", "output_width", "output_height"):
            if getattr(self, name) % 2:
                raise ValueError(f"{name} must be an even integer")
        return self

    def validate_source(self, facts: CameraSourceFacts) -> None:
        if not isinstance(facts, CameraSourceFacts):
            raise NativeCameraError("measured camera source facts are required")
        if self.x + self.width > facts.width or self.y + self.height > facts.height:
            raise NativeCameraError("camera viewport is outside the measured source")


class NativeCameraRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    source_asset_id: StrictStr = Field(min_length=1, max_length=128)
    source_sha256: StrictStr = Field(pattern=_HASH)
    scene_revision_id: StrictStr = Field(min_length=1, max_length=128)
    shot_id: StrictStr = Field(min_length=1, max_length=128)
    viewport: CameraViewport
    client_request_id: StrictStr = Field(min_length=1, max_length=128)
    rights_attested: StrictBool


class NativeCameraPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    source_asset_id: StrictStr = Field(min_length=1, max_length=128)
    source_sha256: StrictStr = Field(pattern=_HASH)
    scene_revision_id: StrictStr = Field(min_length=1, max_length=128)
    shot_id: StrictStr = Field(min_length=1, max_length=128)
    viewport: CameraViewport
    rights_attested: StrictBool


def _tool(value: object, expected: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise NativeCameraError(f"{expected} executable is invalid")
    path = Path(value)
    if path.name != expected or ".." in path.parts:
        raise NativeCameraError(f"{expected} executable is invalid")
    resolved = shutil.which(value)
    if resolved is None:
        raise NativeCameraError(f"{expected} executable is unavailable")
    return resolved


def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, check=True, capture_output=True, text=True, timeout=30, env={})


def _streams(tool: str, path: Path, entries: str, *, count_frames: bool = False) -> dict[str, Any]:
    command = [tool, "-v", "error"]
    if count_frames:
        command.extend(["-count_frames", "-select_streams", "v:0"])
    command.extend(["-show_entries", entries, "-of", "json", str(path)])
    try:
        return json.loads(_run(command).stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as error:
        raise NativeCameraExecutionError("media measurement failed") from error


def _source_facts(
    store: WorkspaceStore, project_id: str, scene_revision_id: str, shot_id: str, ffprobe: str
) -> tuple[CameraSourceFacts, Any, Any]:
    scene = store.get_scene_revision(project_id, scene_revision_id)
    shot = next((item for item in scene.shots if item.id == shot_id), None)
    if shot is None or shot.kind != "render":
        raise NativeCameraError("camera transform requires a frozen render shot")
    resolved = store.resolve_asset(scene.source.asset_id)
    source = resolved.record
    if source.project_id != project_id or source.role != "source" or not source.protected:
        raise NativeCameraError("protected source ownership or scope mismatch")
    timing = SceneService(store, ffprobe=ffprobe).probe_source(source.asset_id)
    payload = _streams(ffprobe, resolved.path, "stream=codec_type,width,height")
    try:
        video = next(item for item in payload["streams"] if item.get("codec_type") == "video")
        width, height = int(video["width"]), int(video["height"])
    except (StopIteration, KeyError, TypeError, ValueError) as error:
        raise NativeCameraExecutionError("source geometry measurement failed") from error
    if timing.frame_count != scene.source.frame_count or timing.timebase != scene.source.timebase:
        raise NativeCameraError("measured source bytes disagree with the frozen scene")
    facts = CameraSourceFacts(
        project_id=project_id,
        asset_id=source.asset_id,
        sha256=source.sha256,
        media_type=source.media_type,
        width=width,
        height=height,
        frame_count=timing.frame_count,
        timebase=TimebaseFacts(num=timing.timebase.num, den=timing.timebase.den),
        cfr=timing.cfr,
        has_audio=timing.has_audio,
    )
    return facts, scene, shot


def _transform_filter(viewport: CameraViewport) -> str:
    return (
        f"crop=w={viewport.width}:h={viewport.height}:"
        f"x={viewport.x}:y={viewport.y},"
        f"scale=w={viewport.output_width}:h={viewport.output_height},"
        "setpts=PTS-STARTPTS"
    )


class NativeCameraService:
    """Measure, preview, and resolve only bounded integer camera viewports."""

    def __init__(self, store: WorkspaceStore, *, ffprobe: str = "ffprobe") -> None:
        if not isinstance(store, WorkspaceStore):
            raise NativeCameraError("active WorkspaceStore required")
        self._store = store
        self._ffprobe = _tool(ffprobe, "ffprobe")

    def inspect(self, project_id: str, scene_revision_id: str, shot_id: str) -> CameraSourceFacts:
        facts, _scene, _shot = _source_facts(
            self._store, project_id, scene_revision_id, shot_id, self._ffprobe
        )
        return facts

    def _validated(
        self,
        project_id: str,
        scene_revision_id: str,
        shot_id: str,
        request: NativeCameraRequest | NativeCameraPreviewRequest,
    ) -> tuple[CameraSourceFacts, Any, Any]:
        if request.rights_attested is not True:
            raise NativeCameraError("camera rights attestation must be explicitly true")
        if (request.scene_revision_id, request.shot_id) != (scene_revision_id, shot_id):
            raise NativeCameraError("camera request scene scope mismatch")
        facts, scene, shot = _source_facts(
            self._store, project_id, scene_revision_id, shot_id, self._ffprobe
        )
        source = self._store.resolve_asset(request.source_asset_id).record
        if (
            source.project_id != project_id
            or source.role != "source"
            or not source.protected
            or scene.source.asset_id != source.asset_id
            or source.sha256 != scene.source.sha256
            or request.source_sha256 != source.sha256
        ):
            raise NativeCameraError("protected camera source ownership, scope, or hash mismatch")
        try:
            request.viewport.validate_source(facts)
        except NativeCameraError as error:
            raise NativeCameraError("camera viewport geometry is invalid for this source") from error
        return facts, scene, shot

    def preview(
        self,
        project_id: str,
        scene_revision_id: str,
        shot_id: str,
        request: NativeCameraPreviewRequest,
        *,
        ffmpeg: str = "ffmpeg",
    ) -> bytes:
        facts, _scene, shot = self._validated(
            project_id, scene_revision_id, shot_id, request
        )
        ffmpeg_path = _tool(ffmpeg, "ffmpeg")
        with tempfile.TemporaryDirectory(prefix="native-camera-preview-") as temporary:
            destination = Path(temporary) / "camera-preview.mp4"
            selection = (
                f"select='between(n\\,{shot.source_range.start}\\,"
                f"{shot.source_range.end - 1})'"
            )
            command = [
                ffmpeg_path,
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(self._store.resolve_asset(facts.asset_id).path),
                "-vf",
                f"{selection},{_transform_filter(request.viewport)}",
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-frames:v",
                str(shot.source_range.end - shot.source_range.start),
                "-fps_mode",
                "passthrough",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "copy",
                "-movflags",
                "+faststart",
                destination,
            ]
            try:
                _run(command)
                measured = _streams(
                    self._ffprobe,
                    destination,
                    "stream=codec_type,width,height,nb_read_frames",
                    count_frames=True,
                )
                video = next(
                    item for item in measured["streams"] if item.get("codec_type") == "video"
                )
                content = destination.read_bytes()
            except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError) as error:
                raise NativeCameraExecutionError("camera preview failed") from error
            if (
                not content
                or int(video["width"]) != request.viewport.output_width
                or int(video["height"]) != request.viewport.output_height
                or int(video["nb_read_frames"]) != shot.source_range.end - shot.source_range.start
            ):
                raise NativeCameraExecutionError("camera preview did not qualify")
            return content

    def resolve(
        self,
        project_id: str,
        scene_revision_id: str,
        shot_id: str,
        request: NativeCameraRequest,
    ) -> ResolvedOperation:
        facts, scene, shot = self._validated(project_id, scene_revision_id, shot_id, request)
        count = shot.source_range.end - shot.source_range.start
        window = WindowMap(
            shot.source_range,
            scene.source.timebase,
            FrameRange(0, count),
            scene.source.timebase,
            0,
            0,
            count,
            FrameRange(0, count),
            shot.source_range,
            scene.source.timebase,
            f"qual-{NATIVE_CAMERA_ALLOWLIST_VERSION}-{shot.id}",
        )
        payload = {
            "schema_version": 1,
            "kind": "native_camera_transform",
            "public": {
                "operation_kind": "native_camera_transform",
                "runtime": "local_ffmpeg",
                "is_3d": False,
                "novel_view_notice": "NOT 3D novel-view",
                "labels": list(NATIVE_CAMERA_LABELS),
            },
            "allowlist_version": NATIVE_CAMERA_ALLOWLIST_VERSION,
            "source": {
                "asset_id": facts.asset_id,
                "sha256": facts.sha256,
                "width": facts.width,
                "height": facts.height,
                "frame_count": facts.frame_count,
                "timebase": dto_json(scene.source.timebase),
                "has_audio": facts.has_audio,
            },
            "scene": {
                "scene_revision_id": scene.id,
                "shot_id": shot.id,
                "source_range": dto_json(shot.source_range),
            },
            "viewport": request.viewport.model_dump(mode="json"),
            "audio_policy": "source_stream_copy_if_present",
            "rights_attested": True,
            "spend": "none",
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        operation = ResolvedOperation(
            "native-camera-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24],
            project_id,
            scene.id,
            shot.id,
            window,
            NATIVE_CAMERA_PIN,
            ("native-camera", 1),
            0,
            canonical,
            hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
            "native-camera-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:20],
        )
        return self._store.save_operation(operation)


def _operation_manifest(operation: ResolvedOperation) -> dict[str, Any]:
    try:
        value = json.loads(operation.canonical_json)
    except json.JSONDecodeError as error:
        raise NativeCameraError("camera operation manifest is malformed") from error
    expected_hash = hashlib.sha256(operation.canonical_json.encode("utf-8")).hexdigest()
    if (
        value.get("kind") != "native_camera_transform"
        or value.get("public") != {
            "operation_kind": "native_camera_transform",
            "runtime": "local_ffmpeg",
            "is_3d": False,
            "novel_view_notice": "NOT 3D novel-view",
            "labels": list(NATIVE_CAMERA_LABELS),
        }
        or operation.pin != NATIVE_CAMERA_PIN
        or operation.fingerprint != expected_hash
    ):
        raise NativeCameraError("camera operation does not match the fixed allowlist")
    return value


class NativeCameraAdapter:
    """Execute one bounded transform under a durable local worker fence."""

    def __init__(self, store: WorkspaceStore, *, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe") -> None:
        if not isinstance(store, WorkspaceStore):
            raise NativeCameraError("active WorkspaceStore required")
        self._store = store
        self._ffmpeg = _tool(ffmpeg, "ffmpeg")
        self._ffprobe = _tool(ffprobe, "ffprobe")
        self.last_measurement: dict[str, object] | None = None
        self.last_receipt: dict[str, object] | None = None

    def preflight(self, operation: ResolvedOperation) -> None:
        if self._store.get_operation(operation.project_id, operation.id) != operation:
            raise NativeCameraError("camera operation changed after resolution")
        manifest = _operation_manifest(operation)
        facts, scene, shot = _source_facts(
            self._store,
            operation.project_id,
            operation.scene_revision_id,
            operation.shot_id,
            self._ffprobe,
        )
        viewport = CameraViewport.model_validate(manifest["viewport"])
        if (
            manifest["scene"]["scene_revision_id"] != scene.id
            or manifest["scene"]["shot_id"] != shot.id
            or manifest["source"]["asset_id"] != facts.asset_id
            or manifest["source"]["sha256"] != facts.sha256
            or manifest["source"]["width"] != facts.width
            or manifest["source"]["height"] != facts.height
        ):
            raise NativeCameraError("camera operation source scope or geometry drifted")
        viewport.validate_source(facts)

    def _render(
        self, source: Path, destination: Path, operation: ResolvedOperation, viewport: CameraViewport
    ) -> None:
        start = operation.window.source_range.start
        end = operation.window.source_range.end
        selection = f"select='between(n\\,{start}\\,{end - 1})'"
        command = [
            self._ffmpeg,
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(source),
            "-vf",
            f"{selection},{_transform_filter(viewport)}",
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-fps_mode",
            "passthrough",
            "-c:v",
            "ffv1",
            "-level",
            "3",
            "-g",
            "1",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "copy",
            "-f",
            "nut",
            destination,
        ]
        try:
            _run(command)
        except (OSError, subprocess.SubprocessError) as error:
            raise NativeCameraExecutionError("local camera transform failed") from error

    def _measure(self, path: Path, operation: ResolvedOperation, asset_id: str) -> OutputEvidence:
        manifest = _operation_manifest(operation)
        viewport = CameraViewport.model_validate(manifest["viewport"])
        payload = _streams(
            self._ffprobe,
            path,
            "stream=codec_type,width,height,nb_read_frames,time_base:frame=pts,duration",
            count_frames=True,
        )
        try:
            video = next(item for item in payload["streams"] if item.get("codec_type") == "video")
            frames = payload.get("frames", [])
            count = int(video["nb_read_frames"])
            ticks = Fraction(str(video["time_base"]))
            period = int(frames[0]["duration"]) * ticks
            streams = _streams(self._ffprobe, path, "stream=codec_type")["streams"]
            audio_count = sum(item.get("codec_type") == "audio" for item in streams)
        except (StopIteration, KeyError, TypeError, ValueError, ZeroDivisionError) as error:
            raise NativeCameraExecutionError("camera output measurement failed") from error
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if (
            len(frames) != count
            or count != operation.window.expected_decoder_frames
            or int(video["width"]) != viewport.output_width
            or int(video["height"]) != viewport.output_height
            or digest != self._store.resolve_asset(asset_id).record.sha256
            or bool(manifest["source"]["has_audio"]) != bool(audio_count)
        ):
            raise NativeCameraExecutionError("camera output did not qualify")
        self.last_measurement = {
            "schema_version": 1,
            "sha256": digest,
            "frame_count": count,
            "timebase": dto_json(Timebase(period.numerator, period.denominator)),
            "width": viewport.output_width,
            "height": viewport.output_height,
            "audio_streams": audio_count,
            "audio_policy": "source_stream_copy" if audio_count else "no_audio_track",
        }
        self.last_receipt = {
            "schema_version": 1,
            "operation_kind": "native_camera_transform",
            "runtime": "local_ffmpeg",
            "is_3d": False,
            "novel_view_notice": "NOT 3D novel-view",
            "labels": list(NATIVE_CAMERA_LABELS),
            "spend": "none",
        }
        return OutputEvidence(asset_id, digest, count, Timebase(period.numerator, period.denominator), None)

    def execute_claimed(
        self, operation: ResolvedOperation, attempt: Any, fence: Fence
    ) -> OutputEvidence:
        self.preflight(operation)
        if (
            attempt.operation_id != operation.id
            or attempt.mode is not ExecutionMode.DRY_RUN
            or attempt.state is not AttemptState.PREPARED
            or fence.attempt_id != attempt.id
        ):
            raise NativeCameraError("camera worker fence does not match the prepared attempt")
        manifest = _operation_manifest(operation)
        viewport = CameraViewport.model_validate(manifest["viewport"])
        source = self._store.resolve_asset(str(manifest["source"]["asset_id"]))
        try:
            with tempfile.TemporaryDirectory(prefix="native-camera-", dir=self._store.root) as temporary:
                output_path = Path(temporary) / "native-camera.nut"
                self._render(source.path, output_path, operation, viewport)
                with output_path.open(mode="rb") as content:
                    staged = self._store.stage_asset(
                        operation.project_id,
                        "native-camera.nut",
                        content,
                        role="attempt_output",
                        protected=True,
                    )
                evidence = self._measure(output_path, operation, staged.asset_id)
            with self._store._transaction() as db:
                self._store._fenced(db, fence, AttemptState.PREPARED)
                self._store._event(db, attempt.id, "output", json.loads(evidence.to_json()))
                self._store._event(db, attempt.id, "native_camera_measurement", self.last_measurement)
                self._store._event(db, attempt.id, "native_camera_receipt", self.last_receipt)
            TakeService(self._store).register_output(attempt.id, evidence)
            return evidence
        except Exception:
            self._store.transition_attempt(
                fence,
                AttemptState.PREPARED,
                AttemptEvent("failed", "{}"),
            )
            raise NativeCameraExecutionError("camera output did not qualify")

    def execute(self, operation: ResolvedOperation) -> OutputEvidence:
        self.preflight(operation)
        candidates = [
            item
            for item in self._store.list_attempts(operation.project_id)
            if item.operation_id == operation.id
            and item.mode is ExecutionMode.DRY_RUN
            and item.state is AttemptState.PREPARED
        ]
        if len(candidates) != 1:
            raise NativeCameraError("exactly one prepared camera attempt is required")
        with self._store.worker_lock("native-camera-ffmpeg-worker") as epoch:
            fence = self._store.claim_attempt("native-camera-ffmpeg-worker")
            if fence is None or fence.attempt_id != candidates[0].id or fence.epoch != epoch:
                raise NativeCameraError("camera worker could not claim the exact attempt")
            return self.execute_claimed(operation, candidates[0], fence)


def native_camera_comparison_filter(operation: ResolvedOperation, rate: str) -> str:
    """Build the only comparison projection supported for native camera takes."""
    manifest = _operation_manifest(operation)
    viewport = CameraViewport.model_validate(manifest["viewport"])
    start = operation.window.source_range.start
    end = operation.window.source_range.end
    keep_start = operation.window.decoder_keep.start
    keep_end = operation.window.decoder_keep.end
    return (
        f"[0:v]trim=start_frame={start}:end_frame={end},"
        f"crop=w={viewport.width}:h={viewport.height}:x={viewport.x}:y={viewport.y},"
        f"scale=w={viewport.output_width}:h={viewport.output_height},"
        f"setpts=PTS-STARTPTS,fps={rate}[source];"
        f"[1:v]trim=start_frame={keep_start}:end_frame={keep_end},"
        f"scale=w={viewport.output_width}:h={viewport.output_height},"
        f"setpts=PTS-STARTPTS,fps={rate}[candidate];[source][candidate]hstack[v]"
    )
