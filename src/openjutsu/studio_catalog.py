# SPDX-License-Identifier: MIT
from __future__ import annotations

from typing import Any, Iterable, Mapping

from .recipe_manifest import RecipeManifest
from .recipe_manifest_service import evaluate_recipe_readiness


def _manifest(payload: dict[str, Any]) -> RecipeManifest:
    value = dict(payload)
    value["canonical_sha256"] = RecipeManifest.calculate_hash(
        {**payload, "canonical_sha256": "0" * 64}
    )
    return RecipeManifest.from_json(value)


def _model(filename: str, role: str) -> dict[str, str]:
    return {"filename": filename, "role": role}


_ONE_PERSON_MODELS = (
    _model("minimax_h3_ref2va_pruned_int8_convrot.safetensors", "video_generator"),
    _model("qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors", "text_vision_encoder"),
    _model("minimax_h3_character_swap_v1.1_ref2va_fro.safetensors", "character_swap_lora"),
    _model("minimax_h3_dmd_ref2va_8step_turbo_pruned.safetensors", "scheduler_lora"),
    _model("minimax_h3_video_vae_fp16.safetensors", "video_vae"),
    _model("minimax_h3_audio_vae_fp32.safetensors", "audio_vae"),
    _model("sam3.1_multiplex_fp16.safetensors", "segmentation"),
)

_JOINT_MODELS = (
    _model("minimax_h3_ref2va_pruned_int8_convrot.safetensors", "video_generator"),
    _model("qwen3vl_32b_minimax_h3_int8_convrot.safetensors", "text_vision_encoder"),
    _model("minimax_h3_character_swap_v1.0_ref2va_r64_gl.safetensors", "character_swap_lora"),
    _model("minimax_h3_video_vae_fp16.safetensors", "video_vae"),
    _model("minimax_h3_audio_vae_fp32.safetensors", "audio_vae"),
)


BUILTIN_MANIFESTS: tuple[RecipeManifest, ...] = (
    _manifest({
        "schema_version": 1,
        "recipe_id": "recast-room",
        "version": "v1",
        "name": "Recast Room",
        "summary": "Prepare a source-aligned recast.",
        "description": "Condition a one-person continuous dialogue shot on the source take and new reference, then review the paired result manually.",
        "category": "production",
        "model_label": "MiniMax H3 Ref2VA",
        "action": "Open workflow",
        "badges": ["Character Swap v1.1", "SAM 3.1", "Source audio"],
        "input_contract": {"source_media_types": ["video/mp4"], "reference_count": 2, "requires_rights_attestation": True},
        "runtime": {"role": "local_comfyui", "graph_sha256": "79fa70d6b9d3e13852e179cff6f9a3aa36637a8543c600c36517be1b4a2d1a58", "readiness_check": "local_comfyui", "concurrency_policy": "single_flight"},
        "models": list(_ONE_PERSON_MODELS),
        "cost": {"state": "local_no_provider_charge", "basis": "Self-hosted runtime and local review; catalog readiness does not execute a model.", "uncertainty": "Local hardware and queue duration vary; no monetary amount is estimated."},
        "review": {"required": True, "criteria": ["Source likeness rights", "Replacement consent", "Manual keeper review"]},
    }),
    _manifest({
        "schema_version": 1,
        "recipe_id": "multi-person-recast",
        "version": "v1",
        "name": "Multi-Person Recast",
        "summary": "More cast. Same boundaries.",
        "description": "Assign separate references, masks, permission records, and QC reports to up to three performers in one source take.",
        "category": "production",
        "model_label": "MiniMax H3 joint engine",
        "action": "Open workflow",
        "badges": ["Per-person consent", "Per-person QC", "Three-person capable"],
        "input_contract": {"source_media_types": ["video/mp4"], "reference_count": 6, "requires_rights_attestation": True},
        "runtime": {"role": "official_sdk", "graph_sha256": "b5dcd37a5f70546ee1e142ff473c3bac251308b0bba936fb31c41982978734b3", "readiness_check": "official_sdk", "concurrency_policy": "single_flight"},
        "models": list(_JOINT_MODELS),
        "cost": {"state": "provider_estimate_unavailable", "basis": "No estimate is published here; owner-specific deployment usage must be reviewed before consent.", "uncertainty": "Usage and provider pricing can change; no billed amount is known until the owner settles it separately."},
        "review": {"required": True, "criteria": ["Per-target rights record", "Per-target QC", "Manual keeper review"]},
    }),
    _manifest({
        "schema_version": 1,
        "recipe_id": "custom-recast",
        "version": "v1",
        "name": "Custom Recast Workflow",
        "summary": "Bring your own RecastRoom-compatible graph.",
        "description": "Import a RecastRoom-compatible Comfy API workflow and run it through the same permission checkpoint, preflight, review, and artifact path.",
        "category": "advanced",
        "model_label": "Your MiniMax H3 workflow",
        "action": "Import JSON",
        "badges": ["Comfy API format", "Pinned inputs", "Permission checkpoint"],
        "input_contract": {"source_media_types": ["application/json"], "reference_count": 0, "requires_rights_attestation": True},
        "runtime": {"role": "local_comfyui", "graph_sha256": None, "readiness_check": "owner_graph", "concurrency_policy": "single_flight"},
        "models": [],
        "cost": {"state": "local_no_provider_charge", "basis": "Owner-hosted graph and runtime; readiness checks do not execute it.", "uncertainty": "Requirements depend on the pinned graph; no monetary amount is estimated."},
        "review": {"required": True, "criteria": ["Graph compatibility", "Manual keeper review"]},
    }),
)


