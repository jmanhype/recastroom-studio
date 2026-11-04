# SPDX-License-Identifier: MIT
"""Offline, no-spend preparation of managed joint H3 Recast inputs."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .casting_service import CastingService
from .joint_recast_graph import (
    JOINT_RECAST_GRAPH_PATH,
    JointRecastGraphError,
    load_joint_recast_graph,
)
from .m1_types import CastPlan
from .workspace_store import AssetRecord, WorkspaceStore, WorkspaceStoreError


_HASH = re.compile(r"[0-9a-f]{64}\Z")
_UPSTREAM_CAPTION = re.compile(
    r"^\s*(.+?)\s+(?:becomes|turns into|->|→|=)\s+(.+?)[\s.]*$",
    re.IGNORECASE | re.DOTALL,
)


class JointRecastPreparationError(WorkspaceStoreError):
    """A joint graph preflight cannot safely expose prepared facts."""


@dataclass(frozen=True, slots=True)
class JointPreparedInputs:
    """Public, path-free prepared facts; no graph or provider attempt is included."""

    graph_sha256: str
    effective_graph_sha256: str
    captions: tuple[str, ...]
    target_count: int
    scene_reference_sha256: str
    source_sha256: str
    execution_qualified: bool

    def __post_init__(self) -> None:
        if self.execution_qualified is not False:
            raise ValueError("offline joint preparation cannot be execution-qualified")
        if not 2 <= self.target_count <= 3:
            raise ValueError("joint preparation requires two or three targets")
        if len(self.captions) != self.target_count:
            raise ValueError("joint captions must match the target count")
        for caption in self.captions:
            if not isinstance(caption, str) or not _UPSTREAM_CAPTION.fullmatch(caption):
                raise ValueError("joint captions must use the upstream sentence form")
        for name in ("graph_sha256", "effective_graph_sha256",
                     "scene_reference_sha256", "source_sha256"):
            value = getattr(self, name)
            if not isinstance(value, str) or _HASH.fullmatch(value) is None:
                raise ValueError(f"{name} must be a lowercase SHA-256 value")

    def public_json(self) -> dict[str, Any]:
        """Serialize only public preflight facts."""
        return asdict(self) | {"captions": list(self.captions), "execution_qualified": False}


class JointRecastPreparation:
    """Build typed joint captions from protected store records, never provider jobs."""

    def __init__(
        self,
        store: WorkspaceStore,
        *,
        graph_path: Path = JOINT_RECAST_GRAPH_PATH,
    ) -> None:
        if not isinstance(store, WorkspaceStore):
            raise JointRecastPreparationError(
                "joint preparation requires the active WorkspaceStore"
            )
        self._store = store
        self._graph_path = graph_path

    def prepare(
        self,
        plan: CastPlan,
        scene_reference_asset_id: str,
        source_asset_id: str,
        seed: int,
    ) -> JointPreparedInputs:
        """Validate all managed ownership and return offline semantic facts only."""
        if not isinstance(plan, CastPlan):
            raise JointRecastPreparationError("joint preparation requires a typed CastPlan")
        if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed < 2**63:
            raise JointRecastPreparationError("joint seed is outside the pinned graph range")
        try:
            graph = load_joint_recast_graph(self._graph_path)
            graph.validate()
            CastingService(self._store).validate(
                plan,
                project_id=plan.project_id,
                scene_revision_id=plan.scene_revision_id,
                shot_id=plan.shot_id,
            )
        except (JointRecastGraphError, WorkspaceStoreError, ValueError) as error:
            if isinstance(error, JointRecastPreparationError):
                raise
            raise JointRecastPreparationError(str(error)) from error

        captions = self._captions(plan)
        source = self._protected_asset(
            plan.project_id, source_asset_id, "source", "joint source"
        )
        scene = self._protected_asset(
            plan.project_id,
            scene_reference_asset_id,
            "joint_scene_reference",
            "joint scene reference",
        )
        if source.asset_id == scene.asset_id or source.sha256 == scene.sha256:
            raise JointRecastPreparationError(
                "joint source and scene-reference assets must be distinct"
            )
        effective_hash = graph.effective_hash(
            captions=captions,
            source_sha256=source.sha256,
            scene_reference_sha256=scene.sha256,
            seed=seed,
        )
        return JointPreparedInputs(
            graph_sha256=graph.sha256,
            effective_graph_sha256=effective_hash,
            captions=captions,
            target_count=len(plan.targets),
            scene_reference_sha256=scene.sha256,
            source_sha256=source.sha256,
            execution_qualified=False,
        )

    def _captions(self, plan: CastPlan) -> tuple[str, ...]:
        if not 2 <= len(plan.targets) <= 3:
            raise JointRecastPreparationError(
                "joint H3 preparation requires two or three complete targets"
            )
        track_ids = [track.id for track in plan.tracks]
        target_track_ids = [target.source_track_id for target in plan.targets]
        if target_track_ids != track_ids:
            raise JointRecastPreparationError(
                "joint targets must preserve left-to-right source-track order"
            )
        by_track = {target.source_track_id: target for target in plan.targets}
        captions: list[str] = []
        for track in plan.tracks:
            target = by_track[track.id]
            try:
                character = self._store.get_character_version(*target.character_version)
            except WorkspaceStoreError as error:
                raise JointRecastPreparationError(
                    "joint replacement description is unavailable"
                ) from error
            replacement = character.description.strip() or character.name.strip()
            if not replacement:
                raise JointRecastPreparationError(
                    "joint replacement target has no public description"
                )
            captions.append(f"{track.id} becomes {replacement}")
        return tuple(captions)

    def _protected_asset(
        self, project_id: str, asset_id: str, role: str, label: str
    ) -> AssetRecord:
        try:
            record = self._store.resolve_asset(asset_id).record
        except WorkspaceStoreError as error:
            raise JointRecastPreparationError(f"{label} asset is unavailable") from error
        if (
            record.project_id != project_id
            or not record.protected
            or record.role != role
        ):
            raise JointRecastPreparationError(
                f"{label} asset must be protected and project-owned"
            )
        return record
