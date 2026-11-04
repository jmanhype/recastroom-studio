# SPDX-License-Identifier: MIT
"""Frozen public contracts for the managed RecastRoom milestone one flow.

These records are deliberately transport-facing: IDs are opaque safe strings,
hashes are SHA-256 text, coordinates are integers, and no record exposes a local
filesystem path or credential.  JSON arrays decode back to the immutable tuple
shape declared by each dataclass.
"""
from __future__ import annotations

from dataclasses import dataclass, fields, is_dataclass
from enum import Enum
import hashlib
import json
import math
import re
from types import UnionType
from typing import Any, Literal, Union, get_args, get_origin, get_type_hints


class ExecutionMode(str, Enum):
    DRY_RUN = "dry_run"
    RETAINED_REPLAY = "retained_replay"
    COMFY = "comfy"
    SDK = "sdk"


class AttemptState(str, Enum):
    PREPARED = "prepared"
    READY = "ready"
    SUBMITTING = "submitting"
    SUBMITTED = "submitted"
    RUNNING = "running"
    DOWNLOADING = "downloading"
    COMPLETED = "completed"
    FAILED = "failed"
    RECONCILE_NEEDED = "reconcile_needed"
    CANCEL_REQUESTED = "cancel_requested"
    PROVIDER_CONFIRMED_CANCELLED = "provider_confirmed_cancelled"


class AudioPolicy(str, Enum):
    SOURCE_EDIT_MAP = "source_edit_map"
    MUTE = "mute"
    SOURCE_STREAM_COPY = "source_stream_copy"


class ReviewVerdict(str, Enum):
    KEEPER = "keeper"
    REJECT = "reject"
    NEEDS_REVIEW = "needs_review"


class RemoteState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


_HASH = re.compile(r"[0-9a-f]{64}\Z")
_OPAQUE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_SHOT_KIND = frozenset({"render", "pass_through"})
_TAKE_ORIGIN = frozenset({"dry_run", "retained_replay", "provider"})
_EXPORT_STATE = frozenset({"completed", "failed"})


def _exact_int(value: object, label: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{label} must be at least {minimum}")
    return value


def _text(value: object, label: str, *, maximum: int = 20_000) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise ValueError(f"{label} must be non-empty text of at most {maximum} characters")
    return value


def _id(value: object, label: str) -> str:
    result = _text(value, label, maximum=128)
    if _OPAQUE_ID.fullmatch(result) is None:
        raise ValueError(f"{label} must be an opaque safe identifier")
    return result


def _hash(value: object, label: str) -> str:
    result = _text(value, label, maximum=64)
    if _HASH.fullmatch(result) is None:
        raise ValueError(f"{label} must be a lowercase SHA-256 value")
    return result


def _enum(value: object, enum_type: type[Enum], label: str) -> Enum:
    if isinstance(value, enum_type):
        return value
    if isinstance(value, str):
        try:
            return enum_type(value)
        except ValueError as error:
            raise ValueError(f"{label} is unsupported") from error
    raise ValueError(f"{label} is unsupported")


def _literal(value: object, allowed: frozenset[str], label: str) -> str:
    if value not in allowed or not isinstance(value, str):
        raise ValueError(f"{label} must be one of: {', '.join(sorted(allowed))}")
    return value


def _optional_id(value: object, label: str) -> str | None:
    return None if value is None else _id(value, label)


def _public_text(value: str, label: str, maximum: int) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"{label} must be non-empty text of at most {maximum} characters")
    if value != value.strip() or any(
        ord(character) < 32 or ord(character) == 127 for character in value
    ):
        raise ValueError(f"{label} must be stripped and control-free")
    if value.startswith(("/", "\\")) or value.startswith("~/") or "://" in value or ".." in value:
        raise ValueError(f"{label} must not contain a local path or URL")


@dataclass(frozen=True, slots=True)
class FrameRange:
    start: int
    end: int

    def __post_init__(self) -> None:
        _exact_int(self.start, "frame start", minimum=0)
        _exact_int(self.end, "frame end", minimum=0)
        if self.start >= self.end:
            raise ValueError("frame end must be greater than frame start")

    @classmethod
    def from_json(cls, payload: object) -> "FrameRange":
        if isinstance(payload, (str, bytes, bytearray)):
            payload = json.loads(payload)
        return _record(cls, payload)  # type: ignore[arg-type,return-value]

    def to_json(self) -> str:
        return json.dumps(_public(self), sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True, slots=True)
class Timebase:
    num: int
    den: int

    def __post_init__(self) -> None:
        _exact_int(self.num, "timebase numerator", minimum=1)
        _exact_int(self.den, "timebase denominator", minimum=1)
        if math.gcd(self.num, self.den) != 1:
            raise ValueError("timebase must be reduced")

    @classmethod
    def from_json(cls, payload: object) -> "Timebase":
        if isinstance(payload, (str, bytes, bytearray)):
            payload = json.loads(payload)
        return _record(cls, payload)  # type: ignore[arg-type,return-value]

    def to_json(self) -> str:
        return json.dumps(_public(self), sort_keys=True, separators=(",", ":"))


