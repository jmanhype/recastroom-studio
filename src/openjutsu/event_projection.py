# SPDX-License-Identifier: MIT
"""Deterministic, read-only projection of durable SQLite attempt events."""
from __future__ import annotations

from .api_contracts import JobEvent
from .queue_service import QueueService
from .workspace_store import WorkspaceStore


MAX_EVENT_PAGE_SIZE = 200
MAX_EVENT_OFFSET = 10_000


class EventProjectionError(ValueError):
    """Event projection arguments or durable state are invalid."""


class EventProjectionService:
    """Project only rows that exist in the shared attempts and event tables."""

    def __init__(self, store: WorkspaceStore) -> None:
        if not isinstance(store, WorkspaceStore):
            raise TypeError("event projection requires the active WorkspaceStore")
        self._store = store

    @staticmethod
    def _validate_pagination(limit: int, offset: int, attempt_id: str | None) -> None:
        if type(limit) is not int or not 1 <= limit <= MAX_EVENT_PAGE_SIZE:
            raise EventProjectionError("limit must be an integer from 1 to 200")
        if type(offset) is not int or not 0 <= offset <= MAX_EVENT_OFFSET:
            raise EventProjectionError("offset must be an integer from 0 to 10000")
        if attempt_id is not None and (not isinstance(attempt_id, str) or not attempt_id):
            raise EventProjectionError("attempt_id must be non-empty text when provided")

    def _expected_states(self, project_id: str, attempt_id: str | None) -> dict[str, str]:
        service = QueueService(self._store)
        queue_items = (
            service.list(project_id)
            if attempt_id is None
            else [service.get(project_id, attempt_id)]
        )
        return {item.attempt_id: item.durable_state for item in queue_items}

    def _event_rows(
        self, project_id: str, attempt_id: str | None, limit: int, offset: int
    ):
        attempt_filter = "" if attempt_id is None else " AND e.attempt_id=?"
        parameters = (
            (project_id, limit, offset)
            if attempt_id is None
            else (project_id, attempt_id, limit, offset)
        )
        with self._store._connect() as db:
            return db.execute(
                f"""SELECT e.event_id,a.project_id,e.attempt_id,e.kind,e.sequence,e.created_at
                    FROM attempt_events e JOIN attempts a ON a.attempt_id=e.attempt_id
                    WHERE a.project_id=?{attempt_filter}
                    ORDER BY a.project_id,a.attempt_id,e.sequence,e.event_id
                    LIMIT ? OFFSET ?""",
                parameters,
            ).fetchall()

    def list(
        self,
        project_id: str,
        attempt_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[JobEvent, ...]:
        """Return one bounded, deterministic page of durable job events."""
        self._validate_pagination(limit, offset, attempt_id)

        # QueueService is a consistency cross-check only. Event rows below remain
        # the source of this projection, so queue presentation state is never copied.
        attempts = {item.id: item.state.value for item in self._store.list_attempts(project_id)}
        expected = self._expected_states(project_id, attempt_id)
        expected_subset = {key: value for key, value in attempts.items() if key in expected}
        if expected_subset != expected:
            raise EventProjectionError("durable attempt state and queue projection disagree")

        rows = self._event_rows(project_id, attempt_id, limit, offset)

        events = tuple(
            JobEvent(
                event_id=str(row["event_id"]),
                project_id=str(row["project_id"]),
                attempt_id=str(row["attempt_id"]),
                kind=str(row["kind"]),
                sequence=int(row["sequence"]),
                created_at=str(row["created_at"]),
            )
            for row in rows
        )
        return tuple(
            sorted(
                events,
                key=lambda item: (item.project_id, item.attempt_id or "", item.sequence, item.event_id),
            )
        )
