#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Prepare the rights-clean upstream three-person joint-recast workspace."""
from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
from typing import Any

from openjutsu.casting_service import CastingService
from openjutsu.joint_operation_service import JointOperationService
from openjutsu.m1_types import CastPlan, CastTarget, FrameRange, ShotSpec, SourcePersonTrack
from openjutsu.scene_reference_service import SceneReferenceService
from openjutsu.scene_service import SceneService
from openjutsu.workspace_store import WorkspaceStore


UPSTREAM_COMMIT = "19304d8023bc4a78a4c412d1be5e156f72540852"
TARGETS = (
    {
        "track": "woman-in-red-dress",
        "target": "red-dress-lead",
        "replacement": "an old woman with long silver hair",
        "face": None,
    },
    {
        "track": "man-in-blue-plaid-shirt",
        "target": "blue-plaid-lead",
        "replacement": "an old man with white hair and a short white beard",
        "face": "distracted_p2_face.png",
    },
    {
        "track": "woman-in-light-blue-top",
        "target": "light-blue-lead",
        "replacement": "an old woman with long grey hair",
        "face": "distracted_p3_face.png",
    },
)


def _read(path: Path) -> bytes:
    return path.read_bytes()


def _stage(
    store: WorkspaceStore,
    project_id: str,
    path: Path,
    *,
    role: str,
    suffix: str = "",
) -> Any:
    name = path.name if not suffix else f"{path.stem}-{suffix}{path.suffix}"
    return store.stage_asset(
        project_id,
        name,
        io.BytesIO(_read(path)),
        role=role,
        protected=True,
    )


def prepare(fixture: Path, workspace: Path, status_path: Path) -> dict[str, Any]:
    guide = fixture / "distracted_guide.mp4"
    scene_reference = fixture / "distracted_scene_retirees.png"
    expected = {
        "distracted_guide.mp4": "95db9b1e18a8b66293cfce1a98833c37c26db22ed149edd1b6db2be4f4c9227e",
        "distracted_scene_retirees.png": "1fa398b9805fd5c25f097409e547bca2de1afd23c73c76c1d33cb21e476c0a07",
        "distracted_p2_face.png": "0b6a84ae760415571973ac88f15df7f01f726a4487c48f61f3bc496e06e37ecb",
        "distracted_p3_face.png": "5274b1e41dc9bee0c1050e563325901d48b3aafef9898d89b2399e377b60a5d4",
    }
    import hashlib

    for name, digest in expected.items():
        actual = hashlib.sha256(_read(fixture / name)).hexdigest()
        if actual != digest:
            raise RuntimeError(f"upstream fixture hash mismatch: {name}")

    store = WorkspaceStore(workspace)
    project = store.create_project("M2 three-person joint H3")
    project_id = project.project_id
    source = _stage(store, project_id, guide, role="source")
    joint_reference = _stage(
        store, project_id, scene_reference, role="joint_scene_reference"
    )

    characters = []
    for item in TARGETS:
        references = []
        references.append(_stage(
            store,
            project_id,
            scene_reference,
            role="reference_1",
            suffix=f"{item['target']}-scene",
        ))
        if item["face"] is None:
            references.append(_stage(
                store,
                project_id,
                scene_reference,
                role="reference_2",
                suffix=f"{item['target']}-scene-second-view",
            ))
        else:
            references.append(_stage(
                store,
                project_id,
                fixture / item["face"],
                role="reference_2",
                suffix=item["target"],
            ))
        character = store.create_character_version(
            item["target"],
            [record.asset_id for record in references],
            item["replacement"],
        )
        characters.append((character, tuple(record.sha256 for record in references)))

    timing = SceneService(store).probe_source(source.asset_id)
    scene = SceneService(store).confirm_shots(
        project_id,
        source.asset_id,
        (ShotSpec("joint", FrameRange(0, timing.frame_count), "render"),),
    )
    shot_range = FrameRange(0, timing.frame_count)
    tracks = tuple(
        SourcePersonTrack(item["track"], "largest_person", shot_range, None)
        for item in TARGETS
    )
    targets = tuple(
        CastTarget(
            item["target"],
            item["track"],
            (character.character_id, character.version),
            reference_hashes,
        )
        for item, (character, reference_hashes) in zip(TARGETS, characters, strict=True)
    )
    plan = CastPlan(
        "m2-three-person-v1",
        project_id,
        scene.id,
        "joint",
        tracks,
        targets,
    )
    plan_record = CastingService(store).create_plan(plan)

    references = SceneReferenceService(store)
    bundle = references.validate_and_bind(
        project_id,
        scene.id,
        "joint",
        plan_record.asset_id,
        joint_reference.asset_id,
        shot_range,
    )
    bundle_asset_id = references.bundle_asset_by_binding(
        project_id, bundle.binding_sha256
    )
    bundle = references.set_human_inspection(
        project_id, bundle_asset_id, "accepted"
    )
    for target in bundle.targets:
        bundle = references.append_rights_record(
            project_id,
            bundle_asset_id,
            target.target_id,
            source_performer_authority=True,
            replacement_likeness_consent=True,
            license_reference=(
                f"Upstream MIT AI-generated example inputs at {UPSTREAM_COMMIT}; "
                "operator attestation only, not automated legal verification"
            ),
            reviewer_name="Jay Guthrie",
            state="accepted",
        )

    operation = JointOperationService(store).resolve(
        project_id,
        scene.id,
        "joint",
        plan_record.asset_id,
        bundle_asset_id,
        1460,
        rights_attested=True,
    )
    payload = {
        "schema_version": "recastroom.m2-joint-prepared.v1",
        "upstream_commit": UPSTREAM_COMMIT,
        "project_id": project_id,
        "scene_revision_id": scene.id,
        "shot_id": "joint",
        "source": {
            "asset_id": source.asset_id,
            "sha256": source.sha256,
            "frame_count": timing.frame_count,
            "timebase": {"num": timing.timebase.num, "den": timing.timebase.den},
            "has_audio": timing.has_audio,
        },
        "joint_scene_reference": {
            "asset_id": joint_reference.asset_id,
            "sha256": joint_reference.sha256,
        },
        "cast_plan_asset_id": plan_record.asset_id,
        "cast_plan_sha256": plan_record.sha256,
        "bundle_asset_id": bundle_asset_id,
        "bundle_content_sha256": bundle.content_sha256,
        "operation_id": operation.id,
        "operation_fingerprint": operation.fingerprint,
        "graph_sha256": operation.graph_sha256,
        "effective_graph_sha256": operation.effective_graph_sha256,
        "seed": operation.seed,
        "captions": list(operation.captions),
        "target_count": len(operation.targets),
        "execution_ready": bundle.execution_ready,
        "rights_basis": "operator_attestation_only",
    }
    status_path.parent.mkdir(parents=True, exist_ok=True)
    status_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return payload


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("fixture", type=Path)
    parser.add_argument("workspace", type=Path)
    parser.add_argument("status", type=Path)
    args = parser.parse_args()
    print(json.dumps(prepare(args.fixture, args.workspace, args.status), indent=2))


if __name__ == "__main__":
    main()
