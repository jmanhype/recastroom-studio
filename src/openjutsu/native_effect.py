# SPDX-License-Identifier: MIT
"""Typed, local-only whole-frame effects for the SA-M3 walking skeleton."""
from __future__ import annotations

from enum import Enum
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr

from .m1_types import (AttemptEvent, AttemptState, ExecutionMode, Fence, FrameRange, OutputEvidence,
                       RecipePin, ResolvedOperation, Timebase, WindowMap, dto_json)
from .recipe_manifest import RecipeManifest
from .scene_service import SceneService
from .take_service import TakeService
from .workspace_store import WorkspaceStore


class NativeEffectError(ValueError):
    """A native-effect request failed closed before local execution."""


class NativeEffectExecutionError(RuntimeError):
    """Real local media execution failed; no diagnostic text is public."""


class NativeEffectPreset(str, Enum):
    WARM_FILM = "warm_film"; COOL_NOIR = "cool_noir"


NATIVE_ALLOWLIST_VERSION = "sa-m3-whole-frame-v1"
_FIXED_FILTERS = {
    NativeEffectPreset.WARM_FILM: "eq=contrast=1.04:saturation=1.08,hue=h=8:s=1.05",
    NativeEffectPreset.COOL_NOIR: "eq=contrast=1.10:saturation=0.92,hue=h=-8:s=1.02",
}
NATIVE_ENDPOINT_FINGERPRINT = hashlib.sha256(json.dumps(
    {item.value: _FIXED_FILTERS[item] for item in NativeEffectPreset},
    sort_keys=True, separators=(",", ":"),
).encode("utf-8")).hexdigest()
NATIVE_PIN = RecipePin(
    "native-whole-frame", "sa-m3-v1", NATIVE_ENDPOINT_FINGERPRINT,
    "whole-frame", "local-ffmpeg-v1", NATIVE_ENDPOINT_FINGERPRINT,
)


def _manifest() -> RecipeManifest:
    payload = {
        "schema_version": 1, "recipe_id": NATIVE_PIN.recipe_id,
        "version": NATIVE_PIN.version, "category": "production",
        "name": "Native Whole-Frame Look", "summary": "One safe local whole-frame look take.",
        "description": "Apply a fixed whole-frame look to a protected shot, measure the result, and register one durable take.",
        "model_label": "Local FFmpeg", "action": "Run effect",
        "badges": ["Whole frame", "Local bytes", "Manual review"],
        "input_contract": {"source_media_types": ["video/mp4"], "reference_count": 0,
                           "requires_rights_attestation": True},
        "runtime": {"role": "dry_run", "graph_sha256": None,
                    "readiness_check": "dry_run", "concurrency_policy": "single_flight"},
        "models": [],
        "cost": {"state": "local_no_provider_charge",
                 "basis": "A local executable transforms protected bytes; no external account is used.",
                 "uncertainty": "Local duration varies; no monetary amount is estimated."},
        "review": {"required": True, "criteria": ["Source rights", "Manual keeper review"]},
        "canonical_sha256": "0" * 64,
    }
    value = dict(payload)
    value["canonical_sha256"] = RecipeManifest.calculate_hash(payload)
    return RecipeManifest.from_json(value)


NATIVE_EFFECT_MANIFEST = _manifest(); _HASH = r"^[0-9a-f]{64}$"


class PixelRegion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    x: StrictInt = Field(ge=0); y: StrictInt = Field(ge=0)
    width: StrictInt = Field(gt=0); height: StrictInt = Field(gt=0)


class NativeEffectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    source_asset_id: StrictStr = Field(min_length=1, max_length=128); source_sha256: StrictStr = Field(pattern=_HASH)
    scene_revision_id: StrictStr = Field(min_length=1, max_length=128)
    shot_id: StrictStr = Field(min_length=1, max_length=128)
    preset: Literal["warm_film", "cool_noir"]; region: PixelRegion
    manifest_sha256: StrictStr = Field(pattern=_HASH)
    client_request_id: StrictStr = Field(min_length=1, max_length=128)
    rights_attested: StrictBool


