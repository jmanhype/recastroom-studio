# Plan: M3 — RecastRoom Studio Surface

**Generated:** 2026-11-02  
**Estimated complexity:** High  
**Status:** Proposed — awaiting operator approval before implementation

## Overview

M3 turns the accepted one-person and three-person execution engine into a coherent production surface without turning RecastRoom into a generic video studio. Every feature must make the focused dialogue-recast job clearer, more reproducible, more controllable, or easier to review.

```text
typed Recipe Manifest v1
  → truthful runtime/model/cost roles
  → validated recipe import/export
  → local SQLite queue and restart recovery
  → recipe-aware take/review production desk
  → public-safe recipe gallery
  → M3 restart/E2E promotion gate
```

## Current state and gaps

M2 is complete. The codebase already has durable projects/assets/scenes/shots/attempts/events, one-person and three-person H3 paths, take review, reversible selection, fixed edits/exports, a read-only timeline, append-only per-target QC, provenance packs, and a managed SQLite worker.

The M3 gaps are:

1. `studio_catalog.py` is static and still labels completed multi-person execution as concept.
2. Internally pinned recipes have no typed, shareable manifest.
3. Runtime/model/cost roles are not represented consistently in one catalog contract.
4. Durable attempts exist, but there is no queue-first user projection or restart-visible surface.
5. Timeline, review, selection, rerender, and export controls are split across advanced panels.
6. There is no safe recipe package/gallery boundary.

## Design rules

- **Focused job:** recipes serve performance-preserving dialogue recasting. Generic VFX/camera/avatar recipes stay concept lanes.
- **Fail closed:** unknown graph, unsupported runtime, missing model, or malformed package makes a recipe unavailable.
- **Declarative recipes only:** shared JSON contains no Python/JavaScript, shell commands, runtime-fetched URLs, or credentials.
- **Public-safe exports:** no local paths, asset IDs, private project history, or tokens.
- **Local-first queue:** SQLite remains the queue source of truth. No Redis, Celery, or external broker.
- **Truthful cost:** estimate, local hardware, and settled-invoice states remain distinct.
- **No new spend:** implementation/tests use deterministic dry-run/CPU paths. Real H3 requires a separate numeric owner cap.
- **Compatibility:** the existing `GET /api/workflows` response shape and all
  accepted M1/M2 API/browser flows remain supported while the typed recipe API
  is introduced.

## Prerequisites

- Accepted M2 state.
- FastAPI/pytest environment.
- Real Chrome/Playwright.
- FFmpeg/ffprobe through existing trusted tool resolution.
- No cloud credentials or network dependency.

---

# Sprint 1 — Recipe Manifest and truthful catalog

**Goal:** Define the typed contract consumed by every later M3 surface.

**Demo/Validation:** `GET /api/workflows` returns validated recipe cards; completed multi-person recast is production-capable; concepts are clearly non-runnable; malformed manifests never reach the catalog.

### Task 1.1 — Recipe Manifest v1 DTOs

- **Location:** `src/openjutsu/recipe_manifest.py`, `tests/test_m3_recipe_manifest.py`
- **Description:** Add frozen DTOs: `RecipeManifest`, `RecipeInputContract`, `RecipeRuntimeRole`, `RecipeModelRole`, `RecipeCostPolicy`, `RecipeReviewPolicy`, and `RecipePackage`.
- **Complexity:** 7/10
- **Dependencies:** none.
- **Acceptance Criteria:**
  - schema version 1 only;
  - safe IDs/version fields;
  - canonical hash excludes its self-referential field;
  - unknown fields fail closed;
  - deterministic JSON round-trip;
  - tampered hash fails.

### Task 1.2 — Runtime/model/cost roles

- **Location:** `src/openjutsu/recipe_manifest.py`, `src/openjutsu/readiness.py`, `tests/test_m3_recipe_manifest.py`, `tests/test_backend_readiness.py`
- **Description:** Allow `dry_run`, `local_comfyui`, `official_sdk`, and `retained_replay`. Each recipe declares graph hash, model filenames/roles, readiness check, concurrency policy, and cost policy.
- **Complexity:** 8/10
- **Dependencies:** 1.1.
- **Acceptance Criteria:**
  - provider estimates expose basis and uncertainty;
  - settled-invoice wording cannot be inferred from an estimate;
  - unsupported role/runtime fails;
  - readiness returns an actionable missing dependency.

