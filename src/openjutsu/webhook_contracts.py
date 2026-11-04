# SPDX-License-Identifier: MIT
"""Validated public contracts for durable webhook subscriptions and deliveries."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import ipaddress
import json
import re
from urllib.parse import SplitResult, urlsplit


MAX_WEBHOOK_EVENTS = 32
_EVENT_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
class WebhookError(ValueError):
    """A webhook request or durable webhook record is invalid."""


@dataclass(frozen=True)
class WebhookDestination:
    scheme: str
    host: str
    port: int
    scope: str
@dataclass(frozen=True)
class WebhookSubscription:
    """Public subscription metadata; signing material is deliberately absent."""

    subscription_id: str
    project_id: str
    destination: WebhookDestination
    events: tuple[str, ...]
    state: str
    cursor_event_id: str | None
    created_at: str
    updated_at: str
@dataclass(frozen=True)
class WebhookDelivery:
    """One durable, bounded delivery attempt history for an event."""

    delivery_id: str
    subscription_id: str
    event_id: str
    status: str
    attempts: int
    next_eligibility_at: str
    response_status: int | None
    error_code: str
    created_at: str
    updated_at: str
def _is_loopback(host: str) -> bool:
    if host.casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
def _parsed_destination(url: str) -> tuple[SplitResult, str, int | None]:
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise WebhookError("destination must be a URL of at most 2048 characters")
    try:
        parsed = urlsplit(url)
        return parsed, parsed.hostname or "", parsed.port
    except ValueError as error:
        raise WebhookError("destination URL is malformed") from error
def _require_supported_shape(parsed: SplitResult, url: str) -> None:
    if (
        parsed.username is not None
        or parsed.password is not None
        or bool(parsed.query)
        or bool(parsed.fragment)
        or any(character.isspace() for character in url)
    ):
        raise WebhookError(
            "destination credentials, queries, fragments, and whitespace are unsupported"
        )
def _require_supported_scope(parsed: SplitResult, host: str,
                             *, allow_non_loopback: bool) -> bool:
    if parsed.scheme not in {"http", "https"} or not host:
        raise WebhookError("destination must use HTTP or HTTPS with a host")
    loopback = _is_loopback(host)
    if not loopback and not allow_non_loopback:
        raise WebhookError("non-loopback destinations require explicit operator configuration")
    if parsed.scheme != "https" and not loopback:
        raise WebhookError("non-loopback destinations must use HTTPS")
    return loopback
def _validate_destination(url: str, *, allow_non_loopback: bool) -> tuple[str, str, int, str]:
    parsed, host, port = _parsed_destination(url)
    _require_supported_shape(parsed, url)
    loopback = _require_supported_scope(parsed, host, allow_non_loopback=allow_non_loopback)
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    scope = "loopback" if loopback else "remote_https"
    return parsed.scheme, host.casefold(), int(port), scope
def _validate_events(events: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(events, tuple) or not events or len(events) > MAX_WEBHOOK_EVENTS:
        raise WebhookError("events must be a non-empty tuple of at most 32 filters")
    if len(events) != len(set(events)):
        raise WebhookError("event filters must be distinct")
    if "*" in events:
        if events != ("*",):
            raise WebhookError("'*' cannot be combined with other event filters")
        return events
    if not all(
        isinstance(event, str) and _EVENT_NAME.fullmatch(event) for event in events
    ):
        raise WebhookError("event filters must be lowercase snake_case identifiers")
    return events
def _validate_secret(secret: bytes) -> bytes:
    if not isinstance(secret, bytes) or not 16 <= len(secret) <= 256:
        raise WebhookError("secret must be 16 to 256 bytes of binary key material")
    return secret
def _subscription(row) -> WebhookSubscription:
    destination_url = str(row["destination_url"])
    scheme, host, port, scope = _validate_destination(
        destination_url, allow_non_loopback=True
    )
    host = "loopback" if scope == "loopback" else host
    destination = WebhookDestination(scheme, host, port, scope)
    return WebhookSubscription(
        str(row["subscription_id"]), str(row["project_id"]), destination,
        tuple(json.loads(str(row["events_json"]))), str(row["state"]),
        str(row["cursor_event_id"]) if row["cursor_event_id"] else None,
        str(row["created_at"]), str(row["updated_at"]),
    )


def _delivery(row) -> WebhookDelivery:
    return WebhookDelivery(row[0], *row[2:])
def public_webhook_subscription_json(subscription: WebhookSubscription) -> dict[str, object]:
    """Serialize safe subscription metadata without the registered destination URL."""
    return asdict(subscription)
def public_webhook_delivery_json(delivery: WebhookDelivery) -> dict[str, object]:
    """Serialize durable delivery state without destination or signing material."""
    return asdict(delivery)