def _tool(value: object, expected: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise NativeEffectError(f"{expected} executable is invalid")
    path = Path(value)
    if path.name != expected or ".." in path.parts:
        raise NativeEffectError(f"{expected} executable is invalid")
    resolved = shutil.which(value)
    if resolved is None: raise NativeEffectError(f"{expected} executable is unavailable")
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
        raise NativeEffectExecutionError("media measurement failed") from error


class NativeEffectService:
    """Resolve only the fixed native recipe into the existing operation authority."""

    def __init__(self, store: WorkspaceStore, *, ffprobe: str = "ffprobe") -> None:
        if not isinstance(store, WorkspaceStore):
            raise NativeEffectError("active WorkspaceStore required")
        self._store = store
        self._ffprobe = _tool(ffprobe, "ffprobe")

    def resolve(
        self, project_id: str, scene_revision_id: str, shot_id: str,
        manifest: RecipeManifest, request: NativeEffectRequest,
    ) -> ResolvedOperation:
        if request.rights_attested is not True:
            raise NativeEffectError("native rights attestation must be explicitly true")
        if (manifest != NATIVE_EFFECT_MANIFEST
                or request.manifest_sha256 != manifest.canonical_sha256):
            raise NativeEffectError("native recipe canonical hash mismatch")
        if (request.scene_revision_id, request.shot_id) != (scene_revision_id, shot_id):
            raise NativeEffectError("native request scene scope mismatch")
        scene = self._store.get_scene_revision(project_id, scene_revision_id)
        shot = next((item for item in scene.shots if item.id == shot_id), None)
        if shot is None or shot.kind != "render":
            raise NativeEffectError("native effect requires a render shot in the frozen scene")
        resolved = self._store.resolve_asset(request.source_asset_id)
        source = resolved.record
        if (
            source.project_id != project_id or source.role != "source" or not source.protected
            or scene.source.asset_id != source.asset_id or source.sha256 != scene.source.sha256
            or request.source_sha256 != source.sha256
        ):
            raise NativeEffectError("protected source ownership, scope, or hash mismatch")
        timing = SceneService(self._store, ffprobe=self._ffprobe).probe_source(source.asset_id)
        dimension_payload = _streams(self._ffprobe, resolved.path, "stream=codec_type,width,height")
        video = next(item for item in dimension_payload["streams"] if item.get("codec_type") == "video")
        width, height = int(video["width"]), int(video["height"])
        if request.region != PixelRegion(x=0, y=0, width=width, height=height):
            raise NativeEffectError("native v1 requires the exact whole-frame region")
        if timing.frame_count != scene.source.frame_count or timing.timebase != scene.source.timebase:
            raise NativeEffectError("measured source bytes disagree with the frozen scene")

        count = shot.source_range.end - shot.source_range.start
        window = WindowMap(
            shot.source_range, scene.source.timebase, FrameRange(0, count), scene.source.timebase,
            0, 0, count, FrameRange(0, count), shot.source_range, scene.source.timebase,
            f"qual-{NATIVE_ALLOWLIST_VERSION}-{shot.id}",
        )
        canonical_payload = {
            "schema_version": 1, "kind": "native_whole_frame_effect",
            "recipe": {"recipe_id": manifest.recipe_id, "version": manifest.version,
                       "preset": request.preset, "manifest_sha256": manifest.canonical_sha256,
                       "allowlist_version": NATIVE_ALLOWLIST_VERSION},
            "source": {"asset_id": source.asset_id, "sha256": source.sha256,
                       "width": width, "height": height, "frame_count": timing.frame_count,
                       "timebase": dto_json(scene.source.timebase),
                       "has_audio": scene.source.has_audio},
            "scene": {"scene_revision_id": scene.id, "shot_id": shot.id,
                      "source_range": dto_json(shot.source_range)},
            "region": request.region.model_dump(), "audio_policy": "source_stream_copy_if_present",
            "adapter": {"name": "ffmpeg", "profile_id": NATIVE_PIN.profile_id,
                        "adapter_version": NATIVE_PIN.adapter_version,
                        "endpoint_fingerprint": NATIVE_PIN.endpoint_fingerprint},
            "rights_attested": True,
        }
        canonical = json.dumps(canonical_payload, sort_keys=True, separators=(",", ":"))
        operation = ResolvedOperation(
            "native-operation-" + uuid.uuid4().hex, project_id, scene.id, shot.id, window,
            NATIVE_PIN, ("native-effect", 1), 0, canonical,
            hashlib.sha256(canonical.encode("utf-8")).hexdigest(), "native-effect-" + uuid.uuid4().hex)
        return self._store.save_operation(operation)


class NativeEffectAdapter:
    """Execute one fixed preset with a local executable and durable worker fence."""

    def __init__(self, store: WorkspaceStore, *, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe") -> None:
        if not isinstance(store, WorkspaceStore):
            raise NativeEffectError("active WorkspaceStore required")
        self._store = store
        self._ffmpeg = _tool(ffmpeg, "ffmpeg")
        self._ffprobe = _tool(ffprobe, "ffprobe")
        self.last_measurement: dict[str, object] | None = None

    @staticmethod
    def _manifest(operation: ResolvedOperation) -> dict[str, Any]:
        try:
            value = json.loads(operation.canonical_json)
        except json.JSONDecodeError as error:
            raise NativeEffectError("native operation manifest is malformed") from error
        if (
            value.get("kind") != "native_whole_frame_effect"
            or value.get("recipe", {}).get("manifest_sha256") != NATIVE_EFFECT_MANIFEST.canonical_sha256
            or operation.pin != NATIVE_PIN or operation.fingerprint != hashlib.sha256(
                operation.canonical_json.encode("utf-8")
            ).hexdigest()
        ):
            raise NativeEffectError("native operation does not match the fixed allowlist")
        return value

    @staticmethod
    def _render(
        ffmpeg: str, source: Path, destination: Path, start: int, end: int,
        preset: NativeEffectPreset,
    ) -> None:
        selection = f"select='between(n\\,{start}\\,{end - 1})',setpts=PTS-STARTPTS"
        command = [
            ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i", str(source),
            "-vf", f"{selection},{_FIXED_FILTERS[preset]},setpts=PTS-STARTPTS",
            "-map", "0:v:0", "-map", "0:a:0?", "-fps_mode", "passthrough",
            "-c:v", "ffv1",
            "-level", "3", "-g", "1", "-pix_fmt", "yuv420p", "-c:a", "copy",
            "-f", "nut", str(destination),
        ]
        try:
            _run(command)
        except (OSError, subprocess.SubprocessError) as error:
            raise NativeEffectExecutionError("local transform failed") from error

    def _measure(
        self, path: Path, operation: ResolvedOperation, asset_id: str
    ) -> tuple[OutputEvidence, dict[str, object]]:
        manifest = self._manifest(operation)
        payload = _streams(
            self._ffprobe, path,
            "stream=codec_type,width,height,nb_read_frames,time_base:frame=pts,duration",
            count_frames=True,
        )
        try:
            video = next(item for item in payload["streams"] if item.get("codec_type") == "video")
            frames = payload.get("frames", [])
            count = int(video["nb_read_frames"])
            width, height = int(video["width"]), int(video["height"])
            ticks = Fraction(str(video["time_base"]))
            duration = int(frames[0]["duration"])
            period = duration * ticks
            stream_payload = _streams(self._ffprobe, path, "stream=codec_type")
            audio_count = sum(
                item.get("codec_type") == "audio" for item in stream_payload["streams"]
            )
        except (StopIteration, KeyError, TypeError, ValueError, ZeroDivisionError) as error:
            raise NativeEffectExecutionError("output measurement failed") from error
        region = manifest["region"]
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        timebase = Timebase(period.numerator, period.denominator)
        if (digest != self._store.resolve_asset(asset_id).record.sha256
                or len(frames) != count or count != operation.window.expected_decoder_frames
                or width != region["width"] or height != region["height"]
                or timebase != operation.window.render_timebase
                or bool(manifest["source"]["has_audio"]) != bool(audio_count)):
            raise NativeEffectExecutionError("output audio policy failed validation")
        policy = "source_stream_copy" if audio_count else "no_audio_track"
        measurement = {
            "schema_version": 1, "sha256": digest, "frame_count": count,
            "timebase": dto_json(timebase), "width": width, "height": height,
            "audio_streams": audio_count, "audio_policy": policy,
        }
        return OutputEvidence(asset_id, digest, count, timebase, None), measurement

    def _transition(
        self, fence: Fence, expected: AttemptState, target: AttemptState,
        payload: dict[str, object] | None = None,
    ) -> None:
        self._store.transition_attempt(fence, expected, AttemptEvent(
            target.value,
            json.dumps(payload or {}, sort_keys=True, separators=(",", ":")),
        ))

    def execute(self, operation: ResolvedOperation) -> OutputEvidence:
        if self._store.get_operation(operation.project_id, operation.id) != operation:
            raise NativeEffectError("native operation changed after resolution")
        manifest = self._manifest(operation)
        scene = self._store.get_scene_revision(operation.project_id, operation.scene_revision_id)
        source = self._store.resolve_asset(str(manifest["source"]["asset_id"])).record
        shot = next((item for item in scene.shots if item.id == operation.shot_id), None)
        if (source.project_id != operation.project_id or source.role != "source"
                or not source.protected or scene.source.asset_id != source.asset_id
                or shot is None or manifest["scene"]["shot_id"] != shot.id):
            raise NativeEffectError("native operation source scope mismatch")
        candidates = [item for item in self._store.list_attempts(operation.project_id)
                      if item.operation_id == operation.id and item.mode is ExecutionMode.DRY_RUN
                      and item.state is AttemptState.PREPARED]
        if len(candidates) != 1:
            raise NativeEffectError("exactly one prepared native attempt is required")
        attempt = candidates[0]
        source = self._store.resolve_asset(source.asset_id)
        preset = NativeEffectPreset(manifest["recipe"]["preset"])
        with self._store.worker_lock("native-ffmpeg-worker") as epoch:
            fence = self._store.claim_attempt("native-ffmpeg-worker")
            if fence is None or fence.attempt_id != attempt.id or fence.epoch != epoch:
                raise NativeEffectError("native worker could not claim the exact attempt")
            staged_asset = None
            try:
                with tempfile.TemporaryDirectory(prefix="native-effect-", dir=self._store.root) as temporary:
                    output_path = Path(temporary) / "native-effect.nut"
                    self._render(
                        self._ffmpeg, source.path, output_path,
                        operation.window.source_range.start,
                        operation.window.source_range.end, preset,
                    )
                    with output_path.open(mode="rb") as content:
                        staged_asset = self._store.stage_asset(
                            operation.project_id, "native-effect.nut", content,
                            role="attempt_output", protected=True,
                        )
                    evidence, measurement = self._measure(
                        output_path, operation, staged_asset.asset_id)
                    self.last_measurement = measurement
                with self._store._transaction() as db:
                    self._store._fenced(db, fence, AttemptState.PREPARED)
                    self._store._event(db, attempt.id, "output", json.loads(evidence.to_json()))
                    self._store._event(db, attempt.id, "native_output_measurement", measurement)
                TakeService(self._store).register_output(attempt.id, evidence)
                return evidence
            except Exception:
                self._transition(fence, AttemptState.PREPARED, AttemptState.FAILED)
                raise NativeEffectExecutionError("native output did not qualify")
