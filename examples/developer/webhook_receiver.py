# SPDX-License-Identifier: MIT
"""Receive and verify one signed RecastRoom webhook on the local loopback."""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import hmac
import json
import sys
import threading


class ReceiverState:
    def __init__(self, secret: bytes) -> None:
        self.secret, self.event = secret, threading.Event()
        self.receipt: dict[str, object] | None = None


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if self.path != "/webhook":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        if not 1 <= length <= 1_048_576:
            self.send_error(413)
            return
        body = self.rfile.read(length)
        stamp = self.headers.get("X-OpenJutsu-Timestamp", "")
        signed = stamp.encode("utf-8") + b"." + body
        expected = "sha256=" + hmac.new(self.server.receiver_state.secret, signed,
                                        hashlib.sha256).hexdigest()
        actual = self.headers.get("X-OpenJutsu-Signature", "")
        if not stamp or not hmac.compare_digest(actual, expected):
            self._respond(401, {"error": {"code": "INVALID_SIGNATURE"}})
            return
        try:
            payload = json.loads(body)
            event = payload["event"]
            assert payload["event_id"] == event["event_id"]
            assert payload["spec"] == "openjutsu.webhook.v1"
        except (ValueError, KeyError, TypeError, AssertionError):
            self._respond(422, {"error": {"code": "INVALID_WEBHOOK_PAYLOAD"}})
            return
        state = self.server.receiver_state
        state.receipt = {
            "event_id": payload["event_id"], "event_kind": event["kind"],
            "subscription_id": payload["subscription_id"], "signature_verified": True,
        }
        state.event.set()
        self._respond(200, {"received": True})

    def _respond(self, status: int, payload: dict[str, object]) -> None:
        content = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, _format: str, *_args: object) -> None:
        return None


def main() -> int:
    """Run until exactly one correctly signed webhook is accepted."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8877)
    parser.add_argument("--secret", required=True)
    args = parser.parse_args()
    secret = args.secret.encode("utf-8")
    if not 16 <= len(secret) <= 256:
        print(json.dumps({"error": {"code": "INVALID_SIGNING_MATERIAL",
                                    "message": "Use 16 to 256 bytes."}}), file=sys.stderr)
        return 2
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    except OSError:
        print(json.dumps({"error": {"code": "RECEIVER_UNAVAILABLE",
                                    "message": "Choose another local port."}}), file=sys.stderr)
        return 2
    state = ReceiverState(secret)
    server.receiver_state = state  # type: ignore[attr-defined]
    server.timeout = 0.1
    print(json.dumps({"listening": True, "host": "loopback", "port":
                      server.server_address[1]}), flush=True)
    try:
        while not state.event.is_set():
            server.handle_request()
    finally:
        server.server_close()
    print(json.dumps(state.receipt, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
