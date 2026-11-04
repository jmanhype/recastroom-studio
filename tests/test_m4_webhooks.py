# SPDX-License-Identifier: MIT
"""Real SQLite, FastAPI process, and loopback receiver proofs for durable webhooks."""
from __future__ import annotations
from dataclasses import dataclass
import hashlib
import hmac
import json
from pathlib import Path
import socket
from types import SimpleNamespace
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import pytest
import requests
from openjutsu.event_projection import EventProjectionService
from openjutsu.m1_types import ExecutionMode
from openjutsu.config import load_settings
from openjutsu.webhook_service import (
    WebhookError,
    WebhookService,
)
from openjutsu.webhook_contracts import (
    public_webhook_delivery_json,
    public_webhook_subscription_json,
)
from openjutsu.workspace_store import WorkspaceStore
from test_m1_resolution import _resolve, _workspace
from tools.foundation_runtime import FoundationServer, free_loopback_port
PRIVATE_MARKERS = ("/users/", "/tmp/", "workspace.sqlite3", "asset_id", "api_key",
                   "credential", "authorization:", "127.0.0.1", "localhost")
SUCCESS_SECRET = b"local-receiver-secret-01"
WRONG_SECRET = b"wrong-receiver-secret-99"
@dataclass(frozen=True)
class ReceiverRoute:
    path: str
    secret: bytes
    statuses: tuple[int, ...]
    delay_seconds: float = 0.0
    redirect_url: str | None = None
class _Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        server = self.server
        route = server.routes[self.path]
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        stamp = self.headers.get("X-OpenJutsu-Timestamp", "")
        expected = "sha256=" + hmac.new(
            route.secret, f"{stamp}.".encode("utf-8") + body, hashlib.sha256
        ).hexdigest()
        verified = hmac.compare_digest(
            self.headers.get("X-OpenJutsu-Signature", ""), expected
        )
        response_status = 401 if not verified else route.statuses[
            min(server.attempts[self.path], len(route.statuses) - 1)
        ]
        with server.lock:
            if verified:
                server.attempts[self.path] += 1
            server.receipts.append(SimpleNamespace(
                path=self.path, body=body,
                headers={str(key): str(value) for key, value in self.headers.items()},
                signature_verified=verified, response_status=response_status,
            ))
        if route.delay_seconds:
            threading.Event().wait(route.delay_seconds)
        self.send_response(response_status)
        if route.redirect_url is not None:
            self.send_header("Location", route.redirect_url)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"received":true}')
    def log_message(self, *_args: object) -> None:
        return
class LocalWebhookReceiver:
    """An owned real HTTP process boundary; it never impersonates requests."""
    def __init__(self, routes: tuple[ReceiverRoute, ...], *, host: str = "127.0.0.1") -> None:
        self._host = host
        self._server = ThreadingHTTPServer((host, 0), _Handler)
        self._server.routes = {route.path: route for route in routes}
        self._server.receipts = []
        self._server.attempts = {route.path: 0 for route in routes}
        self._server.lock = threading.Lock()
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
    def url(self, path: str) -> str:
        return f"http://{self._host}:{self._server.server_address[1]}{path}"
    @property
    def receipts(self) -> tuple[SimpleNamespace, ...]:
        with self._server.lock:
            return tuple(self._server.receipts)
    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
def _attempt_workspace(tmp_path: Path):
    store, scene_id, *character = _workspace(tmp_path)
    operation = _resolve(store, scene_id, tuple(character))
    attempt = store.authorize_attempt(
        operation, "webhooks", ExecutionMode.DRY_RUN, None
    )
    return store, operation, attempt
def _append_event(store: WorkspaceStore, attempt_id: str, kind: str):
    with store._transaction() as db:
        store._event(db, attempt_id, kind, {"public": True})
    events = EventProjectionService(store).list(store.list_projects()[0].project_id)
    return next(event for event in events if event.kind == kind)
def _assert_public(value: object) -> None:
    text = json.dumps(value, sort_keys=True).casefold()
    assert not any(marker in text for marker in PRIVATE_MARKERS)
def _webhook_rows(root: Path, table: str) -> tuple[tuple, ...]:
    with sqlite3.connect(root / "workspace.sqlite3") as db:
        return tuple(db.execute(f"SELECT * FROM {table}").fetchall())