def _record(cls: type[Any], values: dict[str, object] | None = None, **kwargs: object) -> Any:
    """Construct and validate a frozen DTO without depending on pydantic."""
    payload: dict[str, object] = dict(values or {})
    payload.update(kwargs)
    type_hints: dict[str, Any] = get_type_hints(cls)
    missing = [name for name in type_hints if name not in payload]
    extra = [name for name in payload if name not in type_hints]
    if missing or extra:
        detail = []
        if missing:
            detail.append(f"missing {', '.join(missing)}")
        if extra:
            detail.append(f"unexpected {', '.join(extra)}")
        raise ValueError(f"{cls.__name__} fields are invalid: {'; '.join(detail)}")
    converted: dict[str, object] = {}
    for name, declared in type_hints.items():
        label = f"{cls.__name__}.{name}"
        candidate = payload[name]
        converted[name] = _convert(_validated(candidate, name, declared, label), declared, label)
    instance = object.__new__(cls)
    for field in fields(cls):
        object.__setattr__(instance, field.name, converted[field.name])
    if hasattr(instance, "__post_init__"):
        instance.__post_init__()
    return instance


def _convert(value: object, declared: Any, label: str) -> Any:
    origin = get_origin(declared)
    if origin is Union or origin is UnionType:
        return _convert_alternatives(value, get_args(declared), label)
    if origin is Literal:
        allowed = frozenset(str(item) for item in get_args(declared))
        return _literal(value, allowed, label)
    if origin is tuple:
        if not isinstance(value, (tuple, list)):
            raise ValueError(f"{label} must be an array")
        args = getattr(declared, "__args__", ())
        if len(args) == 2 and args[1] is Ellipsis:
            return tuple(_convert(item, args[0], label) for item in value)
        if len(value) != len(args):
            raise ValueError(f"{label} must contain exactly {len(args)} items")
        return tuple(_convert(item, arg, label) for item, arg in zip(value, args))
    if origin is None and isinstance(declared, type):
        if issubclass(declared, Enum):
            return _enum(value, declared, label)
        if declared is FrameRange or declared is Timebase:
            if isinstance(value, declared):
                return value
            if not isinstance(value, dict):
                raise ValueError(f"{label} must be an object")
            return declared(**value)
        if is_dataclass(declared):
            if isinstance(value, declared):
                return value
            if not isinstance(value, dict):
                raise ValueError(f"{label} must be an object")
            return _record(declared, value)
    if declared is int:
        return _exact_int(value, label)
    if declared is bool:
        if not isinstance(value, bool):
            raise ValueError(f"{label} must be a boolean")
        return value
    if declared is str:
        return _text(value, label)
    if declared is object or origin is None:
        return value
    raise ValueError(f"{label} has unsupported contract type {declared!r}")


def _convert_alternatives(value: object, alternatives: tuple[Any, ...], label: str) -> Any:
    if value is None and type(None) in alternatives:
        return None
    errors: list[str] = []
    for alternative in alternatives:
        if alternative is type(None):
            continue
        try:
            return _convert(value, alternative, label)
        except ValueError as error:
            errors.append(str(error))
    raise ValueError("; ".join(errors) or f"{label} is unsupported")


def _validated(value: object, name: str, declared: Any, label: str) -> object:
    origin = get_origin(declared)
    nullable = (origin is Union or origin is UnionType) and type(None) in get_args(declared)
    if value is None and nullable:
        return None
    if name == "sha256" or name.endswith("_sha256"):
        return _hash(value, label)
    if name == "id" or name.endswith("_id") or name == "challenger_of":
        return _id(value, label)
    if name in {"frame_count", "expected_decoder_frames", "revision", "epoch"}:
        return _exact_int(value, label, minimum=1)
    if name in {"pad_left", "pad_right", "seed"}:
        return _exact_int(value, label, minimum=0)
    return value