def _concept(recipe_id: str, name: str, summary: str, description: str, model: str,
             badges: list[str]) -> RecipeManifest:
    return _manifest({
        "schema_version": 1,
        "recipe_id": recipe_id,
        "version": "v1",
        "name": name,
        "summary": summary,
        "description": description,
        "category": "concept",
        "model_label": model,
        "action": "Roadmap",
        "badges": badges,
        "input_contract": {"source_media_types": [], "reference_count": 0, "requires_rights_attestation": False},
        "runtime": {"role": "dry_run", "graph_sha256": None, "readiness_check": "concept", "concurrency_policy": "not_runnable"},
        "models": [],
        "cost": {"state": "local_no_provider_charge", "basis": "Concept metadata only; the catalog performs no work.", "uncertainty": "No execution duration or monetary amount exists for this concept."},
        "review": {"required": False, "criteria": []},
    })


BUILTIN_MANIFESTS += (
    _concept(
        "studio-queue", "Studio Queue", "Take-level production state.",
        "A planned queue for take history, rerenders, provenance, and review status across a production.",
        "Planned", ["Take provenance", "Rerender control", "Not in this release"],
    ),
    _concept(
        "cinematic-camera", "Cinematic Camera", "Direct lens, light, and movement.",
        "A planned studio lane for camera-language presets on a selected shot.",
        "Planned", ["Not in this release"],
    ),
    _concept(
        "re-shoot", "Re-Shoot", "New angle. Same moment.",
        "A planned lane for preserving a performance while changing viewpoint.",
        "Planned", ["Not in this release"],
    ),
    _concept(
        "vfx-presets", "VFX Presets", "One take. Many looks.",
        "A planned lane for reusable, remixable visual-effect recipes.",
        "Planned", ["Not in this release"],
    ),
)

BUILTIN_RECIPE_IDENTITIES = frozenset(
    (item.recipe_id, item.version) for item in BUILTIN_MANIFESTS
)


def _status(category: str) -> str:
    return {"production": "Production", "advanced": "Advanced", "concept": "Concept"}[category]


def typed_catalog(
    readiness_by_role: Mapping[object, object] | None = None,
    project_manifests: Iterable[RecipeManifest] = (),
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for source, manifest in (
        *(("built_in", item) for item in BUILTIN_MANIFESTS),
        *(("project", item) for item in project_manifests),
    ):
        readiness = evaluate_recipe_readiness(manifest, readiness_by_role)
        result.append({
            **manifest.as_dict(),
            "id": manifest.recipe_id,
            "status": _status(manifest.category.value),
            "source": source,
            "runnable": readiness.ready,
            "available": readiness.ready,
            "availability_reason": readiness.detail,
            "readiness_code": readiness.code,
            "action": None if manifest.category.value == "concept" else manifest.action,
        })
    return result


def catalog(
    readiness_by_role: Mapping[object, object] | None = None,
    project_manifests: Iterable[RecipeManifest] = (),
) -> dict[str, Any]:
    return {
        "studio": {
            "name": "RecastRoom Studio",
            "tagline": "An open creative workspace for performance-preserving video workflows.",
        },
        "workflows": [
            {
                "id": item["id"],
                "name": item["name"],
                "status": item["status"],
                "summary": item["summary"],
                "description": item["description"],
                "model": item["model_label"],
                "available": item["available"],
                "action": item["action"] or "Roadmap",
                "badges": item["badges"],
                "availability_reason": item["availability_reason"],
            }
            for item in typed_catalog(readiness_by_role, project_manifests)
        ],
    }