def test_webhook_registration_validation_serialization_and_restart(tmp_path: Path) -> None:
    store, operation, _attempt = _attempt_workspace(tmp_path)
    enabled = load_settings({"RECASTROOM_WEBHOOK_ALLOW_NON_LOOPBACK": "1"})
    assert (load_settings({}).webhook_allow_non_loopback,
            enabled.webhook_allow_non_loopback) == (False, True)
    with pytest.raises(ValueError, match="WEBHOOK_ALLOW_NON_LOOPBACK"):
        load_settings({"RECASTROOM_WEBHOOK_ALLOW_NON_LOOPBACK": "yes"})
    service = WebhookService(store)
    subscription = service.register(
        operation.project_id, "http://127.0.0.1:8919/receiver",
        b"receiver-secret-012345", ("authorized",),
    )
    public = public_webhook_subscription_json(subscription)
    assert public["destination"] == {
        "scheme": "http",
        "host": "loopback",
        "port": 8919,
        "scope": "loopback",
    }
    _assert_public(public)
    assert service.list(operation.project_id) == (subscription,)
    assert WebhookService(WorkspaceStore(store.root)).list(operation.project_id) == (subscription,)
    assert _webhook_rows(store.root, "webhook_subscriptions")
    with sqlite3.connect(store.root / "workspace.sqlite3") as db:
        assert db.execute("SELECT name FROM schema_migrations WHERE version=9").fetchone() == (
            "signed_durable_webhooks",)
    invalid = (
        ("ftp://127.0.0.1/receiver", b"receiver-secret-012345", ("*",)),
        ("https://notifications.example/receiver", b"receiver-secret-012345", ("*",)),
        ("http://notifications.example/receiver", b"receiver-secret-012345", ("*",)),
        ("http://127.0.0.1:8919/receiver?token=secret", b"receiver-secret-012345", ("*",)),
        ("http://127.0.0.1:8919/receiver", b"short", ("*",)),
        ("http://127.0.0.1:8919/receiver", b"receiver-secret-012345", ("*", "ready")),
    )
    for url, secret, events in invalid:
        with pytest.raises(WebhookError):
            service.register(operation.project_id, url, secret, events)
    remote = WebhookService(store, allow_non_loopback=True).register(
        operation.project_id, "https://notifications.example/receiver", b"receiver-secret-012345",
    )
    assert public_webhook_subscription_json(remote)["destination"]["host"] == (
        "notifications.example"
    )
    assert WebhookService(store, allow_non_loopback=True).list(
        operation.project_id
    ) == (subscription, remote)
    service.delete(operation.project_id, remote.subscription_id)
    assert WebhookService(store).list(operation.project_id)[1].state == "deleted"
