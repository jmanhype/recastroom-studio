# SPDX-License-Identifier: MIT
"""Canonical public-safe provenance packs for completed joint operations."""
from __future__ import annotations

from dataclasses import replace

from openjutsu.joint_sdk_runner import JOINT_UPSTREAM, JOINT_UPSTREAM_COMMIT, JOINT_UPSTREAM_LICENSE
from openjutsu.m1_types import (
    JointUpstreamEvidence,
    MultiPersonProvenancePack,
    dto_json,
)
from openjutsu.target_qc_service import TargetQcService, TargetQcServiceError
from openjutsu.workspace_store import WorkspaceStore, WorkspaceStoreError


RIGHTS_WORDING = (
    "Operator attestation recorded source-performer authority and replacement-likeness "
    "consent for every target. Provenance is not legal verification."
)


class ProvenancePackError(WorkspaceStoreError):
    """A canonical provenance pack is unavailable or incomplete."""


def build_multi_person_pack(
    store: WorkspaceStore,
    project_id: str,
    joint_operation_id: str,
) -> MultiPersonProvenancePack:
    """Build and persist one pack only after complete measured human QC."""
    try:
        operation = store.get_joint_operation(project_id, joint_operation_id)
        output = store.get_joint_output_for_operation(project_id, joint_operation_id)
        audio = store.get_joint_audio_evidence(project_id, joint_operation_id)
        report = TargetQcService(store).report(project_id, joint_operation_id)
        if report.status != "complete" or report.audio != audio:
            raise ProvenancePackError("complete measured per-target QC is required")
        attempt = next(
            item for item in store.list_joint_attempts(project_id, joint_operation_id)
            if item.id == output.attempt_id
        )
        provisional = MultiPersonProvenancePack(
            schema_version=1,
            project_id=project_id,
            joint_operation_id=joint_operation_id,
            scene_revision_id=operation.scene_revision_id,
            shot_id=operation.shot_id,
            source_sha256=operation.source_sha256,
            scene_reference_sha256=operation.scene_reference_sha256,
            graph_sha256=operation.graph_sha256,
            effective_graph_sha256=operation.effective_graph_sha256,
            seed=operation.seed,
            targets=operation.targets,
            upstream=JointUpstreamEvidence(
                repository=JOINT_UPSTREAM.removeprefix("https://github.com/"),
                commit=JOINT_UPSTREAM_COMMIT,
                license=JOINT_UPSTREAM_LICENSE,
                workflow_sha256=operation.graph_sha256,
            ),
            attempt_id=attempt.id,
            client_request_id=attempt.client_request_id,
            provider_job_id=output.provider_job_id,
            output_sha256=output.output_sha256,
            output_frame_count=output.frame_count,
            qc=report,
            rights_attestation=RIGHTS_WORDING,
            rights_legal_verification="not_verified",
            canonical_sha256="0" * 64,
        )
        digest = MultiPersonProvenancePack.content_sha256(dto_json(provisional))
        pack = replace(provisional, canonical_sha256=digest)
        store.save_joint_provenance_pack(pack)
        return pack
    except (TargetQcServiceError, WorkspaceStoreError, StopIteration) as error:
        if isinstance(error, ProvenancePackError):
            raise
        raise ProvenancePackError("canonical provenance pack is unavailable") from error
