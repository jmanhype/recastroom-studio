# SPDX-License-Identifier: MIT
"""Frozen, declarative Recipe Manifest v1 contracts."""
from __future__ import annotations

from enum import Enum
import hashlib
import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator


class RecipeManifestError(ValueError):
    """A recipe manifest or package violates the frozen v1 contract."""


class RecipeRuntimeRole(str, Enum):
    DRY_RUN = "dry_run"; LOCAL_COMFYUI = "local_comfyui"
    OFFICIAL_SDK = "official_sdk"; RETAINED_REPLAY = "retained_replay"


class RecipeModelRole(str, Enum):
    VIDEO_GENERATOR = "video_generator"; TEXT_VISION_ENCODER = "text_vision_encoder"
    CHARACTER_SWAP_LORA = "character_swap_lora"; SCHEDULER_LORA = "scheduler_lora"
    VIDEO_VAE = "video_vae"; AUDIO_VAE = "audio_vae"; SEGMENTATION = "segmentation"


class RecipeReadinessCheck(str, Enum):
    LOCAL_COMFYUI = "local_comfyui"; OFFICIAL_SDK = "official_sdk"
    DRY_RUN = "dry_run"; RETAINED_REPLAY = "retained_replay"
    OWNER_GRAPH = "owner_graph"; CONCEPT = "concept"


class RecipeConcurrencyPolicy(str, Enum):
    SINGLE_FLIGHT = "single_flight"; REPLAY_READ_ONLY = "replay_read_only"
    NOT_RUNNABLE = "not_runnable"


class RecipeCostState(str, Enum):
    LOCAL_NO_PROVIDER_CHARGE = "local_no_provider_charge"
    PROVIDER_ESTIMATE_UNAVAILABLE = "provider_estimate_unavailable"


class RecipeCategory(str, Enum):
    PRODUCTION = "production"; ADVANCED = "advanced"; CONCEPT = "concept"


_SAFE_ID = r"^[a-z0-9][a-z0-9._-]{0,127}$"; _SHA256 = r"^[0-9a-f]{64}$"
_FILENAME = r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,251}$"
_WINDOWS_PATH = re.compile(r"^[a-z]:[\\/]", re.IGNORECASE)
_CREDENTIAL_KEY = re.compile(
    r"(?:^|[_-])(?:api[_-]?key|token|secret|password|authorization|credential)(?:$|[_-])",
    re.IGNORECASE,
)
_OVERCERTAIN_COST = re.compile(r"\b(?:settled|invoice|exact|final|guaranteed)\b", re.IGNORECASE)


def _public_safe(value: object, context: str = "recipe manifest") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise RecipeManifestError(f"{context} object keys must be strings")
            if _CREDENTIAL_KEY.search(key):
                raise RecipeManifestError(f"{context} contains credential-like key: {key}")
            _public_safe(item, f"{context}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _public_safe(item, f"{context}[{index}]")
    elif isinstance(value, str):
        lowered = value.lower()
        unsafe = (
            "/users/" in lowered
            or "127.0.0.1" in lowered
            or "://" in value
            or value.startswith(("/", "~"))
            or value.startswith("../")
            or value.startswith("..\\")
            or "/../" in value
            or "\\..\\" in value
        )
        if not unsafe:
            unsafe = bool(_WINDOWS_PATH.fullmatch(value))
        if unsafe:
            raise RecipeManifestError(f"{context} contains a forbidden URL or local path")


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, validate_assignment=True)

    @classmethod
    def from_json(cls, payload: object) -> Any:
        try:
            return cls.model_validate(payload)
        except ValidationError as error:
            raise RecipeManifestError(str(error)) from error