def test_real_api_dispatch_signs_receipt_and_rejects_bad_signature(tmp_path: Path) -> None:
    store, operation, attempt = _attempt_workspace(tmp_path)
    receiver = LocalWebhookReceiver(
        (
            ReceiverRoute("/verified", SUCCESS_SECRET, (200,)),
            ReceiverRoute("/invalid-signature", SUCCESS_SECRET, (200,)),
        )
    )
    server = FoundationServer(free_loopback_port(), store.root,
                              tmp_path / "webhook-server.log", test_lifespan="off")
    server.start()
    try:
        base = f"{server.base_url}/api/developer/v1/projects/{operation.project_id}/webhooks"
        refused = requests.post(base, json={
            "url": "https://notifications.example/receiver", "secret": "secret-0123456789"
        }, timeout=10)
        assert refused.status_code == 422
        error = refused.json()["error"]
        assert (error["code"], bool(error["request_id"])) == ("INVALID_WEBHOOK_REGISTRATION", True)
        _assert_public(refused.json())
        registrations = (
            ("/verified", SUCCESS_SECRET.decode("utf-8")),
            ("/invalid-signature", WRONG_SECRET.decode("utf-8")),
        )
        subscriptions = []
        for path, secret in registrations:
            response = requests.post(base, json={"url": receiver.url(path), "secret": secret}, timeout=10)
            assert response.status_code == 201
            body = response.json()
            _assert_public(body)
            subscriptions.append(body["subscription_id"])
        event = _append_event(store, attempt.id, "authorized")
        dispatch = WebhookService(
            WorkspaceStore(store.root), timeout_seconds=0.25,
            retry_delays_seconds=(0.0, 0.0, 0.0),
        )
        with requests.Session() as session:
            outcomes = dispatch.dispatch_pending(operation.project_id, session.post)
            duplicate = dispatch.dispatch_pending(operation.project_id, session.post)
            final = ()
            for _ in range(3):
                final = dispatch.dispatch_pending(operation.project_id, session.post)
        by_subscription = {item.subscription_id: item for item in outcomes}
        verified_delivery = by_subscription[subscriptions[0]]
        invalid_delivery = {item.subscription_id: item for item in final}[subscriptions[1]]
        assert (verified_delivery.status, verified_delivery.attempts,
                verified_delivery.response_status, verified_delivery.error_code) == (
            "succeeded", 1, 200, "HTTP_2XX")
        duplicate_by_subscription = {item.subscription_id: item for item in duplicate}
        assert (duplicate_by_subscription[subscriptions[0]].attempts,
                duplicate_by_subscription[subscriptions[1]].attempts) == (1, 2)
        assert (invalid_delivery.status, invalid_delivery.attempts,
                invalid_delivery.response_status, invalid_delivery.error_code) == (
            "dead", 4, 401, "HTTP_4XX")
        verified = [item for item in receiver.receipts if item.path == "/verified"]
        rejected = [item for item in receiver.receipts if item.path == "/invalid-signature"]
        assert len(verified) == 1
        assert len(rejected) == 4
        assert all(not item.signature_verified for item in rejected)
        receipt = verified[0]
        payload = json.loads(receipt.body)
        assert payload == {
            "event": event.as_dict(),
            "event_id": event.event_id,
            "spec": "openjutsu.webhook.v1",
            "subscription_id": subscriptions[0],
            "timestamp": receipt.headers["X-OpenJutsu-Timestamp"],
        }
        assert receipt.body == json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        signed = receipt.headers["X-OpenJutsu-Timestamp"].encode() + b"." + receipt.body
        expected_signature = "sha256=" + hmac.new(
            SUCCESS_SECRET, signed, hashlib.sha256
        ).hexdigest()
        assert receipt.headers["X-OpenJutsu-Signature"] == expected_signature
        assert (receipt.headers["X-OpenJutsu-Subscription-Id"],
                receipt.headers["X-OpenJutsu-Event-Id"]) == (subscriptions[0], event.event_id)

        listed = requests.get(base, timeout=10)
        assert listed.status_code == 200
        assert [item["subscription_id"] for item in listed.json()] == subscriptions
        _assert_public(listed.json())
        listed_text = json.dumps(listed.json())
        assert "secret" not in listed_text
        assert receiver.url("/verified") not in listed_text
        deleted = requests.delete(f"{base}/{subscriptions[0]}", timeout=10)
        missing = requests.delete(f"{base}/whk_does_not_exist", timeout=10)
        assert deleted.status_code == 200
        assert deleted.json() == {"subscription_id": subscriptions[0], "state": "deleted"}
        assert (missing.status_code, missing.json()["error"]["code"]) == (404, "WEBHOOK_NOT_FOUND")
        _assert_public(missing.json())
    finally:
        server.stop()
        receiver.stop()
def test_real_loopback_redirect_never_reaches_disapproved_destination(tmp_path: Path) -> None:
    store, operation, attempt = _attempt_workspace(tmp_path)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("192.0.2.1", 1))
        non_loopback = probe.getsockname()[0]
    assert not non_loopback.startswith("127.")
    disapproved = LocalWebhookReceiver(
        (ReceiverRoute("/disapproved", SUCCESS_SECRET, (200,)),), host=non_loopback)
    redirect = ReceiverRoute("/redirect", SUCCESS_SECRET, (307,),
                             redirect_url=disapproved.url("/disapproved"))
    approved = LocalWebhookReceiver((redirect,))
    service = WebhookService(store, retry_delays_seconds=(0.0, 0.0, 0.0))
    service.register(operation.project_id, approved.url("/redirect"), SUCCESS_SECRET,
                     ("redirect_probe",))
    event = _append_event(store, attempt.id, "redirect_probe")
    try:
        with requests.Session() as session:
            outcomes = service.dispatch_pending(operation.project_id, session.post)
        delivery = outcomes[0]
        assert (delivery.event_id, delivery.status, delivery.attempts,
                delivery.response_status, delivery.error_code) == (
            event.event_id, "retrying", 1, 307, "HTTP_3XX")
        assert len(approved.receipts) == 1 and approved.receipts[0].signature_verified
        assert approved.receipts[0].body.startswith(b'{"event":')
        assert disapproved.receipts == ()
    finally:
        approved.stop()
        disapproved.stop()
