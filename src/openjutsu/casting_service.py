# SPDX-License-Identifier: MIT
"""Ownership and integrity validation for explicit managed cast plans."""
from __future__ import annotations

import io

from .casting import (
    CASTING_NOT_QUALIFIED_MESSAGE,
    canonical_plan_bytes,
    execution_qualified,
    validate_plan_scope,
)
from .m1_types import CastPlan
from .workspace_store import AssetIntegrityError, AssetRecord, WorkspaceStore, WorkspaceStoreError


class CastingPlanError(WorkspaceStoreError):
    """A cast plan is malformed or outside the current managed scope."""


class CastingNotQualifiedError(CastingPlanError):
    """Durable cast metadata is outside the pinned graph's execution scope."""


class CastingService:
    def __init__(self, store: WorkspaceStore) -> None:
        if not isinstance(store, WorkspaceStore):
            raise WorkspaceStoreError("casting service requires the active WorkspaceStore")
        self._store = store

    def _scope(self, project_id: str, scene_revision_id: str, shot_id: str):
        project = self._store.get_project(project_id)
        scene = self._store.get_scene_revision(project.project_id, scene_revision_id)
        return project, scene, shot_id

    def validate(
        self,
        plan: CastPlan,
        *,
        project_id: str,
        scene_revision_id: str,
        shot_id: str,
        expected_character_version: tuple[str, int] | None = None,
    ) -> tuple[CastPlan, AssetRecord | None]:
        if not isinstance(plan, CastPlan):
            raise CastingPlanError("cast plan must be a typed CastPlan")
        project, scene, shot_id = self._scope(project_id, scene_revision_id, shot_id)
        try:
            tracks = validate_plan_scope(
                plan, project_id=project.project_id, scene=scene, shot_id=shot_id
            )
        except ValueError as error:
            raise CastingPlanError(str(error)) from error

        mask_records: list[AssetRecord] = []
        for target in plan.targets:
            try:
                character = self._store.get_character_version(*target.character_version)
            except WorkspaceStoreError as error:
                raise CastingPlanError("cast plan character version is unavailable") from error
            if len(character.reference_asset_ids) != 2:
                raise CastingPlanError("the current managed path requires two ordered references")
            actual_hashes: list[str] = []
            for expected_role, asset_id in zip(
                ("reference_1", "reference_2"), character.reference_asset_ids, strict=True
            ):
                try:
                    record = self._store.resolve_asset(asset_id).record
                except AssetIntegrityError as error:
                    raise CastingPlanError("cast plan reference bytes changed") from error
                except WorkspaceStoreError as error:
                    raise CastingPlanError("cast plan reference is unavailable") from error
                if (
                    record.project_id != project.project_id
                    or not record.protected
                    or record.role != expected_role
                ):
                    raise CastingPlanError("cast plan reference is not protected and project-owned")
                actual_hashes.append(record.sha256)
            if tuple(actual_hashes) != target.reference_hashes:
                raise CastingPlanError(
                    "cast target ordered reference hashes do not match its character version"
                )

        for track in tracks:
            if track.mask_asset_id is None:
                continue
            try:
                mask_record = self._store.resolve_asset(track.mask_asset_id).record
            except AssetIntegrityError as error:
                raise CastingPlanError("cast plan mask bytes changed") from error
            except WorkspaceStoreError as error:
                raise CastingPlanError("cast plan mask is unavailable") from error
            if (
                mask_record.project_id != project.project_id
                or not mask_record.protected
                or mask_record.role != "person_mask"
            ):
                raise CastingPlanError("cast plan mask is not protected and project-owned")
            mask_records.append(mask_record)

        if expected_character_version is not None:
            if not execution_qualified(plan):
                raise CastingNotQualifiedError(
                    f"CASTING_NOT_QUALIFIED: {CASTING_NOT_QUALIFIED_MESSAGE}"
                )
            target = plan.targets[0]
            if target.character_version != expected_character_version:
                raise CastingPlanError(
                    "cast plan character version does not match the resolved replacement"
                )
        return plan, mask_records[0] if mask_records else None

    def create_plan(self, plan: CastPlan) -> AssetRecord:
        plan, _mask = self.validate(
            plan,
            project_id=plan.project_id,
            scene_revision_id=plan.scene_revision_id,
            shot_id=plan.shot_id,
        )
        return self._store.stage_asset(
            plan.project_id,
            "cast-plan.json",
            io.BytesIO(canonical_plan_bytes(plan)),
            role="cast_plan",
            protected=True,
        )

    def load_plan(
        self,
        project_id: str,
        asset_id: str,
        *,
        scene_revision_id: str | None = None,
        shot_id: str | None = None,
        expected_character_version: tuple[str, int] | None = None,
    ) -> tuple[CastPlan, AssetRecord]:
        try:
            resolved = self._store.resolve_asset(asset_id)
        except AssetIntegrityError as error:
            raise CastingPlanError("cast plan bytes changed") from error
        record = resolved.record
        if (
            record.project_id != project_id
            or not record.protected
            or record.role != "cast_plan"
        ):
            raise CastingPlanError("cast plan asset is not protected and project-owned")
        try:
            plan = CastPlan.from_json(resolved.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as error:
            raise CastingPlanError("cast plan asset is malformed") from error
        if canonical_plan_bytes(plan) != resolved.path.read_bytes():
            raise CastingPlanError("cast plan asset is not canonical")
        if scene_revision_id is not None and shot_id is not None:
            self.validate(
                plan,
                project_id=project_id,
                scene_revision_id=scene_revision_id,
                shot_id=shot_id,
                expected_character_version=expected_character_version,
            )
        return plan, record