### Task 1.3 — Live catalog from manifests

- **Location:** `src/openjutsu/studio_catalog.py`, `app/main.py`, `app/recipe_api.py`, `app/web/studio.js`, `tests/test_m3_catalog.py`
- **Description:** Replace hard-coded card construction with built-in manifests: one-person Recast Room (production), multi-person joint recast (production), custom compatible graph (advanced), and clearly separated concepts.
- **Complexity:** 7/10
- **Dependencies:** 1.1–1.2.
- **Acceptance Criteria:**
  - `GET /api/workflows` retains its current public shape for existing clients;
  - the typed surface is versioned separately as `GET /api/recipes/v1`;
  - runnable only when readiness passes;
  - `availability_reason` is explicit;
  - concept cards expose no action button;
  - runtime/model/cost roles render accurately.

### Task 1.4 — Manifest repository

- **Location:** `src/openjutsu/recipe_manifest_service.py`, `src/openjutsu/workspace_store.py`, `tests/test_m3_recipe_repository.py`
- **Description:** Store imported manifests as protected immutable assets. Built-ins remain code-owned.
- **Complexity:** 7/10
- **Dependencies:** 1.1–1.3.
- **Acceptance Criteria:**
  - same ID/version is idempotent;
  - changed bytes with same ID/version fail;
  - imports cannot overwrite built-ins;
  - listings separate built-in/project recipes;
  - state survives SQLite reopen.

---

# Sprint 2 — Safe recipe import/export packages

**Goal:** Make recipes shareable without executable content or private state.

**Demo/Validation:** export a public-safe package, import it into a fresh project, reject tampering/executable fields/URL/path leakage, and expose the recipe only after validation.

### Task 2.1 — Canonical package export

- **Location:** `src/openjutsu/recipe_package_service.py`, `app/recipe_api.py`, `tests/test_m3_recipe_packages.py`
- **Description:** Export deterministic JSON containing manifest, graph hash, model metadata, runtime/review/cost policies, provenance wording, and package hashes.
- **Complexity:** 7/10
- **Dependencies:** Sprint 1.
- **Acceptance Criteria:**
  - export marks a package shareable only after explicit owner approval;
  - license/source/provenance wording is required before export;
  - deterministic canonical bytes;
  - byte and content hashes are distinct and exposed;
  - no protected media, project IDs, local paths, or asset IDs.

### Task 2.2 — Strict package import

- **Location:** `src/openjutsu/recipe_package_service.py`, `src/openjutsu/workspace_store.py`, `app/recipe_api.py`, `tests/test_m3_recipe_import.py`
- **Description:** Validate declarative packages before any mutation, then store as a protected immutable asset.
- **Complexity:** 9/10
- **Dependencies:** 2.1.
- **Acceptance Criteria:**
  - rejects bad/missing canonical hash;
  - rejects duplicate ID/version with different bytes;
  - rejects executable fields and arbitrary runtime URL fetching;
  - rejects unsupported graph/model role;
  - failure inserts no rows/assets.

### Task 2.3 — Package API and browser flow

- **Location:** `app/recipe_api.py`, `app/web/studio.js`, `app/web/styles.css`, `tests/test_m3_recipe_browser.py`
- **Description:** Add recipe list/import/export routes and a real browser flow with actionable errors.
- **Complexity:** 8/10
- **Dependencies:** 2.1–2.2.
- **Acceptance Criteria:**
  - valid package imports and exports in real Chrome;
  - malformed upload remains visibly refused;
  - import never starts execution;
  - state survives reopen.

---

# Sprint 3 — Durable queue surface

**Goal:** Make pending/in-flight work visible and recoverable using existing SQLite state.

**Demo/Validation:** queue a deterministic dry-run job, restart app/worker, see state survive, and never auto-retry ambiguous remote work.

### Task 3.1 — Queue projection

- **Location:** `src/openjutsu/queue_service.py`, `src/openjutsu/attempt_worker.py`, `src/openjutsu/workspace_store.py`, `tests/test_m3_queue.py`
- **Description:** Project real attempts/events into `queued`, `preparing`, `running`, `downloading`, `completed`, `failed`, `reconcile_needed`, or `owner_blocked`.
- Do not create a second generic queue table; reuse the accepted attempt/event
  and worker-epoch contracts unless a projection-specific migration is proven
  unavoidable.