def test_real_receiver_retries_timeouts_and_survives_app_restart(tmp_path: Path) -> None:
    store, operation, attempt = _attempt_workspace(tmp_path)
    routes = (
        ReceiverRoute("/client-error", SUCCESS_SECRET, (400, 400, 400, 400)),
        ReceiverRoute("/server-error", SUCCESS_SECRET, (500, 500, 500, 500)),
        ReceiverRoute("/timeout", SUCCESS_SECRET, (200,), delay_seconds=0.12),
        ReceiverRoute("/newer-success", SUCCESS_SECRET, (200,)),
    )
    receiver = LocalWebhookReceiver(routes)
    server = FoundationServer(free_loopback_port(), store.root,
                              tmp_path / "webhook-restart-first.log", test_lifespan="off")
    server.start()
    try:
        base = f"{server.base_url}/api/developer/v1/projects/{operation.project_id}/webhooks"
        for route in routes:
            event_filter = "success_probe" if route.path == "/newer-success" else "retry_probe"
            payload = {"url": receiver.url(route.path), "secret": SUCCESS_SECRET.decode(),
                       "events": (event_filter,)}
            assert requests.post(base, json=payload, timeout=10).status_code == 201
    finally:
        server.stop()
    failed_event = _append_event(store, attempt.id, "retry_probe")
    success_event = _append_event(store, attempt.id, "success_probe")
    dispatch = WebhookService(
        WorkspaceStore(store.root), timeout_seconds=0.05,
        retry_delays_seconds=(0.0, 0.0, 0.0),
    )
    with requests.Session() as session:
        for _ in range(4):
            outcomes = dispatch.dispatch_pending(operation.project_id, session.post)
    final = {item.subscription_id: item for item in outcomes}
    by_error = {item.error_code: item for item in final.values()}
    assert set(by_error) == {"HTTP_2XX", "HTTP_4XX", "HTTP_5XX", "WEBHOOK_TIMEOUT"}
    assert (by_error["HTTP_2XX"].event_id, by_error["HTTP_2XX"].attempts) == (
        success_event.event_id, 1)
    for delivery in (by_error["HTTP_4XX"], by_error["HTTP_5XX"], by_error["WEBHOOK_TIMEOUT"]):
        assert delivery.status == "dead" and delivery.attempts == 4
        assert delivery.next_eligibility_at
        assert public_webhook_delivery_json(delivery)["attempts"] == 4
    assert by_error["WEBHOOK_TIMEOUT"].response_status is None

    for route in routes:
        receipts = [item for item in receiver.receipts if item.path == route.path]
        assert len(receipts) == (1 if route.path == "/newer-success" else 4)
        assert all(item.signature_verified for item in receipts)
    assert len(_webhook_rows(store.root, "webhook_deliveries")) == 4
    persisted = {item.subscription_id: item for item in dispatch.list(operation.project_id)}
    assert persisted[by_error["HTTP_2XX"].subscription_id].cursor_event_id == success_event.event_id
    assert all(persisted[item.subscription_id].cursor_event_id is None
               for item in final.values() if item.event_id == failed_event.event_id)

    second = FoundationServer(free_loopback_port(), store.root,
                              tmp_path / "webhook-restart-second.log", test_lifespan="off")
    second.start()
    try:
        listed = requests.get(
            f"{second.base_url}/api/developer/v1/projects/{operation.project_id}/webhooks", timeout=10
        )
        assert listed.status_code == 200
        assert [item["state"] for item in listed.json()] == ["active"] * 4
        _assert_public(listed.json())
    finally:
        second.stop()
        receiver.stop()
# End of file
