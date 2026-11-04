# SPDX-License-Identifier: MIT
"""Append-only per-target human QC for joint multi-person operations."""
from __future__ import annotations

from openjutsu.m1_types import (
    JointAudioEvidence,
    MultiPersonQcReport,
    TargetQcRecord,
)
from openjutsu.workspace_store import WorkspaceStore, WorkspaceStoreError


class TargetQcServiceError(WorkspaceStoreError):
    """A per-target QC report could not be derived safely."""


class TargetQcService:
    """Validate target scope and derive the latest public-safe QC state."""

    def __init__(self, store: WorkspaceStore) -> None:
        if not isinstance(store, WorkspaceStore):
            raise TypeError("active WorkspaceStore required")
        self._store = store

    def append(
        self,
        project_id: str,
        joint_operation_id: str,
        target_id: str,
        payload: TargetQcRecord,
    ) -> TargetQcRecord:
        expected_scope = (project_id, joint_operation_id, target_id)
        actual_scope = (
            payload.project_id,
            payload.joint_operation_id,
            payload.target_id,
        )
        if actual_scope != expected_scope:
            raise TargetQcServiceError("target QC scope does not match its request")
        return self._store.append_joint_target_qc(payload)

    def set_audio(
        self,
        project_id: str,
        joint_operation_id: str,
        evidence: JointAudioEvidence,
    ) -> JointAudioEvidence:
        return self._store.set_joint_audio_evidence(
            project_id, joint_operation_id, evidence
        )

    def report(
        self, project_id: str, joint_operation_id: str
    ) -> MultiPersonQcReport:
        operation = self._store.get_joint_operation(project_id, joint_operation_id)
        output = self._store.get_joint_output_for_operation(
            project_id, joint_operation_id
        )
        history = self._store.list_joint_target_qc(project_id, joint_operation_id)
        latest: dict[str, TargetQcRecord] = {}
        for record in history:
            latest[record.target_id] = record
        target_ids = tuple(target.target_id for target in operation.targets)
        incomplete = tuple(
            target_id for target_id in target_ids
            if latest.get(target_id) is None
            or latest[target_id].output_sha256 != output.output_sha256
            or latest[target_id].overall_verdict != "pass"
        )
        try:
            audio = self._store.get_joint_audio_evidence(
                project_id, joint_operation_id
            )
        except WorkspaceStoreError:
            audio = None
        ordered_records = tuple(latest[target_id] for target_id in target_ids if target_id in latest)
        return MultiPersonQcReport(
            schema_version=1,
            project_id=project_id,
            joint_operation_id=joint_operation_id,
            output_sha256=output.output_sha256,
            status="complete" if not incomplete else "incomplete",
            incomplete_target_ids=incomplete,
            records=ordered_records,
            audio=audio,
        )
