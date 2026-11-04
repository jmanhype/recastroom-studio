# SPDX-License-Identifier: MIT
"""Canonical, public-safe projection of durable RecastRoom evidence."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any

from openjutsu.api_contracts import PublicDataContractError, assert_public_payload
from openjutsu.event_projection import EventProjectionService
from openjutsu.m1_types import dto_json
from openjutsu.m3_completion import evaluate_m3_completion
from openjutsu.queue_service import QueueService, public_queue_json
from openjutsu.timeline_service import TimelineService
from openjutsu.workspace_store import NotFoundError, WorkspaceStore


EVIDENCE_SCHEMA_VERSION = 1
_EVENT_PAGE_SIZE = 200


class EvidenceExportError(ValueError):
    """Durable evidence is absent, inconsistent, or unsafe to export."""


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(value: object) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _section(
    source: str,
    content: dict[str, Any],
    *,
    confidence: str = "verified",
    unknown_fields: tuple[str, ...] = (),
) -> dict[str, Any]:
    if source != "durable SQLite" or confidence != "verified" or unknown_fields:
        raise EvidenceExportError("evidence sections must be complete durable projections")
    return {
        "schema_version": 1,
        "source": source,
        "source_service": content.pop("source_service"),
        "generated_from_durable_state": True,
        "confidence": confidence,
        "unknown_fields": list(unknown_fields),
        **content,
        "content_sha256": _digest(content),
    }


def _events(store: WorkspaceStore, project_id: str) -> list[dict[str, Any]]:
    projected: list[dict[str, Any]] = []
    offset = 0
    while True:
        page = EventProjectionService(store).list(
            project_id, limit=_EVENT_PAGE_SIZE, offset=offset
        )
        projected.extend(event.as_dict() for event in page)
        if len(page) < _EVENT_PAGE_SIZE:
            break
        offset += _EVENT_PAGE_SIZE
        if offset > 10_000:
            raise EvidenceExportError("durable event evidence exceeds the exportable range")
    if not projected:
        raise EvidenceExportError("durable event evidence is missing")
    return projected


def _validate_event_consistency(
    queue: list[dict[str, Any]], events: list[dict[str, Any]]
) -> None:
    queue_attempts = {item["attempt_id"] for item in queue}
    grouped: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        attempt_id = event.get("attempt_id")
        if not isinstance(attempt_id, str):
            raise EvidenceExportError("durable event is not attempt-scoped")
        grouped.setdefault(attempt_id, []).append(event)
    if set(grouped) != queue_attempts or not queue_attempts:
        raise EvidenceExportError("durable queue and event attempts disagree")

    queue_by_attempt = {item["attempt_id"]: item for item in queue}
    for attempt_id, rows in grouped.items():
        sequences = [int(row["sequence"]) for row in rows]
        if sequences != list(range(len(rows))):
            raise EvidenceExportError(f"durable event sequence is incomplete for {attempt_id}")
        last = rows[-1]
        item = queue_by_attempt[attempt_id]
        if (
            last["kind"] != item["last_event"]
            or last["created_at"] != item["updated_at"]
        ):
            raise EvidenceExportError(f"durable queue and event state disagree for {attempt_id}")


@dataclass(frozen=True)
class DeveloperEvidenceBundle:
    """One immutable canonical projection plus its exact-byte digest."""

    _payload: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        """Return a private copy of the public bundle body."""
        return deepcopy(self._payload)

    def to_json(self) -> str:
        """Return the exact stable UTF-8 JSON text for this bundle."""
        return _canonical(self._payload)

    @property
    def canonical_sha256(self) -> str:
        """Hash the exact canonical export bytes, not merely section content."""
        return hashlib.sha256(self.to_json().encode("utf-8")).hexdigest()


class EvidenceExportService:
    """Project complete durable M1-M3 evidence without private workspace facts."""

    def __init__(self, store: WorkspaceStore, m3_root: Path) -> None:
        if not isinstance(store, WorkspaceStore):
            raise TypeError("evidence export requires the active WorkspaceStore")
        if not isinstance(m3_root, Path):
            raise TypeError("M3 evidence root must be a Path")
        self._store = store
        self._m3_root = m3_root

    def build(self, project_id: str) -> DeveloperEvidenceBundle:
        """Build one deterministic bundle or fail closed without private details."""
        try:
            self._store.get_project(project_id)
            revisions = self._store.list_scene_revisions(project_id)
            if not revisions:
                raise EvidenceExportError("selected-take provenance is missing")
            selected_revision = revisions[0]
            queue_items = QueueService(self._store).list(project_id)
            if not queue_items:
                raise EvidenceExportError("durable queue evidence is missing")
            queue_content = public_queue_json(queue_items)
            event_content = _events(self._store, project_id)
            _validate_event_consistency(queue_content, event_content)
            provenance = TimelineService(self._store).provenance_snapshot(
                project_id, selected_revision.id
            )
            if not any(item.selected_take_id is not None for item in provenance.shots):
                raise EvidenceExportError("selected-take provenance is missing")
            completion = evaluate_m3_completion(self._m3_root)
            if (
                completion.get("schema_version") != 1
                or completion.get("state") != "complete"
                or not isinstance(completion.get("checks"), list)
                or completion.get("failed_checks") != []
            ):
                raise EvidenceExportError("M3 completion evidence is missing or malformed")

            payload: dict[str, Any] = {
                "schema_version": EVIDENCE_SCHEMA_VERSION,
                "project_id": project_id,
                "selected_scene_revision_id": selected_revision.id,
                "sections": {
                    "queue": _section(
                        "durable SQLite",
                        {
                            "source_service": "QueueService.list",
                            "items": queue_content,
                        },
                    ),
                    "events": _section(
                        "durable SQLite",
                        {
                            "source_service": "EventProjectionService.list",
                            "items": event_content,
                        },
                    ),
                    "selected_take_provenance": _section(
                        "durable SQLite",
                        {
                            "source_service": "TimelineService.provenance_snapshot",
                            "snapshot": dto_json(provenance),
                        },
                    ),
                    "m3_completion": _section(
                        "durable SQLite",
                        {
                            "source_service": "evaluate_m3_completion",
                            "result": completion,
                        },
                    ),
                },
            }
            assert_public_payload(payload, label="developer evidence bundle")
            payload["content_sha256"] = _digest(payload)
            assert_public_payload(payload, label="developer evidence bundle")
            return DeveloperEvidenceBundle(payload)
        except NotFoundError as error:
            raise NotFoundError("project not found") from error
        except (EvidenceExportError, PublicDataContractError):
            raise
        except Exception as error:
            raise EvidenceExportError("durable evidence is incomplete or inconsistent") from error
