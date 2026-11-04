# API examples

Start from a checkout with the `docs/QUICKSTART.md` commands, then use the
locally running app:

```bash
export RECASTROOM_WORKFLOW="$PWD/workflows/recastroom_h3_workflow.json"
uvicorn app.main:app --port 8768
```

## Health

```bash
curl --fail http://127.0.0.1:8768/api/health
```

```json
{
  "ok": true,
  "workflow": "recastroom_h3_workflow.json",
  "workflow_exists": true,
  "backend": "legacy"
}
```

## Home page

```bash
curl --fail http://127.0.0.1:8768/ >/dev/null
```

The response is the HTML UI shown in `docs/images/app-landing.png`.

## Workflow catalog

```bash
curl --fail http://127.0.0.1:8768/api/workflows
```

The response identifies the production Recast Room workflow, the advanced custom
graph path, and concept lanes that are intentionally unavailable in this release.
Use `/api/recipes/v1` for typed manifests: availability is readiness-derived, and concepts expose no runnable action.

## Production desk operation

```bash
curl --fail http://127.0.0.1:8768/api/projects/PROJECT_ID/recipe-operations \
  -H 'Content-Type: application/json' \
  -d '{"recipe_id":"recast-room","recipe_version":"v1","recipe_manifest_sha256":"MANIFEST_SHA256","scene_revision_id":"SCENE_ID","shot_id":"SHOT_ID","character_version":["CHARACTER_ID",1],"seed":117,"rights_attested":true}'
```

This binds the typed recipe identity/hash into durable operation provenance and returns deterministic dry-run readiness, runtime/cost facts, and the current queue. It never submits a provider attempt.

## Durable queue

```bash
curl --fail http://127.0.0.1:8768/api/projects/PROJECT_ID/queue
```

Queue reads project durable SQLite attempts/events. Reconcile and cancel requests append intent only; neither invokes a provider.

## Recipe packages

```bash
curl --fail --get \
  http://127.0.0.1:8768/api/projects/PROJECT_ID/recipe-packages/PACKAGE_ID/export \
  --data-urlencode "owner_approved=true" \
  --data-urlencode "source=Owner project" \
  --data-urlencode "license=MIT" \
  --data-urlencode "wording=Owner-approved private transfer."
```

The response contains a deterministic private package, exact package-byte SHA-256, and the separate manifest-content SHA-256. Import the package JSON with `POST /api/projects/PROJECT_ID/recipe-packages`; malformed or tampered packages are refused before mutation and never start execution.

### Local recipe gallery

```bash
curl --fail --get http://127.0.0.1:8768/api/recipes/v1/gallery \
  --data-urlencode "limit=9" --data-urlencode "offset=0"
```

Only packages explicitly approved for the local gallery are listed. Entries are deterministic, paginated, public-safe, and expose provenance plus runtime/model/cost facts. Gallery import reuses the strict package endpoint and never starts execution.

## Archive.org source discovery

RecastRoom can discover candidate source footage from allowlisted Archive.org
video collections without an API key:

```bash
curl --fail --get http://127.0.0.1:8768/api/archive/sources \
  --data-urlencode "query=driving" \
  --data-urlencode "collection=prelinger" \
  --data-urlencode "limit=12"
```

The endpoint returns titles, Archive identifiers, explicit license URLs where
available, and a rights verdict. Items without an explicit public-domain license
are marked `review_required: true`; discovery never bypasses the preparation
operator attestation.

## Prepare a workflow

Prepare is local and does not contact a model service. Use media that you own or
are licensed to modify:

```bash
curl --fail http://127.0.0.1:8768/api/prepare \
  -F "source=@source.mp4;type=video/mp4" \
  -F "reference_1=@reference-1.png;type=image/png" \
  -F "reference_2=@reference-2.png;type=image/png" \
  -F "words=@words.json;type=application/json" \
  -F "identity=the authorized replacement performer shown in the references" \
  -F "rights_attested=true" \
  -F "seed=49"
```

The response contains the preflight scene report, a job ID, public filenames,
and two download URLs:

```json
{
  "job_id": "example-job-id",
  "scene": {"recommended": true},
  "manifest": {"rights_attested": true, "seed": 49},
  "workflow_url": "/api/jobs/example-job-id/workflow",
  "prompt_url": "/api/jobs/example-job-id/prompt"
}
```

Omitting `rights_attested=true` returns HTTP 422. The API deliberately returns
filenames rather than checkout-local absolute paths.

To replace the bundled Recast Room template for one job, add a RecastRoom-compatible
Comfy API graph:

```bash
  -F "workflow=@custom-recast.json;type=application/json"
```

Custom graphs must retain the required planner, conditioning, timed-audio,
exact-audio-lock, and output nodes. Invalid graphs fail preparation with HTTP 422;
rights, source routing, and review behavior remain enforceable.

## Download prepared artifacts

```bash
curl --fail http://127.0.0.1:8768/api/jobs/example-job-id/workflow > workflow.json
curl --fail http://127.0.0.1:8768/api/jobs/example-job-id/prompt > prompt.txt
```

`workflow.json` is ComfyUI API format and can be inspected or queued in a
compatible local runtime.

## Generation endpoints

Generation requires a local ComfyUI runtime; do not call it as part of the
credential-free release smoke test.

```bash
curl --fail -X POST http://127.0.0.1:8768/api/jobs/example-job-id/run
curl --fail http://127.0.0.1:8768/api/jobs/example-job-id/status
curl --fail http://127.0.0.1:8768/api/jobs/example-job-id/artifacts/final > final.mp4
```
