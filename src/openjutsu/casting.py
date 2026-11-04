# SPDX-License-Identifier: MIT
"""Public casting-plan evidence without local paths or asset identifiers."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from .m1_types import CastPlan, SceneRevision, SourcePersonTrack, dto_json

CASTING_NOT_QUALIFIED_MESSAGE = (
    "the pinned offline recipe is qualified only for exactly one largest-person target; "
    "multi-target or explicit-mask casting is durable metadata only"
)


def _plan_digest(plan: CastPlan) -> str:
    return hashlib.sha256(plan.to_json().encode("utf-8")).hexdigest()


def execution_qualified(plan: CastPlan) -> bool:
    """Return whether the currently pinned graph can execute the complete plan."""
    return len(plan.targets) == 1 and plan.tracks[0].selection == "largest_person"


def casting_evidence(plan: CastPlan, plan_sha256: str) -> dict[str, Any]:
    """Project only the semantics a reviewer needs to reproduce a cast plan."""
    if not isinstance(plan, CastPlan):
        raise ValueError("casting evidence requires a typed CastPlan")
    track_by_id = {track.id: track for track in plan.tracks}
    qualified = execution_qualified(plan)
    return {
        "plan_id": plan.id,
        "plan_sha256": plan_sha256,
        "plan_content_sha256": _plan_digest(plan),
        "target_count": len(plan.targets),
        "plan_complete": True,
        "execution_qualified": qualified,
        "multi_person_qualified": False,
        "targets": [{
            "target_id": target.id,
            "source_track_id": target.source_track_id,
            "character_version": list(target.character_version),
            "reference_hashes": list(target.reference_hashes),
            "selection": track_by_id[target.source_track_id].selection,
            "source_range": dto_json(track_by_id[target.source_track_id].source_range),
            "mask_declared": track_by_id[target.source_track_id].mask_asset_id is not None,
            "readiness": {
                "metadata_complete": True,
                "execution_qualified": qualified,
            },
        } for target in plan.targets],
    }


def validate_plan_scope(
    plan: CastPlan,
    *,
    project_id: str,
    scene: SceneRevision,
    shot_id: str,
) -> tuple[SourcePersonTrack, ...]:
    """Validate all immutable plan tracks for one project, scene, and shot."""
    if not isinstance(plan, CastPlan):
        raise ValueError("cast plan must be a typed CastPlan")
    if plan.project_id != project_id or plan.scene_revision_id != scene.id or plan.shot_id != shot_id:
        raise ValueError("cast plan project, scene, or shot scope does not match the operation")
    shot = next((item for item in scene.shots if item.id == shot_id), None)
    if shot is None:
        raise ValueError("cast plan shot is not present in the scene revision")
    for track in plan.tracks:
        if track.source_range != shot.source_range:
            raise ValueError("every source-person track must exactly match its qualified shot range")
    return plan.tracks


def canonical_plan_bytes(plan: CastPlan) -> bytes:
    return (json.dumps(dto_json(plan), sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
