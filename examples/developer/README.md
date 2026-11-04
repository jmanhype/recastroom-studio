# RecastRoom v0.4 developer integration examples

These examples use v0.4 local HTTP, CLI, webhook, MCP, and evidence surfaces; they never configure hosted or paid work.

## Local prerequisite

```bash
./setup.sh
./run.sh
```

`run.sh` starts `RECASTROOM_BACKEND=dry_run` on loopback. Record a deterministic
project's `PROJECT_ID` and one `TAKE_ID`. Keep this second shell in the repository
root and use the setup interpreter explicitly (no activation required):

```bash
export PROJECT_ID="00000000000000000000000000000000"
export TAKE_ID="take-from-the-local-studio"
export REVIEW_NOTE="Operator reviewed the deterministic take"
export RECASTROOM_SERVER=http://127.0.0.1:8768
export EVIDENCE_OUTPUT=evidence.json
export WEBHOOK_PORT=8877
```

## HTTP status and events

```bash
.venv/bin/python examples/developer/api_status.py --project-id "$PROJECT_ID" --server "$RECASTROOM_SERVER"
```

Expected JSON has `health`, nonempty `queue`, and ordered `events`; unreachable output is JSON `SERVER_UNREACHABLE` with exit 2.

## Append-only take review

```bash
.venv/bin/python examples/developer/review_take.py "$TAKE_ID" --verdict needs_review --note "$REVIEW_NOTE" --server "$RECASTROOM_SERVER"
```

The response has review/take IDs; reviews append only and select nothing.

## Canonical evidence through API and CLI

```bash
.venv/bin/python examples/developer/export_evidence.py "$PROJECT_ID" --output "$EVIDENCE_OUTPUT" && shasum -a 256 "$EVIDENCE_OUTPUT"
```

The example compares real API and CLI bytes. `canonical_sha256` must match
`shasum`; `content_sha256` separately hashes the body before its final digest.

## Signed loopback webhook receipt

```bash
export WEBHOOK_SECRET="$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(32))')"
.venv/bin/python examples/developer/webhook_receiver.py --port "$WEBHOOK_PORT" --secret "$WEBHOOK_SECRET"
```

Register with the matching value and receiver URL. Events dispatch explicitly;
the receiver accepts only the timestamped HMAC-SHA-256 signature.

## Local MCP discovery and status

```bash
.venv/bin/python examples/developer/mcp_client.py --server "$RECASTROOM_SERVER"
```

It starts real MCP stdio, discovers tools, calls `recastroom_health`, and prints
public-safe JSON with `recastroom_mcp`.

## Safety boundary

- v0.4 is local-loopback deterministic work with no account, key, upload, or paid run.
- v0.5 hosted mode separately requires validation, abuse controls, spend caps,
  and security review; do not substitute its URLs here.
- Examples preserve rights, review, append-only history, and evidence verification.
- Keep IDs and signing material local; none are committed.

```bash
.venv/bin/python -m pytest tests/test_m4_examples.py -q
```