class RecipeInputContract(_StrictModel):
    source_media_types: tuple[str, ...]
    reference_count: int = Field(ge=0, le=32)
    requires_rights_attestation: bool

    @field_validator("source_media_types")
    @classmethod
    def _media(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        pattern = r"[a-z0-9!#$&^_.+-]{1,63}/[a-z0-9!#$&^_.+-]{1,63}"
        if any(not re.fullmatch(pattern, item.lower()) for item in value):
            raise ValueError("invalid source media type")
        return value


class RecipeRuntimeContract(_StrictModel):
    role: RecipeRuntimeRole
    graph_sha256: str | None = Field(default=None, pattern=_SHA256)
    readiness_check: RecipeReadinessCheck
    concurrency_policy: RecipeConcurrencyPolicy

    @model_validator(mode="after")
    def _runtime(self) -> "RecipeRuntimeContract":
        compatible = {
            (RecipeRuntimeRole.DRY_RUN, RecipeReadinessCheck.DRY_RUN),
            (RecipeRuntimeRole.DRY_RUN, RecipeReadinessCheck.CONCEPT),
            (RecipeRuntimeRole.LOCAL_COMFYUI, RecipeReadinessCheck.LOCAL_COMFYUI),
            (RecipeRuntimeRole.LOCAL_COMFYUI, RecipeReadinessCheck.OWNER_GRAPH),
            (RecipeRuntimeRole.OFFICIAL_SDK, RecipeReadinessCheck.OFFICIAL_SDK),
            (RecipeRuntimeRole.RETAINED_REPLAY, RecipeReadinessCheck.RETAINED_REPLAY),
        }
        if (self.role, self.readiness_check) not in compatible:
            raise ValueError("runtime role and readiness check do not match")
        pinned = self.role in {RecipeRuntimeRole.LOCAL_COMFYUI, RecipeRuntimeRole.OFFICIAL_SDK}
        if pinned and self.graph_sha256 is None and self.readiness_check is not RecipeReadinessCheck.OWNER_GRAPH:
            raise ValueError("pinned runtime requires graph_sha256")
        if self.concurrency_policy is RecipeConcurrencyPolicy.NOT_RUNNABLE and self.role is not RecipeRuntimeRole.DRY_RUN:
            raise ValueError("non-runnable concepts must use the dry_run role")
        return self


class RecipeModelRequirement(_StrictModel):
    filename: str = Field(pattern=_FILENAME)
    role: RecipeModelRole


class RecipeCostPolicy(_StrictModel):
    state: RecipeCostState
    basis: str = Field(min_length=1, max_length=500)
    uncertainty: str = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def _cost(self) -> "RecipeCostPolicy":
        if _OVERCERTAIN_COST.search(self.basis) or _OVERCERTAIN_COST.search(self.uncertainty):
            raise ValueError("cost policy may not claim settled, exact, or final accuracy")
        return self


class RecipeReviewPolicy(_StrictModel):
    required: bool
    criteria: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _review(self) -> "RecipeReviewPolicy":
        if self.required and not self.criteria:
            raise ValueError("required review policy needs a criterion")
        if len(set(self.criteria)) != len(self.criteria):
            raise ValueError("review criteria must be unique")
        return self


class RecipePackageProvenance(_StrictModel):
    owner_approved: Literal[True]
    source: str = Field(min_length=1, max_length=500)
    license: str = Field(min_length=1, max_length=500)
    wording: str = Field(min_length=1, max_length=1000)


class RecipeManifest(_StrictModel):
    schema_version: int = Field(ge=1, le=1); recipe_id: str = Field(pattern=_SAFE_ID)
    version: str = Field(pattern=_SAFE_ID); category: RecipeCategory
    name: str = Field(min_length=1, max_length=160); summary: str = Field(min_length=1, max_length=300)
    description: str = Field(min_length=1, max_length=1000); model_label: str = Field(min_length=1, max_length=200)
    action: str = Field(min_length=1, max_length=80); badges: tuple[str, ...] = Field(min_length=1)
    input_contract: RecipeInputContract
    runtime: RecipeRuntimeContract
    models: tuple[RecipeModelRequirement, ...] = ()
    cost: RecipeCostPolicy
    review: RecipeReviewPolicy
    canonical_sha256: str = Field(pattern=_SHA256)

    @staticmethod
    def calculate_hash(payload: object) -> str:
        if not isinstance(payload, dict) or "canonical_sha256" not in payload:
            raise RecipeManifestError("recipe manifest requires canonical_sha256")
        content = dict(payload)
        del content["canonical_sha256"]
        canonical = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @model_validator(mode="before")
    @classmethod
    def _safety(cls, value: object) -> object:
        _public_safe(value)
        return value

    @model_validator(mode="after")
    def _manifest(self) -> "RecipeManifest":
        if self.category is RecipeCategory.CONCEPT and (
            self.runtime.concurrency_policy is not RecipeConcurrencyPolicy.NOT_RUNNABLE
            or self.action != "Roadmap"
        ):
            raise ValueError("concept recipes cannot expose a runnable action")
        if self.runtime.role is RecipeRuntimeRole.OFFICIAL_SDK and self.cost.state is not RecipeCostState.PROVIDER_ESTIMATE_UNAVAILABLE:
            raise ValueError("official SDK cost must remain an unavailable estimate")
        if len({(item.filename, item.role) for item in self.models}) != len(self.models):
            raise ValueError("model requirements must be unique")
        if self.canonical_sha256 != self.calculate_hash(self.model_dump(mode="json")):
            raise ValueError("canonical manifest hash does not match its content")
        return self

    def as_dict(self, *, include_hash: bool = True) -> dict[str, Any]:
        result = self.model_dump(mode="json")
        if not include_hash:
            result.pop("canonical_sha256")
        return result

    def to_json(self) -> str:
        return json.dumps(self.as_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class RecipePackage(_StrictModel):
    schema_version: int = Field(ge=1, le=1); package_id: str = Field(pattern=_SAFE_ID)
    version: str = Field(pattern=_SAFE_ID); shareability: Literal["private"]
    provenance: RecipePackageProvenance
    manifest: RecipeManifest

    @model_validator(mode="before")
    @classmethod
    def _safety(cls, value: object) -> object:
        _public_safe(value, "recipe package")
        return value

    def as_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    def to_json(self) -> str:
        return json.dumps(self.as_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