def frozen(cls: type[Any]) -> type[Any]:
    """Attach a sealed constructor and JSON round-trip to a typed record."""

    def constructor(self: Any, *args: object, **kwargs: object) -> None:
        if args:
            record_fields = fields(cls)
            if kwargs or len(args) != len(record_fields):
                raise TypeError(f"{cls.__name__} accepts {len(record_fields)} positional arguments")
            kwargs = {field.name: value for field, value in zip(record_fields, args)}
        for field in fields(cls):
            if field.name not in kwargs:
                raise TypeError(f"{cls.__name__} is missing {field.name}")
        extras = set(kwargs) - {field.name for field in fields(cls)}
        if extras:
            raise TypeError(f"{cls.__name__} has unexpected {', '.join(sorted(extras))}")
        for field in fields(cls):
            declared = get_type_hints(cls)[field.name]
            label = f"{cls.__name__}.{field.name}"
            candidate = _validated(kwargs[field.name], field.name, declared, label)
            object.__setattr__(self, field.name, _convert(candidate, declared, label))
        if hasattr(self, "__post_init__"):
            self.__post_init__()

    def from_json(cls_value: type[Any], payload: object) -> Any:
        if isinstance(payload, (str, bytes, bytearray)):
            try:
                payload = json.loads(payload)
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise ValueError("DTO JSON is malformed") from error
        if not isinstance(payload, dict):
            raise ValueError("DTO JSON must be an object")
        return _record(cls_value, payload)

    cls.__init__ = constructor
    cls.from_json = classmethod(from_json)
    cls.to_json = lambda self: json.dumps(
        _public(self), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return cls


def _public(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (FrameRange, Timebase)):
        return {name: _public(getattr(value, name)) for name in value.__slots__}
    if isinstance(value, (tuple, list)):
        return [_public(item) for item in value]
    if is_dataclass(value):
        return {field.name: _public(getattr(value, field.name)) for field in fields(value)}
    return value


def public_json(value: Any) -> str:
    """Serialize a DTO deterministically without adding private aliases."""
    return json.dumps(_public(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"


def dto_json(value: Any) -> dict[str, Any]:
    result = _public(value)
    if not isinstance(result, dict):
        raise ValueError("DTO root must be a record")
    return result


@dataclass(frozen=True)
@frozen
class WordTimingInterval:
    start: float
    end: float
    word: str

    def __post_init__(self) -> None:
        for name in ("start", "end"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("word timing endpoints must be JSON numbers")
            try:
                value = float(value)
            except OverflowError as error:
                raise ValueError("word timing endpoints must be finite") from error
            if not math.isfinite(value):
                raise ValueError("word timing endpoints must be finite")
            object.__setattr__(self, name, 0.0 if value == 0 else value)
        if not 0 <= self.start < self.end:
            raise ValueError("word timing requires 0 <= start < end")
        if (len(self.word) > 128 or self.word != self.word.strip()
                or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF
                       for c in self.word)):
            raise ValueError("word timing text must be stripped, bounded and control-free")


@dataclass(frozen=True)
@frozen
class WordTiming:
    source_asset_id: str
    source_sha256: str
    words: tuple[WordTimingInterval, ...]

    def __post_init__(self) -> None:
        if not 1 <= len(self.words) <= 512:
            raise ValueError("word timing requires 1–512 intervals")
        if any(right.start < left.end for left, right in zip(self.words, self.words[1:])):
            raise ValueError("word timing must be ordered and non-overlapping")


@dataclass(frozen=True)
@frozen
class SourceTiming:
    asset_id: str
    sha256: str
    frame_count: int
    timebase: Timebase
    cfr: bool
    has_audio: bool


@dataclass(frozen=True)
@frozen
class ShotSpec:
    id: str
    source_range: FrameRange
    kind: Literal["render", "pass_through"]


@dataclass(frozen=True)
@frozen
class SceneRevision:
    id: str
    project_id: str
    source: SourceTiming
    shots: tuple[ShotSpec, ...]
    revision: int


@dataclass(frozen=True)
@frozen
class TimelineShotState:
    shot_id: str
    kind: Literal["render", "pass_through"]
    state: Literal["ready", "needs_take", "complete"]
    source_range: FrameRange
    timeline_range: FrameRange
    candidate_count: int
    selected_take_id: str | None
    selection_revision: int

    def __post_init__(self) -> None:
        _exact_int(self.candidate_count, "TimelineShotState.candidate_count", minimum=0)
        _exact_int(self.selection_revision, "TimelineShotState.selection_revision", minimum=0)
        if self.kind == "pass_through" and self.state != "complete":
            raise ValueError("pass-through timeline shots are complete without a take")
        if self.kind == "render" and self.state == "complete":
            raise ValueError("render timeline shots require a selected qualified take")
        if self.state == "ready" and self.selected_take_id is None:
            raise ValueError("ready timeline shots require a selected take")
        source_length = self.source_range.end - self.source_range.start
        timeline_length = self.timeline_range.end - self.timeline_range.start
        if source_length != timeline_length:
            raise ValueError("timeline shot must preserve its source frame length")


@dataclass(frozen=True)
@frozen
class TimelineSnapshot:
    scene_revision_id: str
    project_id: str
    source_frame_count: int
    source_timebase: Timebase
    shots: tuple[TimelineShotState, ...]

    def __post_init__(self) -> None:
        _exact_int(self.source_frame_count, "TimelineSnapshot.source_frame_count", minimum=1)
        if not self.shots:
            raise ValueError("timeline snapshot requires at least one shot")
        source_cursor = 0
        timeline_cursor = 0
        for shot in self.shots:
            if shot.source_range.start != source_cursor or shot.timeline_range.start != timeline_cursor:
                raise ValueError("timeline shots must be contiguous from zero")
            source_cursor = shot.source_range.end
            timeline_cursor = shot.timeline_range.end
        if source_cursor != self.source_frame_count:
            raise ValueError("timeline shots must cover the complete frozen source")


@dataclass(frozen=True)
@frozen
class TimelineCastingReadiness:
    metadata_complete: bool
    execution_qualified: bool


@dataclass(frozen=True)
@frozen
class TimelineCastingTarget:
    target_id: str
    source_track_id: str
    character_version: tuple[str, int]
    reference_hashes: tuple[str, str]
    selection: Literal["largest_person", "explicit_mask"]
    source_range: FrameRange
    mask_declared: bool
    readiness: TimelineCastingReadiness

    def __post_init__(self) -> None:
        if len(self.character_version) != 2 or self.character_version[1] < 1:
            raise ValueError("TimelineCastingTarget.character_version is invalid")
        if len(self.reference_hashes) != 2:
            raise ValueError("TimelineCastingTarget.reference_hashes must contain exactly two ordered hashes")
        for reference_hash in self.reference_hashes:
            _hash(reference_hash, "TimelineCastingTarget.reference_hashes")
        if self.selection == "explicit_mask" and not self.mask_declared:
            raise ValueError("explicit-mask provenance must declare its mask state")


@dataclass(frozen=True)
@frozen
class TimelineCastingEvidence:
    plan_id: str
    plan_sha256: str
    plan_content_sha256: str
    target_count: int
    plan_complete: bool
    execution_qualified: bool
    multi_person_qualified: bool
    targets: tuple[TimelineCastingTarget, ...]

    def __post_init__(self) -> None:
        _exact_int(self.target_count, "TimelineCastingEvidence.target_count", minimum=1)
        if self.target_count != len(self.targets):
            raise ValueError("TimelineCastingEvidence target_count does not match its targets")
        if self.execution_qualified and not self.plan_complete:
            raise ValueError("execution-qualified provenance requires complete plan metadata")


@dataclass(frozen=True)
@frozen
class TimelineProvenanceShot:
    shot_id: str
    kind: Literal["render", "pass_through"]
    state: Literal["ready", "needs_take", "complete"]
    source_range: FrameRange
    timeline_range: FrameRange
    candidate_count: int
    selected_take_id: str | None
    selection_revision: int
    output_sha256: str | None
    operation_id: str | None
    operation_fingerprint: str | None
    latest_review_verdict: ReviewVerdict | None
    review_count: int
    character_version: tuple[str, int] | None
    reference_hashes: tuple[str, str] | None
    casting: TimelineCastingEvidence | None

    def __post_init__(self) -> None:
        _exact_int(self.candidate_count, "TimelineProvenanceShot.candidate_count", minimum=0)
        _exact_int(self.selection_revision, "TimelineProvenanceShot.selection_revision", minimum=0)
        _exact_int(self.review_count, "TimelineProvenanceShot.review_count", minimum=0)
        source_length = self.source_range.end - self.source_range.start
        timeline_length = self.timeline_range.end - self.timeline_range.start
        if source_length != timeline_length:
            raise ValueError("timeline provenance shot must preserve its source frame length")
        if self.kind == "pass_through" and self.state != "complete":
            raise ValueError("pass-through provenance shots are complete without a take")
        if self.kind == "render" and self.state == "complete":
            raise ValueError("render provenance shots require a selected qualified take")
        selected = self.selected_take_id is not None
        if self.state == "ready" and not selected:
            raise ValueError("ready provenance shots require a selected take")
        if selected and self.state != "ready":
            raise ValueError("selected provenance shots must be ready")
        selected_values = (
            self.output_sha256, self.operation_id, self.operation_fingerprint,
            self.latest_review_verdict, self.character_version, self.reference_hashes,
            self.casting,
        )
        if selected:
            if any((
                self.output_sha256 is None, self.operation_id is None,
                self.operation_fingerprint is None, self.character_version is None,
                self.reference_hashes is None,
            )):
                raise ValueError("selected provenance requires output, operation, and cast metadata")
            _hash(self.operation_fingerprint, "TimelineProvenanceShot.operation_fingerprint")
            if len(self.character_version) != 2:
                raise ValueError("selected provenance requires a replacement character version")
            if len(self.reference_hashes) != 2:
                raise ValueError("selected provenance requires two ordered reference hashes")
        elif any(value is not None for value in selected_values) or self.review_count != 0:
            raise ValueError("unselected provenance fields must all be null")


@dataclass(frozen=True)
@frozen
class TimelineProvenanceSnapshot:
    scene_revision_id: str
    project_id: str
    source_frame_count: int
    source_timebase: Timebase
    shots: tuple[TimelineProvenanceShot, ...]

    def __post_init__(self) -> None:
        _exact_int(self.source_frame_count, "TimelineProvenanceSnapshot.source_frame_count", minimum=1)
        if not self.shots:
            raise ValueError("timeline provenance snapshot requires at least one shot")
        source_cursor = 0
        timeline_cursor = 0
        shot_ids: set[str] = set()
        for shot in self.shots:
            if shot.source_range.start != source_cursor or shot.timeline_range.start != timeline_cursor:
                raise ValueError("timeline provenance shots must be contiguous from zero")
            if shot.shot_id in shot_ids:
                raise ValueError("timeline provenance shot IDs must be unique")
            shot_ids.add(shot.shot_id)
            source_cursor = shot.source_range.end
            timeline_cursor = shot.timeline_range.end
        if source_cursor != self.source_frame_count:
            raise ValueError("timeline provenance shots must cover the complete frozen source")


@dataclass(frozen=True)
@frozen
class SourcePersonTrack:
    id: str
    selection: Literal["largest_person", "explicit_mask"]
    source_range: FrameRange
    mask_asset_id: str | None

    def __post_init__(self) -> None:
        if self.selection == "largest_person" and self.mask_asset_id is not None:
            raise ValueError("largest-person selection cannot declare an explicit mask")
        if self.selection == "explicit_mask" and self.mask_asset_id is None:
            raise ValueError("explicit-mask selection requires a mask asset")


@dataclass(frozen=True)
@frozen
class CastTarget:
    id: str
    source_track_id: str
    character_version: tuple[str, int]
    reference_hashes: tuple[str, str]

    def __post_init__(self) -> None:
        _id(self.character_version[0], "CastTarget.character_id")
        _exact_int(
            self.character_version[1], "CastTarget.character_version", minimum=1
        )
        if len(self.reference_hashes) != 2:
            raise ValueError("CastTarget.reference_hashes must contain exactly two ordered hashes")
        for reference_hash in self.reference_hashes:
            _hash(reference_hash, "CastTarget.reference_hashes")


@dataclass(frozen=True)
@frozen
class CastPlan:
    id: str
    project_id: str
    scene_revision_id: str
    shot_id: str
    tracks: tuple[SourcePersonTrack, ...]
    targets: tuple[CastTarget, ...]

    def __post_init__(self) -> None:
        track_ids = [track.id for track in self.tracks]
        target_ids = [target.id for target in self.targets]
        if not 1 <= len(track_ids) <= 3:
            raise ValueError("cast plans require one to three source person tracks")
        if not 1 <= len(target_ids) <= 3:
            raise ValueError("cast plans require one to three replacement targets")
        if len(track_ids) != len(set(track_ids)):
            raise ValueError("source person track IDs must be unique")
        if len(target_ids) != len(set(target_ids)):
            raise ValueError("cast target IDs must be unique")
        mapped_track_ids = [target.source_track_id for target in self.targets]
        if len(mapped_track_ids) != len(set(mapped_track_ids)):
            raise ValueError("every source person track must have at most one replacement target")
        if any(target.source_track_id not in set(track_ids) for target in self.targets):
            raise ValueError("every cast target must reference a declared source track")
        if set(mapped_track_ids) != set(track_ids):
            raise ValueError("every source person track must have exactly one replacement target")


@dataclass(frozen=True)
@frozen
class JointTargetDefinition:
    """One public source-to-replacement mapping used by the joint graph."""

    target_id: str
    source_track_id: str
    selection: Literal["largest_person", "explicit_mask"]
    source_range: FrameRange
    replacement_character_id: str
    replacement_character_version: int
    replacement_caption: str
    reference_hashes: tuple[str, str]
    mask_sha256: str | None
    mask_usage: Literal["qc_provenance_not_sampling"]

    def __post_init__(self) -> None:
        _exact_int(
            self.replacement_character_version,
            "JointTargetDefinition.replacement_character_version",
            minimum=1,
        )
        if len(self.reference_hashes) != 2:
            raise ValueError(
                "JointTargetDefinition.reference_hashes must contain exactly two ordered hashes"
            )
        _public_text(self.replacement_caption, "JointTargetDefinition.replacement_caption", 2000)


@dataclass(frozen=True)
@frozen
class TargetRightsRecord:
    """Append-only operator attestation; this is not automated legal verification."""

    target_id: str
    source_performer_authority: bool
    replacement_likeness_consent: bool
    license_reference: str
    reviewer_name: str
    state: Literal["unreviewed", "accepted", "rejected"]
    revision: int
    verification_basis: Literal["operator_attestation_only"]
    record_sha256: str

    @classmethod
    def content_sha256(cls, payload: dict[str, object]) -> str:
        content = {
            key: value for key, value in payload.items() if key != "record_sha256"
        }
        return hashlib.sha256(
            json.dumps(
                content, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
        ).hexdigest()

    def __post_init__(self) -> None:
        _exact_int(self.revision, "TargetRightsRecord.revision", minimum=1)
        _public_text(self.license_reference, "TargetRightsRecord.license_reference", 4000)
        _public_text(self.reviewer_name, "TargetRightsRecord.reviewer_name", 200)
        if self.state == "accepted" and not (
            self.source_performer_authority and self.replacement_likeness_consent
        ):
            raise ValueError("accepted target rights require both operator attestations")


@dataclass(frozen=True)
@frozen
class JointSceneReferenceBundle:
    """Public-safe immutable binding plus the latest human/rights review state."""

    schema_version: int
    scene_revision_id: str
    shot_id: str
    cast_plan_id: str
    cast_plan_sha256: str
    graph_sha256: str
    scene_reference_sha256: str
    source_sha256: str
    source_frame: FrameRange | None
    human_inspection_state: Literal["unreviewed", "accepted", "rejected"]
    targets: tuple[JointTargetDefinition, ...]
    rights_records: tuple[TargetRightsRecord, ...]
    rights_record_hashes: tuple[str, ...]
    binding_sha256: str
    execution_ready: bool
    content_sha256: str

    @classmethod
    def _digest(cls, payload: dict[str, object], *, exclude: str) -> str:
        content = {key: value for key, value in payload.items() if key != exclude}
        return hashlib.sha256(
            json.dumps(
                content, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
        ).hexdigest()

    @classmethod
    def binding_digest(cls, payload: dict[str, object]) -> str:
        return cls._digest(payload, exclude="binding_sha256")

    @classmethod
    def content_digest(cls, payload: dict[str, object]) -> str:
        return cls._digest(payload, exclude="content_sha256")

    def __post_init__(self) -> None:
        _exact_int(self.schema_version, "JointSceneReferenceBundle.schema_version", minimum=1)
        if not 2 <= len(self.targets) <= 3:
            raise ValueError("joint scene-reference bundles require two or three targets")
        target_ids = [target.target_id for target in self.targets]
        if len(target_ids) != len(set(target_ids)):
            raise ValueError("joint target IDs must be unique")
        if len(self.rights_records) != len(self.targets):
            raise ValueError("every joint target requires one independent rights record")
        rights_ids = [record.target_id for record in self.rights_records]
        if rights_ids != target_ids:
            raise ValueError("target rights records must match target order")
        if self.rights_record_hashes != tuple(
            record.record_sha256 for record in self.rights_records
        ):
            raise ValueError("target rights hashes must match their records")
        rights_accepted = all(record.state == "accepted" for record in self.rights_records)
        if self.execution_ready is not (
            self.human_inspection_state == "accepted" and rights_accepted
        ):
            raise ValueError(
                "joint bundles are execution-ready only after human and all-target rights acceptance"
            )


@dataclass(frozen=True)
@frozen
class JointResolvedOperation:
    """One durable multi-target operation; it is not a legacy one-person job."""

    id: str
    project_id: str
    scene_revision_id: str
    shot_id: str
    targets: tuple[JointTargetDefinition, ...]
    cast_plan_asset_id: str
    scene_reference_asset_id: str
    source_asset_id: str
    bundle_asset_id: str
    cast_plan_sha256: str
    bundle_sha256: str
    scene_reference_sha256: str
    source_sha256: str
    graph_sha256: str
    effective_graph_sha256: str
    captions: tuple[str, ...]
    seed: int
    backend_profile: str
    rights_attested: bool
    canonical_json: str
    fingerprint: str

    def public_json(self) -> dict[str, Any]:
        """Expose semantic state without protected asset IDs or local paths."""
        return {
            "operation_id": self.id,
            "project_id": self.project_id,
            "scene_revision_id": self.scene_revision_id,
            "shot_id": self.shot_id,
            "targets": [dto_json(target) for target in self.targets],
            "cast_plan_sha256": self.cast_plan_sha256,
            "bundle_sha256": self.bundle_sha256,
            "scene_reference_sha256": self.scene_reference_sha256,
            "source_sha256": self.source_sha256,
            "graph_sha256": self.graph_sha256,
            "effective_graph_sha256": self.effective_graph_sha256,
            "captions": list(self.captions),
            "seed": self.seed,
            "backend_profile": self.backend_profile,
            "rights_attested": self.rights_attested,
            "fingerprint": self.fingerprint,
        }

    def __post_init__(self) -> None:
        _id(self.id, "JointResolvedOperation.id")
        _id(self.project_id, "JointResolvedOperation.project_id")
        _id(self.scene_revision_id, "JointResolvedOperation.scene_revision_id")
        _id(self.shot_id, "JointResolvedOperation.shot_id")
        for name in ("cast_plan_asset_id", "scene_reference_asset_id", "source_asset_id", "bundle_asset_id"):
            _id(getattr(self, name), f"JointResolvedOperation.{name}")
        for name in (
            "cast_plan_sha256", "bundle_sha256", "scene_reference_sha256", "source_sha256",
            "graph_sha256", "effective_graph_sha256", "fingerprint",
        ):
            _hash(getattr(self, name), f"JointResolvedOperation.{name}")
        if not 2 <= len(self.targets) <= 3:
            raise ValueError("joint operations require two or three complete targets")
        if len(self.captions) != len(self.targets):
            raise ValueError("joint captions must match every target")
        if isinstance(self.seed, bool) or not isinstance(self.seed, int) or not 0 <= self.seed < 2**63:
            raise ValueError("joint operation seed is outside the pinned graph range")
        if self.backend_profile != "joint_sdk_v1":
            raise ValueError("joint operations support only the pinned SDK backend profile")
        if self.rights_attested is not True:
            raise ValueError("joint operation resolution requires explicit rights attestation")
        expected = hashlib.sha256(self.canonical_json.encode("utf-8")).hexdigest()
        if self.fingerprint != expected:
            raise ValueError("joint operation fingerprint does not match its canonical manifest")


@dataclass(frozen=True)
@frozen
class JointAttemptRecord:
    """One explicitly authorized, not-yet-submitted joint backend attempt."""

    id: str
    project_id: str
    operation_id: str
    client_request_id: str
    backend_profile: str
    state: str
    created_at: str

    def __post_init__(self) -> None:
        for name in ("id", "project_id", "operation_id", "client_request_id", "backend_profile"):
            _id(getattr(self, name), f"JointAttemptRecord.{name}")
        if not isinstance(self.created_at, str) or not self.created_at:
            raise ValueError("JointAttemptRecord.created_at must be non-empty text")
        if self.backend_profile != "joint_sdk_v1":
            raise ValueError("joint attempts require the pinned SDK backend profile")
        if self.state != "authorized_not_submitted":
            raise ValueError("joint attempts must remain authorized and unsubmitted")


@dataclass(frozen=True)
@frozen
class WindowMap:
    source_range: FrameRange
    source_timebase: Timebase
    render_range: FrameRange
    render_timebase: Timebase
    pad_left: int
    pad_right: int
    expected_decoder_frames: int
    decoder_keep: FrameRange
    timeline_range: FrameRange
    timeline_timebase: Timebase
    qualification_id: str


@dataclass(frozen=True)
@frozen
class RecipePin:
    recipe_id: str
    version: str
    raw_graph_sha256: str
    profile_id: str
    adapter_version: str
    endpoint_fingerprint: str


@dataclass(frozen=True)
@frozen
class ResolvedOperation:
    id: str
    project_id: str
    scene_revision_id: str
    shot_id: str
    window: WindowMap
    pin: RecipePin
    character_version: tuple[str, int]
    seed: int
    canonical_json: str
    fingerprint: str
    managed_job_id: str


@dataclass(frozen=True)
@frozen
class Fence:
    attempt_id: str
    owner_id: str
    epoch: int


@dataclass(frozen=True)
@frozen
class AttemptRecord:
    id: str
    project_id: str
    operation_id: str
    client_request_id: str
    mode: ExecutionMode
    challenger_of: str | None
    state: AttemptState
    provider_id: str | None
    revision: int


@dataclass(frozen=True)
@frozen
class AttemptEvent:
    kind: str
    payload_json: str


@dataclass(frozen=True)
@frozen
class Readiness:
    ready: bool
    code: str
    detail: str


@dataclass(frozen=True)
@frozen
class BoundSubmission:
    operation_id: str
    binding_asset_id: str
    binding_sha256: str
    charge_bearing: bool


@dataclass(frozen=True)
@frozen
class Receipt:
    attempt_id: str
    provider_id: str
    request_key: str
    adapter_version: str
    endpoint_fingerprint: str
    receipt_asset_id: str
    receipt_sha256: str


@dataclass(frozen=True)
@frozen
class OutputEvidence:
    asset_id: str
    sha256: str
    frame_count: int
    timebase: Timebase
    receipt: Receipt | None


@dataclass(frozen=True)
@frozen
class CancelResult:
    supported: bool
    confirmed: bool
    detail: str


@dataclass(frozen=True)
@frozen
class TakeRecord:
    id: str
    project_id: str
    scene_revision_id: str | None
    shot_id: str
    attempt_id: str | None
    operation_id: str | None
    output: OutputEvidence
    origin: Literal["dry_run", "retained_replay", "provider"]
    qualified: bool

    def __post_init__(self) -> None:
        if self.scene_revision_id is None and (
            self.qualified or self.operation_id is not None or self.attempt_id is not None
            or self.origin != "retained_replay"
        ):
            raise ValueError("NULL scene scope requires an unattached unqualified import")


@dataclass(frozen=True)
@frozen
class ReplayReceipt:
    scene_revision_id: str
    shot_id: str
    source_sha256: str
    input_sha256: str
    recipe_id: str
    recipe_version: str
    raw_graph_sha256: str
    resolved_graph_sha256: str
    output_sha256: str
    window: WindowMap
    historical_verdict: ReviewVerdict | None


@dataclass(frozen=True)
@frozen
class ReviewRecord:
    id: str
    take_id: str
    verdict: ReviewVerdict
    note: str


@dataclass(frozen=True)
@frozen
class SelectionRecord:
    project_id: str
    scene_revision_id: str
    shot_id: str
    take_id: str | None
    revision: int


@dataclass(frozen=True)
@frozen
class EditItem:
    shot_id: str
    take_id: str | None
    source_range: FrameRange
    decoder_keep: FrameRange | None
    timeline_range: FrameRange


@dataclass(frozen=True)
@frozen
class EditRevision:
    id: str
    project_id: str
    scene_revision_id: str
    items: tuple[EditItem, ...]
    audio: AudioPolicy
    timebase: Timebase


@dataclass(frozen=True)
@frozen
class ExportRecord:
    id: str
    revision_id: str
    state: Literal["completed", "failed"]
    asset_id: str | None
    sha256: str | None
    checks_json: str


TARGET_QC_CRITERIA = (
    "face_identity",
    "eyes_gaze",
    "mouth_lip_sync",
    "hands",
    "body_ownership",
    "mask_seam_boundary",
    "background_preservation",
    "motion_continuity",
    "audio",
)


@dataclass(frozen=True)
@frozen
class TargetQcCriterion:
    criterion: Literal[
        "face_identity", "eyes_gaze", "mouth_lip_sync", "hands",
        "body_ownership", "mask_seam_boundary", "background_preservation",
        "motion_continuity", "audio",
    ]
    verdict: Literal["pass", "needs_review", "fail"]
    note: str

    def __post_init__(self) -> None:
        _public_text(self.note, "TargetQcCriterion.note", 2000)


@dataclass(frozen=True)
@frozen
class TargetQcRecord:
    """One append-only human review of every required criterion for one target."""

    record_id: str
    project_id: str
    joint_operation_id: str
    target_id: str
    criteria: tuple[TargetQcCriterion, ...]
    overall_verdict: Literal["pass", "needs_review", "fail"]
    reviewer_name: str
    review_medium: str
    reviewed_at: str
    output_sha256: str
    record_sha256: str

    @classmethod
    def content_sha256(cls, payload: dict[str, object]) -> str:
        content = {
            key: value for key, value in payload.items() if key != "record_sha256"
        }
        return hashlib.sha256(
            json.dumps(
                content, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
        ).hexdigest()

    def __post_init__(self) -> None:
        for name in ("record_id", "project_id", "joint_operation_id", "target_id"):
            _id(getattr(self, name), f"TargetQcRecord.{name}")
        _hash(self.output_sha256, "TargetQcRecord.output_sha256")
        _hash(self.record_sha256, "TargetQcRecord.record_sha256")
        _public_text(self.reviewer_name, "TargetQcRecord.reviewer_name", 200)
        _public_text(self.review_medium, "TargetQcRecord.review_medium", 2000)
        if not isinstance(self.reviewed_at, str) or not self.reviewed_at:
            raise ValueError("TargetQcRecord.reviewed_at must be non-empty text")
        names = tuple(item.criterion for item in self.criteria)
        if names != TARGET_QC_CRITERIA:
            raise ValueError("target QC must provide every required criterion exactly once")
        verdicts = tuple(item.verdict for item in self.criteria)
        expected = (
            "fail" if "fail" in verdicts
            else "needs_review" if "needs_review" in verdicts
            else "pass"
        )
        if self.overall_verdict != expected:
            raise ValueError("target QC overall verdict must match its strictest criterion")
        content = dto_json(self)
        if self.record_sha256 != self.content_sha256(content):
            raise ValueError("target QC record hash does not match its content")


@dataclass(frozen=True)
@frozen
class JointAudioEvidence:
    """Measured source/output speech facts; it never claims legal rights."""

    policy: Literal[
        "h3_generated_not_exact_source_restored", "source_stream_copy",
        "source_edit_map", "mute",
    ]
    measurement: str
    source_transcript: str
    output_transcript: str
    source_speech_start_seconds: float
    source_speech_end_seconds: float
    output_speech_start_seconds: float
    output_speech_end_seconds: float

    def __post_init__(self) -> None:
        _public_text(self.measurement, "JointAudioEvidence.measurement", 200)
        _public_text(self.source_transcript, "JointAudioEvidence.source_transcript", 4000)
        _public_text(self.output_transcript, "JointAudioEvidence.output_transcript", 4000)
        for name in (
            "source_speech_start_seconds", "source_speech_end_seconds",
            "output_speech_start_seconds", "output_speech_end_seconds",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"JointAudioEvidence.{name} must be finite")
        if not self.source_speech_start_seconds < self.source_speech_end_seconds:
            raise ValueError("source speech timing requires start < end")
        if not self.output_speech_start_seconds < self.output_speech_end_seconds:
            raise ValueError("output speech timing requires start < end")


@dataclass(frozen=True)
@frozen
class MultiPersonQcReport:
    """Latest per-target state plus an explicit completeness boundary."""

    schema_version: int
    project_id: str
    joint_operation_id: str
    output_sha256: str
    status: Literal["complete", "incomplete"]
    incomplete_target_ids: tuple[str, ...]
    records: tuple[TargetQcRecord, ...]
    audio: JointAudioEvidence | None

    def __post_init__(self) -> None:
        _exact_int(self.schema_version, "MultiPersonQcReport.schema_version", minimum=1)
        _id(self.project_id, "MultiPersonQcReport.project_id")
        _id(self.joint_operation_id, "MultiPersonQcReport.joint_operation_id")
        _hash(self.output_sha256, "MultiPersonQcReport.output_sha256")
        record_targets = [record.target_id for record in self.records]
        if len(record_targets) != len(set(record_targets)):
            raise ValueError("QC report may contain only the latest record per target")
        expected_incomplete = tuple(
            target for target in self.incomplete_target_ids
            if target not in record_targets
            or next(record for record in self.records if record.target_id == target).overall_verdict != "pass"
        )
        if self.incomplete_target_ids != expected_incomplete:
            raise ValueError("QC report incomplete targets do not match its records")
        if self.status != ("complete" if not self.incomplete_target_ids else "incomplete"):
            raise ValueError("QC report status must match target completeness")


@dataclass(frozen=True)
@frozen
class JointUpstreamEvidence:
    repository: str
    commit: str
    license: str
    workflow_sha256: str

    def __post_init__(self) -> None:
        _public_text(self.repository, "JointUpstreamEvidence.repository", 500)
        _public_text(self.commit, "JointUpstreamEvidence.commit", 120)
        _public_text(self.license, "JointUpstreamEvidence.license", 100)
        _hash(self.workflow_sha256, "JointUpstreamEvidence.workflow_sha256")


@dataclass(frozen=True)
@frozen
class MultiPersonProvenancePack:
    """Public-safe canonical provenance; private IDs and paths are excluded."""

    schema_version: int
    project_id: str
    joint_operation_id: str
    scene_revision_id: str
    shot_id: str
    source_sha256: str
    scene_reference_sha256: str
    graph_sha256: str
    effective_graph_sha256: str
    seed: int
    targets: tuple[JointTargetDefinition, ...]
    upstream: JointUpstreamEvidence
    attempt_id: str
    client_request_id: str
    provider_job_id: str
    output_sha256: str
    output_frame_count: int
    qc: MultiPersonQcReport
    rights_attestation: str
    rights_legal_verification: Literal["not_verified"]
    canonical_sha256: str

    @classmethod
    def content_sha256(cls, payload: dict[str, object]) -> str:
        content = {
            key: value for key, value in payload.items() if key != "canonical_sha256"
        }
        return hashlib.sha256(
            json.dumps(
                content, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
        ).hexdigest()

    def __post_init__(self) -> None:
        _exact_int(self.schema_version, "MultiPersonProvenancePack.schema_version", minimum=1)
        for name in (
            "project_id", "joint_operation_id", "scene_revision_id", "shot_id",
            "attempt_id", "client_request_id", "provider_job_id",
        ):
            _id(getattr(self, name), f"MultiPersonProvenancePack.{name}")
        for name in (
            "source_sha256", "scene_reference_sha256", "graph_sha256",
            "effective_graph_sha256", "output_sha256", "canonical_sha256",
        ):
            _hash(getattr(self, name), f"MultiPersonProvenancePack.{name}")
        _exact_int(self.output_frame_count, "MultiPersonProvenancePack.output_frame_count", minimum=1)
        if not 2 <= len(self.targets) <= 3 or self.qc.status != "complete":
            raise ValueError("provenance packs require a complete two-to-three-target QC report")
        _public_text(self.rights_attestation, "MultiPersonProvenancePack.rights_attestation", 4000)
        if self.canonical_sha256 != "0" * 64 and self.canonical_sha256 != self.content_sha256(
            dto_json(self)
        ):
            raise ValueError("provenance pack hash does not match its canonical content")
