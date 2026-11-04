# SPDX-License-Identifier: MIT
"""Durable, public-safe binding of a joint scene reference to a cast plan."""
from __future__ import annotations

import io
import json
import re
import uuid
from typing import Any, Literal

from .casting_service import CastingService
from .joint_recast_preparation import JointRecastPreparation
from .m1_types import (
    CastPlan,
    FrameRange,
    JointSceneReferenceBundle,
    JointTargetDefinition,
    TargetRightsRecord,
    dto_json,
    public_json,
)
from .workspace_store import AssetRecord, WorkspaceStore, WorkspaceStoreError


class SceneReferenceServiceError(WorkspaceStoreError):
    """A joint scene-reference binding or rights record is unavailable."""


class SceneReferenceService:
    """Bind protected inputs without creating any execution or provider state."""

    def __init__(self, store: WorkspaceStore) -> None:
        if not isinstance(store, WorkspaceStore):
            raise SceneReferenceServiceError(
                "scene-reference binding requires the active WorkspaceStore"
            )
        self._store = store

    def validate_and_bind(
        self,
        project_id: str,
        scene_revision_id: str,
        shot_id: str,
        cast_plan_asset_id: str,
        scene_reference_asset_id: str,
        source_frame: FrameRange | None,
    ) -> JointSceneReferenceBundle:
        """Validate real protected bytes and persist one idempotent public bundle."""
        plan, plan_record, scene_record, prepared = self._validated_binding(
            project_id,
            scene_revision_id,
            shot_id,
            cast_plan_asset_id,
            scene_reference_asset_id,
            source_frame,
        )
        targets = self._target_definitions(plan, prepared.captions)
        rights = tuple(
            self._rights_record(target.target_id) for target in targets
        )
        binding_payload = self._binding_payload(
            plan, plan_record, scene_record, prepared, source_frame, targets
        )
        binding_sha256 = JointSceneReferenceBundle.binding_digest(binding_payload)
        existing = self._bundle_row_by_binding(project_id, binding_sha256)
        if existing is not None:
            return self.load_bundle(project_id, str(existing["bundle_asset_id"]))

        initial_payload = self._bundle_payload(
            binding_payload, "unreviewed", rights, binding_sha256
        )
        bundle = JointSceneReferenceBundle.from_json(initial_payload)
        bundle_asset = self._store.stage_asset(
            project_id,
            "joint-scene-reference-bundle.json",
            io.BytesIO(public_json(bundle).encode("utf-8")),
            role="joint_scene_reference_bundle",
            protected=True,
        )
        bundle_id = "jsr_" + uuid.uuid4().hex
        try:
            with self._store._transaction() as db:
                db.execute(
                    """INSERT INTO joint_scene_reference_bundles VALUES (
                       ?,?,?,?,?,?,?,?,?,?)""",
                    (
                        bundle_id,
                        project_id,
                        scene_revision_id,
                        shot_id,
                        bundle_asset.asset_id,
                        scene_reference_asset_id,
                        binding_sha256,
                        bundle.content_sha256,
                        "unreviewed",
                        bundle_asset.created_at,
                    ),
                )
                self._insert_rights(db, bundle_id, project_id, scene_revision_id,
                                    shot_id, rights, bundle_asset.created_at)
        except WorkspaceStoreError:
            existing = self._bundle_row_by_binding(project_id, binding_sha256)
            if existing is None:
                raise
            return self.load_bundle(project_id, str(existing["bundle_asset_id"]))
        return self.load_bundle(project_id, bundle_asset.asset_id)

    def load_bundle(
        self, project_id: str, bundle_asset_id: str
    ) -> JointSceneReferenceBundle:
        """Reload and revalidate protected binding bytes and latest rights records."""
        row = self._bundle_row_by_asset(project_id, bundle_asset_id)
        return self._bundle_from_row(row)

    def load_bundle_by_locator(
        self, project_id: str, bundle_id: str
    ) -> JointSceneReferenceBundle:
        """Load a bundle through its public-safe opaque locator."""
        row = self._bundle_row_by_locator(project_id, bundle_id)
        return self._bundle_from_row(row)

    def bundle_locator(self, project_id: str, bundle_asset_id: str) -> str:
        """Return the opaque public locator without exposing the protected asset ID."""
        return str(self._bundle_row_by_asset(project_id, bundle_asset_id)["bundle_id"])

    def bundle_asset_id(self, project_id: str, bundle_id: str) -> str:
        """Translate the public locator at the managed HTTP boundary only."""
        return str(self._bundle_row_by_locator(project_id, bundle_id)["bundle_asset_id"])

    def bundle_asset_by_binding(
        self, project_id: str, binding_sha256: str
    ) -> str:
        """Translate the idempotent public binding hash at the managed boundary."""
        row = self._bundle_row_by_binding(project_id, binding_sha256)
        if row is None:
            raise SceneReferenceServiceError("joint scene-reference bundle not found")
        return str(row["bundle_asset_id"])

    def scene_reference_asset_id(
        self, project_id: str, bundle_asset_id: str
    ) -> str:
        """Return the private preview asset ID only to the server response boundary."""
        return str(
            self._bundle_row_by_asset(project_id, bundle_asset_id)[
                "scene_reference_asset_id"
            ]
        )

    def set_human_inspection(
        self,
        project_id: str,
        bundle_asset_id: str,
        state: Literal["unreviewed", "accepted", "rejected"],
    ) -> JointSceneReferenceBundle:
        """Change only the human inspection state; semantic correctness stays human-made."""
        if state not in {"unreviewed", "accepted", "rejected"}:
            raise SceneReferenceServiceError("human inspection state is unsupported")
        row = self._bundle_row_by_asset(project_id, bundle_asset_id)
        current = self._bundle_from_row(row)
        content_sha256 = self._derived_content(
            current, state, current.rights_records
        )
        with self._store._transaction() as db:
            changed = db.execute(
                """UPDATE joint_scene_reference_bundles
                   SET human_inspection_state=?, content_sha256=?
                   WHERE project_id=? AND bundle_asset_id=?""",
                (state, content_sha256, project_id, bundle_asset_id),
            ).rowcount
            if changed != 1:
                raise SceneReferenceServiceError("joint scene-reference bundle changed")
        return self.load_bundle(project_id, bundle_asset_id)

    def append_rights_record(
        self,
        project_id: str,
        bundle_asset_id: str,
        target_id: str,
        *,
        source_performer_authority: bool,
        replacement_likeness_consent: bool,
        license_reference: str,
        reviewer_name: str,
        state: Literal["unreviewed", "accepted", "rejected"],
    ) -> JointSceneReferenceBundle:
        """Append one independent target attestation without rewriting history."""
        row = self._bundle_row_by_asset(project_id, bundle_asset_id)
        current = self._bundle_from_row(row)
        if target_id not in {target.target_id for target in current.targets}:
            raise SceneReferenceServiceError("target is not bound to this bundle")
        previous = {
            record.target_id: record for record in current.rights_records
        }
        proposed = self._rights_record(
            target_id,
            authority=source_performer_authority,
            consent=replacement_likeness_consent,
            license_reference=license_reference,
            reviewer_name=reviewer_name,
            state=state,
            revision=previous[target_id].revision + 1,
        )
        rights = tuple(
            proposed if record.target_id == target_id else record
            for record in current.rights_records
        )
        content_sha256 = self._derived_content(
            current, current.human_inspection_state, rights
        )
        rights_id = "jsrr_" + uuid.uuid4().hex
        with self._store._transaction() as db:
            self._insert_rights(
                db,
                str(row["bundle_id"]),
                project_id,
                str(row["scene_revision_id"]),
                str(row["shot_id"]),
                (proposed,),
                str(row["created_at"]),
            )
            db.execute(
                """UPDATE joint_scene_reference_bundles SET content_sha256=?
                   WHERE project_id=? AND bundle_asset_id=?""",
                (content_sha256, project_id, bundle_asset_id),
            )
        return self.load_bundle(project_id, bundle_asset_id)

    def list_cast_plans(
        self, project_id: str, scene_revision_id: str, shot_id: str
    ) -> list[dict[str, Any]]:
        """Return public-safe joint-qualified plan choices for the UI."""
        result: list[dict[str, Any]] = []
        for plan, record in self._scoped_plans(project_id, scene_revision_id, shot_id):
            if not 2 <= len(plan.targets) <= 3:
                continue
            result.append({
                "plan_id": plan.id,
                "plan_sha256": record.sha256,
                "scene_revision_id": plan.scene_revision_id,
                "shot_id": plan.shot_id,
                "target_count": len(plan.targets),
            })
        return result

    def resolve_plan_asset_id(
        self, project_id: str, plan_sha256: str, scene_revision_id: str, shot_id: str
    ) -> str:
        """Resolve a public plan hash to its protected asset ID internally."""
        for _plan, record in self._scoped_plans(project_id, scene_revision_id, shot_id):
            if record.sha256 == plan_sha256:
                return record.asset_id
        raise SceneReferenceServiceError("joint cast plan is unavailable")

    def provenance(
        self, project_id: str, bundle_asset_id: str
    ) -> dict[str, Any]:
        """Export only hashes, captions, review state, and rights provenance."""
        bundle = self.load_bundle(project_id, bundle_asset_id)
        return {
            "binding_sha256": bundle.binding_sha256,
            "content_sha256": bundle.content_sha256,
            "graph_sha256": bundle.graph_sha256,
            "human_inspection_state": bundle.human_inspection_state,
            "rights_record_hashes": list(bundle.rights_record_hashes),
            "mask_usage": "qc_provenance_not_sampling",
            "automated_legal_verification": False,
            "targets": [
                {
                    "target_id": target.target_id,
                    "caption": target.replacement_caption,
                    "mask_sha256": target.mask_sha256,
                }
                for target in bundle.targets
            ],
        }

    def _validated_binding(
        self,
        project_id: str,
        scene_revision_id: str,
        shot_id: str,
        cast_plan_asset_id: str,
        scene_reference_asset_id: str,
        source_frame: FrameRange | None,
    ) -> tuple[CastPlan, AssetRecord, AssetRecord, Any]:
        self._store.get_project(project_id)
        scene = self._store.get_scene_revision(project_id, scene_revision_id)
        shot = next((item for item in scene.shots if item.id == shot_id), None)
        if shot is None:
            raise SceneReferenceServiceError("joint shot is not present in the scene")
        if source_frame is not None and not (
            shot.source_range.start <= source_frame.start
            and source_frame.end <= shot.source_range.end
        ):
            raise SceneReferenceServiceError(
                "optional source frame must stay inside the bound shot"
            )
        try:
            plan, plan_record = CastingService(self._store).load_plan(
                project_id,
                cast_plan_asset_id,
                scene_revision_id=scene_revision_id,
                shot_id=shot_id,
            )
            scene_record = self._image_asset(
                project_id, scene_reference_asset_id
            )
            prepared = JointRecastPreparation(self._store).prepare(
                plan,
                scene_reference_asset_id=scene_reference_asset_id,
                source_asset_id=scene.source.asset_id,
                seed=0,
            )
        except WorkspaceStoreError as error:
            raise SceneReferenceServiceError(str(error)) from error
        return plan, plan_record, scene_record, prepared

    def _image_asset(
        self, project_id: str, asset_id: str
    ) -> AssetRecord:
        try:
            resolved = self._store.resolve_asset(asset_id)
        except WorkspaceStoreError as error:
            raise SceneReferenceServiceError("joint scene reference is unavailable") from error
        record = resolved.record
        with resolved.path.open(mode="rb") as image:
            signature = image.read(16)
        kinds = (
            ((b"\x89PNG\r\n\x1a\n",), "image/png"),
            ((b"\xff\xd8\xff",), "image/jpeg"),
        )
        valid = any(
            signature.startswith(prefix) and record.media_type == media_type
            for prefixes, media_type in kinds
            for prefix in prefixes
        )
        if (
            record.project_id != project_id
            or not record.protected
            or record.role != "joint_scene_reference"
            or not valid
        ):
            raise SceneReferenceServiceError(
                "joint scene reference must be a protected project-owned PNG or JPEG"
            )
        return record

    def _target_definitions(
        self, plan: CastPlan, captions: tuple[str, ...]
    ) -> tuple[JointTargetDefinition, ...]:
        track_by_id = {track.id: track for track in plan.tracks}
        definitions: list[JointTargetDefinition] = []
        for target, caption in zip(plan.targets, captions, strict=True):
            track = track_by_id[target.source_track_id]
            character = self._store.get_character_version(*target.character_version)
            mask_sha256 = None
            if track.mask_asset_id is not None:
                mask_sha256 = self._store.resolve_asset(
                    track.mask_asset_id
                ).record.sha256
            definitions.append(JointTargetDefinition(
                target.id,
                target.source_track_id,
                track.selection,
                track.source_range,
                target.character_version[0],
                target.character_version[1],
                caption,
                target.reference_hashes,
                mask_sha256,
                "qc_provenance_not_sampling",
            ))
        return tuple(definitions)

    def _rights_record(
        self,
        target_id: str,
        *,
        authority: bool = False,
        consent: bool = False,
        license_reference: str = "Pending operator rights review",
        reviewer_name: str = "Unreviewed operator",
        state: Literal["unreviewed", "accepted", "rejected"] = "unreviewed",
        revision: int = 1,
    ) -> TargetRightsRecord:
        payload: dict[str, object] = {
            "target_id": target_id,
            "source_performer_authority": authority,
            "replacement_likeness_consent": consent,
            "license_reference": license_reference,
            "reviewer_name": reviewer_name,
            "state": state,
            "revision": revision,
            "verification_basis": "operator_attestation_only",
        }
        return TargetRightsRecord.from_json(
            payload | {"record_sha256": TargetRightsRecord.content_sha256(payload)}
        )

    def _binding_payload(
        self,
        plan: CastPlan,
        plan_record: AssetRecord,
        scene_record: AssetRecord,
        prepared: Any,
        source_frame: FrameRange | None,
        targets: tuple[JointTargetDefinition, ...],
    ) -> dict[str, object]:
        return {
            "schema_version": 1,
            "scene_revision_id": plan.scene_revision_id,
            "shot_id": plan.shot_id,
            "cast_plan_id": plan.id,
            "cast_plan_sha256": plan_record.sha256,
            "graph_sha256": prepared.graph_sha256,
            "scene_reference_sha256": scene_record.sha256,
            "source_sha256": prepared.source_sha256,
            "source_frame": (
                None if source_frame is None
                else json.loads(source_frame.to_json())
            ),
            "targets": [dto_json(target) for target in targets],
        }

    def _bundle_payload(
        self,
        binding_payload: dict[str, object],
        human_state: Literal["unreviewed", "accepted", "rejected"],
        rights: tuple[TargetRightsRecord, ...],
        binding_sha256: str,
    ) -> dict[str, object]:
        execution_ready = (
            human_state == "accepted"
            and all(record.state == "accepted" for record in rights)
        )
        payload = dict(binding_payload)
        payload.update({
            "human_inspection_state": human_state,
            "rights_records": [dto_json(record) for record in rights],
            "rights_record_hashes": [record.record_sha256 for record in rights],
            "binding_sha256": binding_sha256,
            "execution_ready": execution_ready,
        })
        payload["content_sha256"] = JointSceneReferenceBundle.content_digest(payload)
        return payload

    def _derived_content(
        self,
        bundle: JointSceneReferenceBundle,
        human_state: Literal["unreviewed", "accepted", "rejected"],
        rights: tuple[TargetRightsRecord, ...],
    ) -> str:
        payload = json.loads(bundle.to_json())
        payload["human_inspection_state"] = human_state
        payload["rights_records"] = [dto_json(record) for record in rights]
        payload["rights_record_hashes"] = [record.record_sha256 for record in rights]
        payload["execution_ready"] = (
            human_state == "accepted"
            and all(record.state == "accepted" for record in rights)
        )
        return JointSceneReferenceBundle.content_digest(payload)

    def _bundle_row_by_binding(
        self, project_id: str, binding_sha256: str
    ) -> Any | None:
        with self._store._connect() as db:
            return db.execute(
                """SELECT * FROM joint_scene_reference_bundles
                   WHERE project_id=? AND binding_sha256=?""",
                (project_id, binding_sha256),
            ).fetchone()

    def _bundle_row_by_asset(
        self, project_id: str, bundle_asset_id: str
    ) -> Any:
        self._store._validate_id(
            bundle_asset_id, "bundle asset", re.compile(r"[0-9a-f]{32}\Z")
        )
        with self._store._connect() as db:
            row = db.execute(
                """SELECT * FROM joint_scene_reference_bundles
                   WHERE project_id=? AND bundle_asset_id=?""",
                (project_id, bundle_asset_id),
            ).fetchone()
        if row is None:
            raise SceneReferenceServiceError("joint scene-reference bundle not found")
        return row

    def _bundle_row_by_locator(
        self, project_id: str, bundle_id: str
    ) -> Any:
        if not isinstance(bundle_id, str) or not bundle_id.startswith("jsr_"):
            raise SceneReferenceServiceError("joint bundle locator is invalid")
        with self._store._connect() as db:
            row = db.execute(
                """SELECT * FROM joint_scene_reference_bundles
                   WHERE project_id=? AND bundle_id=?""",
                (project_id, bundle_id),
            ).fetchone()
        if row is None:
            raise SceneReferenceServiceError("joint scene-reference bundle not found")
        return row

    def _bundle_from_row(self, row: Any) -> JointSceneReferenceBundle:
        project_id = str(row["project_id"])
        bundle_asset_id = str(row["bundle_asset_id"])
        try:
            resolved = self._store.resolve_asset(bundle_asset_id)
            raw = resolved.path.read_bytes()
        except WorkspaceStoreError as error:
            raise SceneReferenceServiceError(
                "joint scene-reference bundle bytes changed"
            ) from error
        record = resolved.record
        if (
            record.project_id != project_id
            or not record.protected
            or record.role != "joint_scene_reference_bundle"
        ):
            raise SceneReferenceServiceError(
                "joint scene-reference bundle is not protected and project-owned"
            )
        try:
            base = JointSceneReferenceBundle.from_json(raw)
        except (UnicodeError, ValueError) as error:
            raise SceneReferenceServiceError(
                "joint scene-reference bundle is malformed"
            ) from error
        if public_json(base).encode("utf-8") != raw:
            raise SceneReferenceServiceError(
                "joint scene-reference bundle is not canonical"
            )
        if (
            base.binding_sha256 != str(row["binding_sha256"])
            or base.scene_revision_id != str(row["scene_revision_id"])
            or base.shot_id != str(row["shot_id"])
        ):
            raise SceneReferenceServiceError("joint scene-reference binding mismatch")
        rights_rows = self._latest_rights(str(row["bundle_id"]))
        rights_by_target = {
            str(rights_row["target_id"]): self._rights_from_row(rights_row)
            for rights_row in rights_rows
        }
        if set(rights_by_target) != {target.target_id for target in base.targets}:
            raise SceneReferenceServiceError("target rights coverage mismatch")
        rights = tuple(rights_by_target[target.target_id] for target in base.targets)
        state = str(row["human_inspection_state"])
        if state not in {"unreviewed", "accepted", "rejected"}:
            raise SceneReferenceServiceError("human inspection state is malformed")
        payload = json.loads(base.to_json())
        payload["human_inspection_state"] = state
        payload["rights_records"] = [dto_json(record) for record in rights]
        payload["rights_record_hashes"] = [record.record_sha256 for record in rights]
        payload["execution_ready"] = (
            state == "accepted" and all(record.state == "accepted" for record in rights)
        )
        payload["content_sha256"] = JointSceneReferenceBundle.content_digest(payload)
        bundle = JointSceneReferenceBundle.from_json(payload)
        if bundle.content_sha256 != str(row["content_sha256"]):
            raise SceneReferenceServiceError(
                "joint scene-reference review state hash mismatch"
            )
        return bundle

    def _latest_rights(self, bundle_id: str) -> list[Any]:
        with self._store._connect() as db:
            return db.execute(
                """SELECT r.* FROM target_rights_records r
                   JOIN (SELECT target_id, MAX(revision) AS revision
                         FROM target_rights_records WHERE bundle_id=?
                         GROUP BY target_id) latest
                     ON latest.target_id=r.target_id AND latest.revision=r.revision
                   WHERE r.bundle_id=? ORDER BY r.rowid""",
                (bundle_id, bundle_id),
            ).fetchall()

    def _rights_from_row(self, row: Any) -> TargetRightsRecord:
        payload = {
            "target_id": str(row["target_id"]),
            "source_performer_authority": bool(row["source_performer_authority"]),
            "replacement_likeness_consent": bool(row["replacement_likeness_consent"]),
            "license_reference": str(row["license_reference"]),
            "reviewer_name": str(row["reviewer_name"]),
            "state": str(row["state"]),
            "revision": int(row["revision"]),
            "verification_basis": "operator_attestation_only",
        }
        record = TargetRightsRecord.from_json(
            payload | {"record_sha256": str(row["record_sha256"])}
        )
        if record.record_sha256 != TargetRightsRecord.content_sha256(payload):
            raise SceneReferenceServiceError("target rights record hash mismatch")
        return record

    def _insert_rights(
        self,
        db: Any,
        bundle_id: str,
        project_id: str,
        scene_revision_id: str,
        shot_id: str,
        rights: tuple[TargetRightsRecord, ...],
        created_at: str,
    ) -> None:
        for record in rights:
            db.execute(
                """INSERT INTO target_rights_records VALUES (
                   ?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    "jsrr_" + uuid.uuid4().hex,
                    bundle_id,
                    project_id,
                    scene_revision_id,
                    shot_id,
                    record.target_id,
                    record.revision,
                    record.record_sha256,
                    int(record.source_performer_authority),
                    int(record.replacement_likeness_consent),
                    record.license_reference,
                    record.reviewer_name,
                    record.state,
                    created_at,
                ),
            )

    def _scoped_plans(
        self, project_id: str, scene_revision_id: str, shot_id: str
    ) -> list[tuple[CastPlan, AssetRecord]]:
        self._store.get_scene_revision(project_id, scene_revision_id)
        with self._store._connect() as db:
            rows = db.execute(
                """SELECT asset_id FROM assets WHERE project_id=? AND role='cast_plan'
                   AND protected=1 ORDER BY created_at,asset_id""",
                (project_id,),
            ).fetchall()
        result: list[tuple[CastPlan, AssetRecord]] = []
        for row in rows:
            try:
                plan, record = CastingService(self._store).load_plan(
                    project_id,
                    str(row["asset_id"]),
                    scene_revision_id=scene_revision_id,
                    shot_id=shot_id,
                )
            except WorkspaceStoreError:
                continue
            result.append((plan, record))
        return result
