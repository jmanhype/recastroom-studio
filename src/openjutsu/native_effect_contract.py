# SPDX-License-Identifier: MIT
"""Bounded import-time contract for the local whole-frame effect recipe."""
from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, model_validator

from .m1_types import Readiness, SceneRevision, Timebase
from .native_effect import NATIVE_ALLOWLIST_VERSION, NATIVE_EFFECT_MANIFEST, NativeEffectPreset, PixelRegion
from .recipe_manifest import RecipeManifest


class NativeEffectContractError(ValueError):
    """A recipe cannot become the bounded native-effect contract."""


class NativeEffectContract(BaseModel):
    """Immutable projection of the one validated whole-frame recipe package."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal[1]; family: Literal["whole_frame_look"]
    recipe_id: StrictStr = Field(min_length=1, max_length=128)
    recipe_version: StrictStr = Field(min_length=1, max_length=128)
    manifest_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    input_media_types: tuple[StrictStr, ...] = Field(min_length=1)
    requires_rights_attestation: StrictBool
    allowed_presets: tuple[NativeEffectPreset, ...] = Field(min_length=1)
    region_policy: Literal["exact_source_dimensions"]; runtime_role: Literal["dry_run"]
    allowlist_version: StrictStr = Field(min_length=1, max_length=128)
    contract_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")

    @staticmethod
    def calculate_hash(payload: object) -> str:
        if not isinstance(payload, dict) or "contract_sha256" not in payload:
            raise NativeEffectContractError("native effect contract requires contract_sha256")
        content = dict(payload)
        del content["contract_sha256"]
        canonical = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @model_validator(mode="after")
    def _contract(self) -> "NativeEffectContract":
        if self.contract_sha256 != self.calculate_hash(self.model_dump(mode="json")):
            raise ValueError("native effect contract hash does not match its content")
        if len(set(self.allowed_presets)) != len(self.allowed_presets):
            raise ValueError("native effect presets must be unique")
        return self

    @classmethod
    def from_recipe(cls, manifest: RecipeManifest) -> "NativeEffectContract":
        if not isinstance(manifest, RecipeManifest):
            raise NativeEffectContractError("native effect contract requires a typed RecipeManifest")
        if manifest != NATIVE_EFFECT_MANIFEST:
            raise NativeEffectContractError("recipe is not the pinned whole_frame_look recipe")
        payload: dict[str, object] = {
            "schema_version": 1, "family": "whole_frame_look",
            "recipe_id": manifest.recipe_id, "recipe_version": manifest.version,
            "manifest_sha256": manifest.canonical_sha256,
            "input_media_types": tuple(manifest.input_contract.source_media_types),
            "requires_rights_attestation": manifest.input_contract.requires_rights_attestation,
            "allowed_presets": tuple(NativeEffectPreset),
            "region_policy": "exact_source_dimensions", "runtime_role": manifest.runtime.role.value,
            "allowlist_version": NATIVE_ALLOWLIST_VERSION,
            "contract_sha256": "0" * 64,
        }
        payload["contract_sha256"] = cls.calculate_hash(payload)
        return cls.model_validate(payload)

    def as_dict(self) -> dict[str, object]:
        return self.model_dump(mode="json")

    def to_json(self) -> str:
        return json.dumps(self.as_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _ready(ready: bool, code: str, detail: str) -> Readiness:
    return Readiness(ready, code, detail)


def _exact_int(facts: Mapping[str, object], key: str) -> int | None:
    value = facts.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def validate_effect_compatibility(
    contract: NativeEffectContract,
    scene: SceneRevision,
    source_facts: Mapping[str, object],
    region: PixelRegion,
) -> Readiness:
    """Compare immutable contract demands with measured scene facts, without side effects."""
    if not isinstance(contract, NativeEffectContract):
        return _ready(False, "invalid_contract", "A validated native effect contract is required.")
    if not isinstance(scene, SceneRevision):
        return _ready(False, "invalid_scene", "A frozen scene revision is required.")
    if not isinstance(source_facts, Mapping) or not isinstance(region, PixelRegion):
        return _ready(False, "invalid_facts", "Measured source facts and a typed region are required.")
    if not any(shot.kind == "render" for shot in scene.shots):
        return _ready(False, "scene_has_no_render_shot", "The frozen scene has no render shot.")

    project_id = source_facts.get("project_id")
    asset_id = source_facts.get("asset_id")
    source_sha256 = source_facts.get("sha256")
    if (project_id, asset_id, source_sha256) != (
        scene.project_id, scene.source.asset_id, scene.source.sha256
    ):
        return _ready(False, "source_scope_mismatch", "Measured facts do not own the frozen scene source.")

    width = _exact_int(source_facts, "width")
    height = _exact_int(source_facts, "height")
    frame_count = _exact_int(source_facts, "frame_count")
    if None in (width, height) or width is None or height is None or width < 1 or height < 1:
        return _ready(False, "invalid_dimensions", "Measured source dimensions are invalid.")
    if frame_count is None or frame_count != scene.source.frame_count:
        return _ready(False, "frame_count_mismatch", "Measured frame count differs from the frozen scene.")

    try:
        timing = source_facts.get("timebase")
        timebase = Timebase.from_json(timing)
    except (TypeError, ValueError):
        return _ready(False, "invalid_timebase", "Measured source timing is invalid.")
    if timebase != scene.source.timebase:
        return _ready(False, "timebase_mismatch", "Measured timing differs from the frozen scene.")
    if source_facts.get("cfr") is not True:
        return _ready(False, "source_not_cfr", "The measured source is not constant frame rate.")

    media_type = source_facts.get("media_type")
    if media_type not in contract.input_media_types:
        return _ready(False, "media_type_mismatch", "The measured source media type is not accepted.")
    if region != PixelRegion(x=0, y=0, width=width, height=height):
        return _ready(False, "region_mismatch", "The whole-frame region does not match measured dimensions.")
    return _ready(True, "native_effect_compatible",
                  "Validated contract matches the frozen source and exact whole-frame region.")
