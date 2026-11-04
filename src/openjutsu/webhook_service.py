# SPDX-License-Identifier: MIT
"""Signed, durable, explicitly dispatched local webhook deliveries."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
from typing import Callable
import uuid

import requests

from .api_contracts import JobEvent
from .event_projection import EventProjectionService
from .webhook_contracts import (
    WebhookDelivery, WebhookError, WebhookSubscription, _delivery, _subscription,
    _validate_destination, _validate_events, _validate_secret,
)
from .workspace_store import NotFoundError, WorkspaceStore


DEFAULT_RETRY_DELAYS_SECONDS = (1.0, 4.0, 9.0)
MAX_WEBHOOK_ATTEMPTS = 4
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")
class WebhookService:
    """Register and explicitly dispatch durable subscriptions from event projections."""

    def __init__(self, store: WorkspaceStore, *, allow_non_loopback: bool = False,
                 timeout_seconds: float = 5.0,
                 retry_delays_seconds: tuple[float, ...] = DEFAULT_RETRY_DELAYS_SECONDS) -> None:
        if not isinstance(store, WorkspaceStore):
            raise TypeError("webhooks require the active WorkspaceStore")
        if not isinstance(allow_non_loopback, bool):
            raise WebhookError("allow_non_loopback must be boolean")
        numeric_timeout = isinstance(timeout_seconds, (int, float)) and not isinstance(timeout_seconds, bool)
        if not numeric_timeout or not 0.05 <= float(timeout_seconds) <= 30.0:
            raise WebhookError("timeout must be a number from 0.05 to 30 seconds")
        if (
            not isinstance(retry_delays_seconds, tuple)
            or len(retry_delays_seconds) != MAX_WEBHOOK_ATTEMPTS - 1
            or any(
                not isinstance(delay, (int, float)) or isinstance(delay, bool)
                or not 0.0 <= float(delay) <= 3600.0
                for delay in retry_delays_seconds
            )
        ):
            raise WebhookError("retry delays must be three values from 0 to 3600 seconds")
        self._store = store
        self._allow_non_loopback = allow_non_loopback
        self._timeout_seconds = float(timeout_seconds)
        self._retry_delays_seconds = tuple(float(delay) for delay in retry_delays_seconds)

    def _project_events(self, project_id: str) -> tuple[JobEvent, ...]:
        events: list[JobEvent] = []
        offset = 0
        while True:
            page = EventProjectionService(self._store).list(
                project_id, limit=200, offset=offset
            )
            events.extend(page)
            if len(page) < 200:
                return tuple(events)
            offset += 200

    def register(self, project_id: str, url: str, secret: bytes,
                 events: tuple[str, ...] = ("*",)) -> WebhookSubscription:
        """Create an immutable subscription whose first eligible event is the next one."""
        self._store.get_project(project_id)
        _validate_destination(url, allow_non_loopback=self._allow_non_loopback)
        _validate_events(events)
        _validate_secret(secret)
        current_events = self._project_events(project_id)
        cursor = current_events[-1].event_id if current_events else None
        subscription_id = f"whk_{uuid.uuid4().hex}"
        timestamp = _iso_timestamp(_now())
        encoded_events = json.dumps(list(events), separators=(",", ":"))
        encoded_secret = secret.hex()
        with self._store._transaction() as db:
            db.execute(
                """INSERT INTO webhook_subscriptions
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (subscription_id, project_id, url, encoded_secret, encoded_events,
                 "active", cursor, timestamp, timestamp),
            )
            row = db.execute("SELECT * FROM webhook_subscriptions WHERE subscription_id=?",
                             (subscription_id,)).fetchone()
        return _subscription(row)

    def list(self, project_id: str) -> tuple[WebhookSubscription, ...]:
        """Return all subscriptions, including soft-deleted durable records."""
        self._store.get_project(project_id)
        with self._store._connect() as db:
            rows = db.execute(
                "SELECT * FROM webhook_subscriptions WHERE project_id=? ORDER BY created_at,subscription_id",
                (project_id,),
            ).fetchall()
        return tuple(_subscription(row) for row in rows)

    def delete(self, project_id: str, subscription_id: str) -> None:
        """Soft-delete an exact project subscription without losing audit history."""
        self._store.get_project(project_id)
        with self._store._transaction() as db:
            row = db.execute(
                "SELECT * FROM webhook_subscriptions WHERE project_id=? AND subscription_id=?",
                (project_id, subscription_id),
            ).fetchone()
            if row is None:
                raise NotFoundError("webhook subscription not found")
            db.execute(
                """UPDATE webhook_subscriptions
                   SET state='deleted', updated_at=? WHERE subscription_id=?""",
                (_iso_timestamp(_now()), subscription_id),
            )

    @staticmethod
    def _signed_request(
        secret: bytes, subscription_id: str, event: JobEvent, timestamp: datetime
    ) -> tuple[bytes, dict[str, str]]:
        payload = {
            "event": event.as_dict(), "event_id": event.event_id,
            "spec": "openjutsu.webhook.v1", "subscription_id": subscription_id,
            "timestamp": _iso_timestamp(timestamp),
        }
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False).encode("utf-8")
        stamp = _iso_timestamp(timestamp)
        digest = hmac.new(
            secret, f"{stamp}.".encode("utf-8") + body, hashlib.sha256
        ).hexdigest()
        headers = {
            "Content-Type": "application/json",
            "X-OpenJutsu-Event-Id": event.event_id,
            "X-OpenJutsu-Signature": f"sha256={digest}",
            "X-OpenJutsu-Subscription-Id": subscription_id,
            "X-OpenJutsu-Timestamp": stamp,
        }
        return body, headers

    @staticmethod
    def _http_error_code(status: int) -> str:
        ranges = ((200, "HTTP_2XX"), (300, "HTTP_3XX"), (400, "HTTP_4XX"), (500, "HTTP_5XX"))
        return next((code for start, code in ranges if start <= status < start + 100),
                    "WEBHOOK_TRANSPORT_ERROR")

    def _record_attempt(self, subscription_row, event: JobEvent,
                        transport: Callable[..., requests.Response]) -> WebhookDelivery:
        attempted_at = _now()
        stamp = _iso_timestamp(attempted_at)
        body, headers = self._signed_request(
            bytes.fromhex(str(subscription_row["secret_hex"])),
            str(subscription_row["subscription_id"]), event, attempted_at,
        )
        response_status: int | None = None
        try:
            response = transport(str(subscription_row["destination_url"]), data=body,
                                 headers=headers, timeout=self._timeout_seconds,
                                 allow_redirects=False)
            if not isinstance(response, requests.Response):
                raise WebhookError("transport must return a requests.Response")
            response_status = int(response.status_code)
            error_code = self._http_error_code(response_status)
        except requests.Timeout:
            error_code = "WEBHOOK_TIMEOUT"
        except (requests.RequestException, WebhookError):
            error_code = "WEBHOOK_TRANSPORT_ERROR"
        with self._store._transaction() as db:
            key = (subscription_row["subscription_id"], event.event_id)
            existing = db.execute(
                "SELECT * FROM webhook_deliveries WHERE subscription_id=? AND event_id=?", key
            ).fetchone()
            attempts = 1 if existing is None else int(existing["attempts"]) + 1
            if attempts > MAX_WEBHOOK_ATTEMPTS:
                return _delivery(existing)
            succeeded = response_status is not None and 200 <= response_status < 300
            if succeeded:
                status = "succeeded"
                next_eligibility = stamp
            elif attempts == MAX_WEBHOOK_ATTEMPTS:
                status = "dead"
                next_eligibility = stamp
            else:
                status = "retrying"
                delay = self._retry_delays_seconds[attempts - 1]
                next_eligibility = _iso_timestamp(attempted_at + timedelta(seconds=delay))
            values = (status, attempts, next_eligibility, response_status, error_code, stamp)
            subscription_id = str(subscription_row["subscription_id"])
            if existing is None:
                delivery_id = f"whd_{uuid.uuid4().hex}"
                created_at = stamp
                db.execute(
                    """INSERT INTO webhook_deliveries VALUES
                       (?,?,?,?,?,?,?,?,?,?,?)""",
                    (delivery_id, str(subscription_row["project_id"]),
                     subscription_id, event.event_id, *values, stamp),
                )
            else:
                delivery_id = str(existing["delivery_id"])
                created_at = str(existing["created_at"])
                db.execute(
                    """UPDATE webhook_deliveries
                       SET status=?,attempts=?,next_eligibility_at=?,response_status=?,
                           error_code=?,updated_at=? WHERE delivery_id=?""",
                    (*values, existing["delivery_id"]),
                )
            if succeeded:
                db.execute(
                    """UPDATE webhook_subscriptions
                       SET cursor_event_id=?,updated_at=? WHERE subscription_id=?""",
                    (event.event_id, stamp, subscription_row["subscription_id"]),
                )
        return WebhookDelivery(
            delivery_id, subscription_id, event.event_id, *values, created_at
        )

    def dispatch_pending(
        self, project_id: str, transport: Callable[..., requests.Response]
    ) -> tuple[WebhookDelivery, ...]:
        """Make at most one eligible transport attempt per pending event and record it."""
        self._store.get_project(project_id)
        events = self._project_events(project_id)
        with self._store._connect() as db:
            subscriptions = db.execute(
                "SELECT * FROM webhook_subscriptions WHERE project_id=? ORDER BY created_at,subscription_id",
                (project_id,),
            ).fetchall()
            query = """SELECT d.* FROM webhook_deliveries d
                       JOIN webhook_subscriptions s USING(subscription_id) WHERE s.project_id=?"""
            deliveries = {
                (str(row["subscription_id"]), str(row["event_id"])): row
                for row in db.execute(query, (project_id,)).fetchall()
            }
        now_text = _iso_timestamp(_now())
        results: list[WebhookDelivery] = []
        event_positions = {event.event_id: index for index, event in enumerate(events)}
        for subscription_row in subscriptions:
            subscription = _subscription(subscription_row)
            filters = set(subscription.events)
            cursor = subscription.cursor_event_id
            cursor_position = -1 if cursor is None else event_positions.get(cursor, -1)
            for event in events:
                if subscription.state != "active" or not ("*" in filters or event.kind in filters):
                    continue
                previous = deliveries.get((subscription.subscription_id, event.event_id))
                is_new_event = event_positions[event.event_id] > cursor_position
                if previous is None and not is_new_event:
                    continue
                if previous is not None and (
                    str(previous["status"]) in {"succeeded", "dead"}
                    or str(previous["next_eligibility_at"]) > now_text
                ):
                    results.append(_delivery(previous))
                    continue
                results.append(self._record_attempt(subscription_row, event, transport))
        return tuple(results)