- **Complexity:** 8/10
- **Dependencies:** Sprint 1.
- **Acceptance Criteria:**
  - derives only from real SQLite records;
  - `submitting` ambiguity becomes reconcile-needed;
  - dry-run/replay are labeled non-inference;
  - deterministic ordering;
  - restart-safe.

### Task 3.2 — Queue API

- **Location:** `app/queue_api.py`, `tests/test_m3_queue_api.py`
- **Description:** Add read-only queue list/detail routes and intent-only reconcile/cancel routes.
- **Complexity:** 7/10
- **Dependencies:** 3.1.
- **Acceptance Criteria:**
  - reads mutate nothing;
  - reconcile/cancel append intent only;
  - no second provider submission;
  - owner-blocked states include next action;
  - responses are public-safe.

### Task 3.3 — Queue UI

- **Location:** `app/web/queue.js`, `app/web/index.html`, `app/web/styles.css`, `tests/test_m3_queue_browser.py`
- **Description:** Show recipe/version, shot/target count, runtime, state, last event, estimate basis, next action, and valid controls.
- **Complexity:** 8/10
- **Dependencies:** 3.1–3.2.
- **Acceptance Criteria:**
  - survives refresh;
  - reconcile-needed clearly says remote outcome may exist;
  - no fake progress;
  - blocked actions are disabled with reasons.

---

# Sprint 4 — Recipe-aware production desk

**Goal:** Integrate recipe, readiness, queue, review, rerender, and export into one focused workflow.

**Demo/Validation:** choose scene/recipe, inspect readiness/cost, queue deterministic dry-run, review/select a keeper, request one controlled rerender, and export a fixed edit.

### Task 4.1 — Recipe-aware operations

- **Location:** `src/openjutsu/recipe_service.py`, `src/openjutsu/joint_operation_service.py`, `tests/test_m3_recipe_operations.py`
- **Description:** Bind manifests to existing M1 one-person and M2 joint operation paths.
- **Complexity:** 8/10
- **Dependencies:** Sprint 1.
- **Acceptance Criteria:**
  - manifest hash enters provenance;
  - existing M1/M2 fingerprints remain compatible;
  - unsupported job kind fails before attempt creation;
  - no private graph path crosses API.

### Task 4.2 — Production desk shell

- **Location:** `app/web/production_desk.js`, `app/web/index.html`, `app/web/styles.css`, `tests/test_m3_production_desk_browser.py`
- **Description:** Build `Recipe → Readiness → Queue → Review` as the primary focused workflow.
- **Complexity:** 9/10
- **Dependencies:** 1.3, 3.3, 4.1.
- **Acceptance Criteria:**
  - core `studio.js` loads before optional timeline, multi-review, and gallery
    scripts so the primary UI remains available even if an optional module fails;
  - one screen explains the current job;
  - exact missing dependency is visible;
  - deterministic dry-run is labeled;
  - paid work remains separate consent gate.

### Task 4.3 — Review and rerender controls

- **Location:** `app/web/production_desk.js`, `app/m1_api.py`, `src/openjutsu/timeline_service.py`, `tests/test_m3_review_rerender.py`
- **Description:** Preserve append-only review/selection and add one controlled rerender request per selected lane.
- **Complexity:** 8/10
- **Dependencies:** 4.2.
- **Acceptance Criteria:**
  - review history remains append-only;
  - ambiguous request key cannot be reused;
  - selected keeper is not silently replaced;
  - dry-run rerender completes without inference.

### Task 4.4 — Fixed edit/export integration

- **Location:** `src/openjutsu/edit_service.py`, `app/web/production_desk.js`, `tests/test_m3_export_integration.py`
- **Description:** Connect the desk to immutable edit revisions and checked exports.
- **Complexity:** 7/10
- **Dependencies:** 4.3.
- **Acceptance Criteria:**
  - later selections cannot mutate a saved edit;
  - audio policy remains exact;
  - output hash/artifact are visible;
  - invalid mappings fail before export.

---

# Sprint 5 — Public-safe recipe gallery

**Goal:** Enable discovery/reuse without exposing private media or workspace state.

### Task 5.1 — Gallery projection

- **Location:** `src/openjutsu/recipe_gallery.py`, `tests/test_m3_gallery.py`
- **Description:** Project approved package facts only.
- **Complexity:** 6/10
- **Acceptance Criteria:** deterministic ordering/pagination; private recipes excluded unless explicitly shareable; no paths/asset IDs; unreviewed recipes never marked production.

