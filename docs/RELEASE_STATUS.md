# Release status

RecastRoom Studio `0.4.0` is a local-first production preview for
performance-preserving dialogue recasting and shot repair.

## Current capabilities

- FastAPI studio and static web workspace
- Default local preview mode
- One-person guided recasting
- Multi-person casting plans and a three-target joint H3 lane
- Shot timeline and selective rerender navigation
- Whole-frame, regional-matte, and source-composite native effects
- Native camera viewport transforms, comparison, review, and fixed export
- Durable developer events, CLI controls, signed webhooks, evidence export, and MCP tools
- Local ComfyUI runner
- Hosted Comfy adapter
- Whisper-compatible word timing
- Permission declaration gate
- Media preflight and review artifacts
- Public overview and local review tools
- Public media kit with hero, showreel, teaser, and proof assets
- Recorded official Comfy API SDK proof beside a visibly distinct no-inference preview
- Pre-spend hosted SDK configuration gate and sanitized recovery state
- Automated application, API, workflow, and browser tests

## Verification

The v0.4 development suite reports:

```text
518 passed
```

CI runs the same suite on Python 3.11 and 3.12.

## Execution boundary

- Local ComfyUI execution is supported after a compatible renderer is connected.
- Hosted Comfy execution is implemented and fails closed until a compatible
  deployment, credentials, and asset bridge are configured. Missing hosted
  configuration is rejected before a job enters `queued`.
- Preview mode does not load model weights and is not H3 inference.

## Scope

The guided workflow is tuned for one performer in a continuous dialogue shot.
The advanced joint workflow supports three explicit targets. Native effects and
camera viewport operations are deterministic local media transforms, not
generative VFX or 3D novel-view synthesis.
