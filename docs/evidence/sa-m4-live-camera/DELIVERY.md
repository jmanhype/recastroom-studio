# SA-M4 live camera qualification

## Boundary

The owner authorized exactly one live ReAngle-style camera render at a hard cap of **15 cents**. The implemented capability is a fresh **local native camera viewport transform**: crop, scale, and audio-preserving FFmpeg packaging. It is explicitly **not** 3D novel-view generation, does not claim ReAngle equivalence, and does not evaluate recast quality.

No provider, network, GPU, or charge-bearing call was used. The authorization artifact and receipt contain no credentials.

## One-shot render

| Field | Value |
|---|---|
| Source | `media/gallery-core-recast.mp4` |
| Source SHA-256 | `f031c51eb79dba93bd53f892b22fc27e35aa78e671b15ffbf73c23aa2f9e267d` |
| Operation | `native-camera-a8b4c361f3f7eed0ba8431dc` |
| Attempt | `attempt-f642bec7c8f44a14b93a143368ec8ba4` |
| Take | `take-2b5d96966fe64d0591f07f44d79912a5` |
| Viewport | crop `960×320` at `(160,53)`, output `1280×426` |
| Duration | 10 seconds / 240 frames / 24 fps |
| Wall time | 3,999 ms |
| Attempts | 1 |
| Provider/network calls | 0 |
| Spend | 0¢ of the 15¢ cap |
| Durable render SHA-256 | `ce94742664ba84b94fa3ec7e38e2e77ab15b2177c99b646e30e11e60237e5731` |
| Review MP4 SHA-256 | `f3e148bb4996a040b47d886d9b82a4b697c5c178683bf75afb829f469dae6601` |

## Owner review

The source-versus-render page was hosted at:

`https://reasoning-baltimore-score-grounds.trycloudflare.com/`

The operator played the comparison and replied **“Approved.”** The approval is recorded in `owner-review.json` and reflected in the sealed receipt. The quick Cloudflare URL is review evidence, not a persistent production deployment.

## Qualification result

`receipt.json` is accepted by `evaluate_sa_m4_render_qualification(..., expected_cap_cents=15)` with:

```text
status: PASS
reasons: []
provider_calls: 0
network_calls: 0
secret_material_exposed: false
```

The final sealed receipt SHA-256 is:

`af8e05da756c9562833631dc230c3d44cb017be05e47fec0000dd7fc49c10f8a`

## Verification

- `./.venv/bin/python -m compileall -q src/openjutsu/sa_m4_render_qualification.py tests/test_sa_m4_render_qualification_gate.py` → exit 0.
- `./.venv/bin/python -m pytest -q tests/test_sa_m4_render_qualification_gate.py` → exit 0, **3 passed**.
- `./.venv/bin/python -m pytest -q` → first run exposed four known worktree fixture/environment failures; canonical ignored M2 evidence and the worktree venv link were restored, the four tests reran green (**4 passed**), and the final full-suite rerun exited 0 with **517 passed in 476.33s**.
- `pvg verify src/openjutsu/sa_m4_render_qualification.py tests/test_sa_m4_render_qualification_gate.py --include-tests --format=text` → **PASSED, 2 files, 0 issues**.
- `pvg gates src/openjutsu/sa_m4_render_qualification.py tests/test_sa_m4_render_qualification_gate.py --format text` → **PASS, 0 warnings, 0 skipped**.
- `git diff --check` → clean.

The live render itself was never rerun after approval. Later FFmpeg operations only copied/packaged the already-produced carrier into review MP4, comparison, contact-sheet, and frame artifacts.
