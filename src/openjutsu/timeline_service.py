# SPDX-License-Identifier: MIT
"""Read-only completeness and selection state for a frozen scene timeline."""
from __future__ import annotations

import hashlib
import json

from openjutsu.m1_types import (
    FrameRange,
    TimelineCastingEvidence,
    TimelineProvenanceShot,
    TimelineProvenanceSnapshot,
    TimelineShotState,
    TimelineSnapshot,
)
from openjutsu.workspace_store import WorkspaceStore, WorkspaceStoreError


class TimelineServiceError(WorkspaceStoreError):
    """The frozen scene could not be converted to a valid timeline."""


class TimelineService:
    """Derive one public-safe snapshot without duplicating workspace storage."""

    def __init__(self, store: WorkspaceStore) -> None:
        if not isinstance(store, WorkspaceStore):
            raise TypeError("active WorkspaceStore required")
        self._store = store

    def snapshot(self, project_id: str, scene_revision_id: str) -> TimelineSnapshot:
        scene = self._store.get_scene_revision(project_id, scene_revision_id)
        if scene.project_id != project_id or scene.id != scene_revision_id:
            raise TimelineServiceError("timeline scene scope mismatch")

        source_cursor = 0
        timeline_cursor = 0
        states: list[TimelineShotState] = []
        for shot in scene.shots:
            takes = self._store.list_attached_takes(
                project_id, scene_revision_id, shot.id
            )
            selections = self._store.list_selections(
                project_id, scene_revision_id, shot.id
            )
            current = selections[-1] if selections else None
            selected_take_id = current.take_id if current is not None else None
            selection_revision = current.revision if current is not None else 0
            selected_is_qualified = any(
                take.id == selected_take_id and take.qualified for take in takes
            )
            if shot.kind == "pass_through":
                state = "complete"
            elif selected_is_qualified:
                state = "ready"
            else:
                state = "needs_take"
            source_end = shot.source_range.end
            timeline_end = timeline_cursor + (source_end - shot.source_range.start)
            states.append(TimelineShotState(
                shot.id,
                shot.kind,
                state,
                shot.source_range,
                FrameRange(timeline_cursor, timeline_end),
                len(takes),
                selected_take_id,
                selection_revision,
            ))
            source_cursor = source_end
            timeline_cursor = timeline_end

        if source_cursor != scene.source.frame_count:
            raise TimelineServiceError("frozen scene does not cover its source exactly")
        return TimelineSnapshot(
            scene.id,
            scene.project_id,
            scene.source.frame_count,
            scene.source.timebase,
            tuple(states),
        )

    def provenance_snapshot(
        self, project_id: str, scene_revision_id: str
    ) -> TimelineProvenanceSnapshot:
        """Derive one read-only accepted-take provenance view from real records."""
        snapshot = self.snapshot(project_id, scene_revision_id)
        shots: list[TimelineProvenanceShot] = []
        for shot in snapshot.shots:
            if shot.selected_take_id is None:
                shots.append(TimelineProvenanceShot(
                    shot.shot_id, shot.kind, shot.state, shot.source_range,
                    shot.timeline_range, shot.candidate_count, None,
                    shot.selection_revision, None, None, None, None, 0, None,
                    None, None,
                ))
                continue
            try:
                take = self._store.get_take(project_id, shot.selected_take_id)
                if (take.scene_revision_id != scene_revision_id or take.shot_id != shot.shot_id
                        or take.operation_id is None):
                    raise ValueError("selected take scope does not match its timeline shot")
                operation = self._store.get_operation(project_id, take.operation_id)
                if (operation.scene_revision_id != scene_revision_id
                        or operation.shot_id != shot.shot_id):
                    raise ValueError("operation scope does not match its selected take")
                if operation.fingerprint != hashlib.sha256(
                    operation.canonical_json.encode("utf-8")
                ).hexdigest():
                    raise ValueError("operation fingerprint does not match its frozen manifest")
                manifest = json.loads(operation.canonical_json)
                character = manifest["character"]
                references = character["reference_hashes"]
                casting_value = manifest.get("casting")
                casting = (
                    TimelineCastingEvidence.from_json(casting_value)
                    if casting_value is not None else None
                )
                reviews = self._store.list_reviews(take.id)
                shots.append(TimelineProvenanceShot(
                    shot.shot_id, shot.kind, shot.state, shot.source_range,
                    shot.timeline_range, shot.candidate_count, take.id,
                    shot.selection_revision, take.output.sha256, operation.id,
                    operation.fingerprint,
                    reviews[-1].verdict if reviews else None, len(reviews),
                    tuple(character["version"]), tuple(references), casting,
                ))
            except WorkspaceStoreError:
                raise
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
                raise TimelineServiceError(
                    f"selected provenance is unavailable for shot {shot.shot_id}"
                ) from error
        return TimelineProvenanceSnapshot(
            snapshot.scene_revision_id,
            snapshot.project_id,
            snapshot.source_frame_count,
            snapshot.source_timebase,
            tuple(shots),
        )