### Task 5.2 — Gallery API/UI

- **Location:** `app/recipe_api.py`, `app/web/gallery.js`, `app/web/index.html`, `app/web/styles.css`, `tests/test_m3_gallery_browser.py`
- **Description:** Production/advanced/concept tabs with readiness, cost basis, provenance, and import action.
- **Complexity:** 7/10
- **Acceptance Criteria:** import errors actionable; execution never starts from gallery; responsive desktop/mobile; keyboard accessible.
- The M3 gallery is local-first. Publishing a gallery feed or hosted package
  destination is owner-gated and out of scope.

---

# Sprint 6 — M3 capstone and promotion gate

### Task 6.1 — Completion gate

- **Location:** `src/openjutsu/m3_completion.py`, `docs/evidence/m3-studio-surface/gate.json`, `tests/test_m3_completion_gate.py`
- **Description:** Fail-closed checks for manifest, package, catalog, queue, restart, desk, review/rerender, export, gallery, and final operator acceptance.
- **Complexity:** 9/10
- **Acceptance Criteria:** missing operator acceptance leaves incomplete; damaged hash/row/package/graph/export fails; public gate has no private facts.

### Task 6.2 — Real restart E2E

- **Location:** `tests/test_m3_studio_e2e.py`, `tools/foundation_runtime.py`, `docs/evidence/m3-studio-surface/`
- **Description:** Fresh workspace → package import → recipe/source → dry-run queue → app restart → review/select → fixed export.
- **Complexity:** 9/10
- **Acceptance Criteria:** real Chrome/SQLite/FFmpeg; no mocks/spend; queue and evidence survive restart; screenshots/receipts retained.

### Task 6.3 — Documentation truth pass

- **Location:** `docs/ROADMAP.md`, `docs/ARCHITECTURE.md`, `docs/recipes/README.md`, `docs/evidence/m3-studio-surface/README.md`
- **Description:** Document schema, package safety, queue, desk, gallery, and v0.4 scope.
- **Complexity:** 5/10
- **Acceptance Criteria:** docs claim only implemented features; estimates never sound like invoices; v0.4 remains separate.
- Full M1/M2 regression suites remain green; no accepted historical evidence is
  rewritten.

## Review corrections already incorporated

1. Preserve the existing workflows endpoint and add a versioned recipe API.
2. Keep the queue as a projection over existing attempts/events; no duplicate
   generic queue.
3. Require explicit owner shareability approval plus provenance wording before
   package export.
4. Keep the M3 gallery local-first; hosted/public distribution is owner-gated.
5. Load core studio code before optional frontend modules.
6. Treat M1/M2 regression compatibility as a capstone gate requirement.

---

# Testing strategy

Per sprint:

```text
python -m compileall -q src app tests
python -m pytest <focused M3 tests> -q
node --check <changed JS files>
pvg verify <changed files> --format=text --include-tests
```

Final:

```text
python -m pytest -q
pvg gates <changed production files> --format text
```

Integration requirements:

- real SQLite/filesystem;
- real loopback FastAPI processes;
- real Chrome;
- real FFmpeg/ffprobe;
- deterministic dry-run/CPU only;
- no provider spend.

Public-safety scans must reject `/Users/`, `workspace.sqlite3`, `asset_id`, credential-like keys/tokens, and loopback URLs in exported packages/gallery/queue/gate responses.

## Risks

| Risk | Mitigation |
|---|---|
| Generic plugin marketplace creep | Job-kind allowlist and product-fit gate |
| Duplicate ambiguous provider jobs | Preserve request keys; reconcile-first |
| Cost overclaim | Separate estimate/local/settled states |
| Unsafe package import | Declarative-only strict validation before mutation |
| UX clutter | Four-stage focused desk; concepts stay separate |
| M1/M2 regression | Keep old suites green plus compatibility fixtures |
| Gallery privacy leak | Public projection DTO and redaction tests |

## Rollback

- Each sprint is independently revertible.
- Migrations remain additive.
- Unsafe import can disable package/gallery without breaking built-ins.
- Queue panel can be hidden without changing worker state.
- Advanced M1/M2 panels remain fallback if desk UX regresses.

## Recommended Paivot slicing

1. M3 recipe manifest foundation.
2. M3 safe recipe packages.
3. M3 durable queue surface.
4. M3 recipe-aware production desk.
5. M3 public gallery.
6. M3 capstone/promotion gate.

