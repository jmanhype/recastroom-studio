# SPDX-License-Identifier: MIT
"""Truthful projection of the durable managed-attempt queue."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
import json
from typing import Any, Mapping

from .m1_types import AttemptRecord, AttemptState, ExecutionMode, Readiness
from .recipe_manifest import RecipeManifest, RecipeRuntimeRole
from .recipe_manifest_service import RecipeManifestService
from .studio_catalog import BUILTIN_MANIFESTS
from .workspace_store import NotFoundError, WorkspaceStore, WorkspaceStoreError


class QueueState(str, Enum):
    QUEUED = "queued"
    PREPARING = "preparing"
    RUNNING = "running"
    DOWNLOADING = "downloading"
    COMPLETED = "completed"
    FAILED = "failed"
    RECONCILE_NEEDED = "reconcile_needed"
    OWNER_BLOCKED = "owner_blocked"


@dataclass(frozen=True)
class QueueAction:
    kind: str
    label: str
    enabled: bool
    reason: str

    def as_dict(self) -> dict[str, str | bool]:
        return asdict(self)


@dataclass(frozen=True)
class QueueItem:
    attempt_id: str
    project_id: str
    operation_id: str
    recipe_id: str
    recipe_version: str
    shot_id: str
    target_count: int
    mode: str
    execution_class: str
    state: str
    durable_state: str
    last_event: str
    updated_at: str
    runtime_role: str
    runtime_ready: bool
    readiness_code: str
    readiness_reason: str
    cost_basis: str
    cost_uncertainty: str
    next_action: str
    actions: tuple[QueueAction, ...]
    intent_history: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["actions"] = [item.as_dict() for item in self.actions]
        result["intent_history"] = list(self.intent_history)
        return result


_NON_INFERENCE = Readiness(True, "non_inference", "Local non-inference work performs no AI generation.")
_REPLAY_READY = Readiness(True, "retained_replay", "A retained result is replayed without inference.")
_ORDER = {
    QueueState.RECONCILE_NEEDED: 0,
    QueueState.OWNER_BLOCKED: 1,
    QueueState.PREPARING: 2,
    QueueState.RUNNING: 3,
    QueueState.DOWNLOADING: 4,
    QueueState.QUEUED: 5,
    QueueState.COMPLETED: 6,
    QueueState.FAILED: 7,
}


class QueueServiceError(WorkspaceStoreError):
    """The durable queue projection is unavailable."""


class QueueService:
    """Project SQLite attempts/events without creating a second queue system."""

    def __init__(
        self,
        store: WorkspaceStore,
        *,
        readiness_by_role: Mapping[RecipeRuntimeRole | str, object] | None = None,
    ) -> None:
        if not isinstance(store, WorkspaceStore):
            raise QueueServiceError("queue service requires the active WorkspaceStore")
        snapshots: dict[RecipeRuntimeRole | str, object] = {
            RecipeRuntimeRole.DRY_RUN: _NON_INFERENCE,
            RecipeRuntimeRole.RETAINED_REPLAY: _REPLAY_READY,
        }
        snapshots.update(readiness_by_role or {})
        self._store = store
        self._service = RecipeManifestService(store, readiness_by_role=snapshots)
        self._manifests = {item.recipe_id: item for item in BUILTIN_MANIFESTS}

    def list(self, project_id: str) -> list[QueueItem]:
        self._store.get_project(project_id)
        with self._store._connect() as db:
            rows = db.execute(
                """SELECT * FROM attempts WHERE project_id=?
                   ORDER BY created_at,attempt_id""",
                (project_id,),
            ).fetchall()
        items = [self._item(self._store._attempt(row)) for row in rows]
        return sorted(
            items,
            key=lambda item: (_ORDER[QueueState(item.state)], item.updated_at, item.attempt_id),
        )

    def get(self, project_id: str, attempt_id: str) -> QueueItem:
        for item in self.list(project_id):
            if item.attempt_id == attempt_id:
                return item
        raise NotFoundError("queue item not found")

    def _events(self, attempt_id: str) -> list[tuple[int, str, str]]:
        with self._store._connect() as db:
            rows = db.execute(
                """SELECT sequence,kind,created_at FROM attempt_events
                   WHERE attempt_id=? ORDER BY sequence""",
                (attempt_id,),
            ).fetchall()
        return [(int(row["sequence"]), str(row["kind"]), str(row["created_at"])) for row in rows]

    def _manifest(self, attempt: AttemptRecord) -> RecipeManifest:
        recipe_id = "multi-person-recast" if attempt.mode is ExecutionMode.SDK else "recast-room"
        manifest = self._manifests[recipe_id]
        self._service.validate(manifest)
        return manifest

    def _item(self, attempt: AttemptRecord) -> QueueItem:
        operation = self._store.get_operation(attempt.project_id, attempt.operation_id)
        manifest = self._manifest(attempt)
        non_inference = attempt.mode in {ExecutionMode.DRY_RUN, ExecutionMode.RETAINED_REPLAY}
        readiness = _NON_INFERENCE if non_inference else self._service.validate(manifest)
        events = self._events(attempt.id)
        last = events[-1] if events else (0, "authorized", "")
        state = self._state(attempt, last[1])
        next_action = self._next_action(state, non_inference)
        cost_basis = (
            "Local deterministic operation; no AI inference or provider submission."
            if non_inference else manifest.cost.basis
        )
        cost_uncertainty = (
            "Local duration varies; no monetary estimate is made."
            if non_inference else manifest.cost.uncertainty
        )
        return QueueItem(
            attempt_id=attempt.id,
            project_id=attempt.project_id,
            operation_id=attempt.operation_id,
            recipe_id=operation.pin.recipe_id,
            recipe_version=operation.pin.version,
            shot_id=operation.shot_id,
            target_count=3 if attempt.mode is ExecutionMode.SDK else 1,
            mode=attempt.mode.value,
            execution_class="non_inference" if non_inference else "inference",
            state=state.value,
            durable_state=attempt.state.value,
            last_event=last[1],
            updated_at=last[2] or "",
            runtime_role={
                ExecutionMode.DRY_RUN: "dry_run",
                ExecutionMode.RETAINED_REPLAY: "retained_replay",
                ExecutionMode.COMFY: "local_comfyui",
                ExecutionMode.SDK: "official_sdk",
            }[attempt.mode],
            runtime_ready=readiness.ready,
            readiness_code=readiness.code,
            readiness_reason=readiness.detail,
            cost_basis=cost_basis,
            cost_uncertainty=cost_uncertainty,
            next_action=next_action,
            actions=self._actions(state),
            intent_history=tuple(
                f"{sequence}:{kind}" for sequence, kind, _ in events
                if kind in {"cancel_intent", "reconcile_intent"}
            ),
        )

    @staticmethod
    def _state(attempt: AttemptRecord, last_event: str) -> QueueState:
        if last_event in {"owner_blocked", "OWNER_BLOCKED"}:
            return QueueState.OWNER_BLOCKED
        if attempt.state is AttemptState.SUBMITTING:
            return QueueState.RECONCILE_NEEDED
        return {
            AttemptState.PREPARED: QueueState.QUEUED,
            AttemptState.READY: QueueState.QUEUED,
            AttemptState.SUBMITTED: QueueState.PREPARING,
            AttemptState.RUNNING: QueueState.RUNNING,
            AttemptState.DOWNLOADING: QueueState.DOWNLOADING,
            AttemptState.COMPLETED: QueueState.COMPLETED,
            AttemptState.FAILED: QueueState.FAILED,
            AttemptState.RECONCILE_NEEDED: QueueState.RECONCILE_NEEDED,
            AttemptState.CANCEL_REQUESTED: QueueState.PREPARING,
            AttemptState.PROVIDER_CONFIRMED_CANCELLED: QueueState.COMPLETED,
        }[attempt.state]

    @staticmethod
    def _next_action(state: QueueState, non_inference: bool) -> str:
        if state is QueueState.RECONCILE_NEEDED:
            return "Request reconciliation. A remote outcome may exist; never start a replacement submission automatically."
        if state is QueueState.OWNER_BLOCKED:
            return "Select and connect the required runtime or supply the owner approval. No submission is attempted from the queue."
        if state is QueueState.QUEUED:
            return "Wait for the sole durable worker. The queue shows recorded state only and claims no live progress."
        if state in {QueueState.PREPARING, QueueState.RUNNING, QueueState.DOWNLOADING}:
            return "Wait for the next durable event. No progress percentage is invented."
        if state is QueueState.COMPLETED:
            return "Review the recorded result and provenance."
        if state is QueueState.FAILED:
            return "Inspect the durable failure evidence before creating a new, separately authorized attempt."
        return "Continue the recorded non-inference workflow." if non_inference else "Continue the recorded workflow."

    @staticmethod
    def _actions(state: QueueState) -> tuple[QueueAction, ...]:
        reconcile_enabled = state is QueueState.RECONCILE_NEEDED
        cancel_enabled = state in {
            QueueState.QUEUED, QueueState.PREPARING, QueueState.RUNNING, QueueState.DOWNLOADING,
        }
        return (
            QueueAction(
                "reconcile", "Request queue reconciliation", reconcile_enabled,
                "Enabled only when the durable outcome is unknown."
                if reconcile_enabled else "Reconciliation is not required for this recorded state.",
            ),
            QueueAction(
                "cancel", "Record cancellation request", cancel_enabled,
                "Appends a durable cancellation intent; it never claims an immediate provider refund."
                if cancel_enabled else "Cancellation is disabled until the uncertain outcome is reconciled or the attempt is terminal.",
            ),
        )


_FORBIDDEN_MARKERS = (
    "/users/", "/home/", "/var/", "c:\\", "workspace.sqlite3", "asset_id",
    "api_key", "credential", "authorization:", "127.0.0.1", "localhost",
)


def public_queue_json(items: list[QueueItem]) -> list[dict[str, Any]]:
    """Serialize only public-safe fields and fail closed if private data appears."""
    result = [item.as_dict() for item in items]
    serialized = json.dumps(result, sort_keys=True).casefold()
    forbidden = tuple(marker.casefold() for marker in _FORBIDDEN_MARKERS)
    if any(value in serialized for value in forbidden):
        raise QueueServiceError("queue response contains private or local data")
    return result
