# SPDX-License-Identifier: MIT
"""Durable, rights-gated resolution and authorization for joint H3 operations."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .casting_service import CastingService
from .joint_recast_graph import (
    JOINT_RECAST_GRAPH_PATH,
    JointRecastGraph,
    JointRecastGraphError,
    load_joint_recast_graph,
)
from .joint_recast_preparation import (
    JointRecastPreparation,
    JointRecastPreparationError,
)
from .m1_types import JointAttemptRecord, JointResolvedOperation, dto_json
from .studio_catalog import BUILTIN_MANIFESTS
from .scene_reference_service import SceneReferenceService
from .workspace_store import (
    AttemptConflictError,
    WorkspaceStore,
    WorkspaceStoreError,
)

_JOINT_RECIPE = next(
    item for item in BUILTIN_MANIFESTS
    if item.recipe_id == "multi-person-recast" and item.version == "v1"
)


class JointOperationServiceError(WorkspaceStoreError):
    """A joint operation cannot be resolved or authorized safely."""


class JointOperationService:
    """Resolve canonical multi-target facts without collapsing them into M1."""

    def __init__(self, store: WorkspaceStore, *, graph_path: Path = JOINT_RECAST_GRAPH_PATH) -> None:
        if not isinstance(store, WorkspaceStore):
            raise JointOperationServiceError("joint operation requires the active WorkspaceStore")
        self._store = store
        self._graph_path = graph_path

    def resolve(
        self,
        project_id: str,
        scene_revision_id: str,
        shot_id: str,
        cast_plan_asset_id: str,
        bundle_asset_id: str,
        seed: int,
        *,
        rights_attested: bool,
    ) -> JointResolvedOperation:
        """Validate protected inputs, then persist one idempotent semantic operation."""
        if rights_attested is not True:
            raise JointOperationServiceError(
                "joint operation resolution requires explicit rights attestation"
            )
        try:
            scene = self._store.get_scene_revision(project_id, scene_revision_id)
            if not any(shot.id == shot_id for shot in scene.shots):
                raise JointOperationServiceError("joint shot is not present in the scene")
            references = SceneReferenceService(self._store)
            bundle = references.load_bundle(project_id, bundle_asset_id)
            if (bundle.scene_revision_id, bundle.shot_id) != (scene_revision_id, shot_id):
                raise JointOperationServiceError("joint scene-reference bundle scope mismatch")
            if not bundle.execution_ready or bundle.human_inspection_state != "accepted":
                raise JointOperationServiceError(
                    "joint operation requires accepted human review and all-target rights"
                )
            if not all(record.state == "accepted" for record in bundle.rights_records):
                raise JointOperationServiceError("every joint target requires accepted rights")

            plan, plan_record = CastingService(self._store).load_plan(
                project_id,
                cast_plan_asset_id,
                scene_revision_id=scene_revision_id,
                shot_id=shot_id,
            )
            if plan_record.sha256 != bundle.cast_plan_sha256:
                raise JointOperationServiceError("joint cast plan no longer matches its bundle")
            self._validate_targets(plan.id, bundle, plan.targets)

            source_record = self._store.resolve_asset(scene.source.asset_id).record
            scene_reference_asset_id = references.scene_reference_asset_id(
                project_id, bundle_asset_id
            )
            prepared = JointRecastPreparation(self._store, graph_path=self._graph_path).prepare(
                plan,
                scene_reference_asset_id=scene_reference_asset_id,
                source_asset_id=scene.source.asset_id,
                seed=seed,
            )
            graph = load_joint_recast_graph(self._graph_path)
            graph.validate()
            self._validate_prepared(bundle, prepared, graph, seed)
        except (
            JointRecastGraphError,
            JointRecastPreparationError,
            WorkspaceStoreError,
            ValueError,
        ) as error:
            if isinstance(error, JointOperationServiceError):
                raise
            raise JointOperationServiceError(str(error)) from error

        operation = self._operation(
            project_id=project_id,
            scene_revision_id=scene_revision_id,
            shot_id=shot_id,
            targets=bundle.targets,
            cast_plan_asset_id=plan_record.asset_id,
            scene_reference_asset_id=scene_reference_asset_id,
            source_asset_id=scene.source.asset_id,
            bundle_asset_id=bundle_asset_id,
            cast_plan_sha256=plan_record.sha256,
            bundle_sha256=bundle.content_sha256,
            scene_reference_sha256=bundle.scene_reference_sha256,
            source_sha256=bundle.source_sha256,
            graph_sha256=bundle.graph_sha256,
            effective_graph_sha256=prepared.effective_graph_sha256,
            captions=prepared.captions,
            seed=seed,
        )
        return self._store.save_joint_operation(operation)

    def get(self, project_id: str, operation_id: str) -> JointResolvedOperation:
        """Read durable operation state; this method never authorizes or submits."""
        try:
            return self._store.get_joint_operation(project_id, operation_id)
        except WorkspaceStoreError as error:
            raise JointOperationServiceError(str(error)) from error

    def authorize(
        self,
        project_id: str,
        operation_id: str,
        client_request_id: str,
        backend_profile: str,
        *,
        consent: bool,
    ) -> tuple[JointAttemptRecord, bool]:
        """Record exactly one explicit backend authorization and no submission."""
        if consent is not True:
            raise JointOperationServiceError("joint authorization requires explicit consent")
        selected_backend = self._backend_profile(backend_profile)
        operation = self.get(project_id, operation_id)
        if selected_backend != operation.backend_profile:
            raise JointOperationServiceError("joint authorization backend does not match operation")
        try:
            return self._store.authorize_joint_attempt(
                operation, client_request_id, selected_backend
            )
        except AttemptConflictError:
            raise
        except WorkspaceStoreError as error:
            raise JointOperationServiceError(str(error)) from error

    def attempts(
        self, project_id: str, operation_id: str | None = None
    ) -> list[JointAttemptRecord]:
        """Return durable authorization status without side effects."""
        try:
            return self._store.list_joint_attempts(project_id, operation_id)
        except WorkspaceStoreError as error:
            raise JointOperationServiceError(str(error)) from error

    def _operation(self, **values: Any) -> JointResolvedOperation:
        public_targets = [dto_json(target) for target in values["targets"]]
        canonical_payload = {
            "schema_version": 1,
            "project_id": values["project_id"],
            "scene_revision_id": values["scene_revision_id"],
            "shot_id": values["shot_id"],
            "targets": public_targets,
            "cast_plan_sha256": values["cast_plan_sha256"],
            "bundle_sha256": values["bundle_sha256"],
            "scene_reference_sha256": values["scene_reference_sha256"],
            "source_sha256": values["source_sha256"],
            "graph_sha256": values["graph_sha256"],
            "recipe_manifest": {
                "recipe_id": _JOINT_RECIPE.recipe_id,
                "version": _JOINT_RECIPE.version,
                "canonical_sha256": _JOINT_RECIPE.canonical_sha256,
                "graph_sha256": _JOINT_RECIPE.runtime.graph_sha256,
            },
            "effective_graph_sha256": values["effective_graph_sha256"],
            "captions": list(values["captions"]),
            "seed": values["seed"],
            "backend_profile": "joint_sdk_v1",
            "rights_attested": True,
        }
        canonical_json = json.dumps(
            canonical_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        fingerprint = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
        return JointResolvedOperation(
            id="jo_" + fingerprint[:32], canonical_json=canonical_json,
            fingerprint=fingerprint, backend_profile="joint_sdk_v1", rights_attested=True,
            **values,
        )

    @staticmethod
    def _backend_profile(value: str) -> str:
        if value == "joint_sdk_v1":
            return value
        if value == "sdk":
            return "joint_sdk_v1"
        raise JointOperationServiceError("joint operations support only the SDK backend")

    @staticmethod
    def _validate_targets(
        plan_id: str, bundle: Any, plan_targets: tuple[Any, ...]
    ) -> None:
        if plan_id != bundle.cast_plan_id or len(plan_targets) != len(bundle.targets):
            raise JointOperationServiceError("joint cast-plan target set does not match bundle")
        for plan_target, bound_target in zip(plan_targets, bundle.targets, strict=True):
            if (
                plan_target.id != bound_target.target_id
                or plan_target.source_track_id != bound_target.source_track_id
                or plan_target.character_version != (
                    bound_target.replacement_character_id,
                    bound_target.replacement_character_version,
                )
                or plan_target.reference_hashes != bound_target.reference_hashes
            ):
                raise JointOperationServiceError(
                    "joint cast-plan target assignment does not match bundle"
                )

    @staticmethod
    def _validate_prepared(
        bundle: Any, prepared: Any, graph: JointRecastGraph, seed: int
    ) -> None:
        expected_captions = tuple(target.replacement_caption for target in bundle.targets)
        expected_effective = graph.effective_hash(
            captions=prepared.captions,
            source_sha256=bundle.source_sha256,
            scene_reference_sha256=bundle.scene_reference_sha256,
            seed=seed,
        )
        if (
            prepared.graph_sha256 != bundle.graph_sha256
            or prepared.graph_sha256 != graph.sha256
            or prepared.effective_graph_sha256 != expected_effective
            or prepared.source_sha256 != bundle.source_sha256
            or prepared.scene_reference_sha256 != bundle.scene_reference_sha256
            or prepared.captions != expected_captions
            or prepared.target_count != len(bundle.targets)
        ):
            raise JointOperationServiceError(
                "joint preparation does not reproduce the accepted scene-reference bundle"
            )
