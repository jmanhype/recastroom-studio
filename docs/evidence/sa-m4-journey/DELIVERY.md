# SA-M4 connected camera journey

## Scope

This capstone adds one real E2E-only proof for the already accepted SA-M4 camera path:

```text
Chrome inspection/preview
  → one local native camera transform
  → comparison
  → keeper review/selection
  → fixed edit/export/download
  → real server restart
  → owner-gated qualification variants
```

It adds no production implementation, provider path, GPU path, 3D path, retry path, or new fixture framework.

## Verification

Final story command:

```text
.venv/bin/python -m pytest -q tests/e2e/test_sa_m4_journey.py
```

Result:

```text
1 passed
```

Full suite:

```text
.venv/bin/python -m pytest -q
518 passed
```

The full-suite worktree used the canonical ignored M2 evidence and the repository venv through the standard worktree `.venv` link. No test was skipped.

## Real journey evidence

`browser-evidence.json` records:

- two real loopback server processes;
- real Chrome;
- one and only one `/native-cameras` POST;
- 45 total browser requests, all loopback;
- zero external provider calls;
- zero provider receipts;
- one operation, attempt, take, review, selection, edit revision, and export;
- identical SQLite hash before and after restart;
- one 320×180, 24-frame fixed edit whose export and download hashes match.

The durable visual evidence is:

- `facts-preview.png`
- `fixed-edit.png`
- `restart.png`
- local hash-listed `fixed-edit.mp4`

## Qualification boundary

The qualification variants independently produce:

| Variant | Required result |
|---|---|
| Missing owner authorization | `OWNER_BLOCKED / owner_authorization_missing` |
| Missing render artifact | `OWNER_BLOCKED / render_artifact_missing` |
| Unknown spend | `FAIL / spend_unknown` |
| Spend over cap | `FAIL / spend_over_cap` |

Every evaluator result records:

```text
provider_calls=0
network_calls=0
evaluator_performed_render=false
three_d_capability=false
```

The local browser transform is truthfully identified as `native_camera_transform`, `local_ffmpeg`, `is_3d=false`, and `NOT 3D novel-view`. The accepted owner-authorized live render remains the separate OJ-n753 evidence path; this E2E does not promote its local transform or synthetic qualification variants to a second live render.
