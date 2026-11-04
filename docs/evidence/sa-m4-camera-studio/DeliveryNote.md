# OJ-lbxq delivery proof

## PROOF

### Commit and scope
- Branch: `story/OJ-lbxq`
- Final commit: `c502dd55c1675073f77f98d9a15fbd9f3be030d3`
- Base: `ee280c3d12cc458d0abe5a2bf9dfdce636d0b9`
- Production/test diff: 4 files, 412 insertions, 2 deletions. Production code excluding the mandatory real-browser test is 286 changed lines; the full code+test count exceeds the approximate story budget because qualified FFV1 camera carriers required a 9-line existing-`EditService` PTS integration fix and the no-mock browser receipt records complete lineage.
- `git diff --check ee280c3..HEAD`: exit 0.

### Commands and results
- `.venv/bin/python -m compileall -q app src tests/test_sa_m4_camera_studio_browser.py` — exit 0, no syntax errors.
- `.venv/bin/python -m pytest -q tests/test_sa_m4_camera_studio_browser.py` — exit 0 at code commit `4e3ed08`, **1 passed in 20.21s** using real Chrome.
- `.venv/bin/python -m pytest -q` at `a8966b7` — first full run exit 1, **3 failed, 511 passed in 1134.11s**; second full run exit 1, **1 failed, 513 passed in 601.11s**. Both failures are the unrelated replay-import browser/proxy test plus the first run's absent ignored `work/m2-execution` fixture evidence.
- Targeted rerun of the three initially failing tests after restoring ignored runtime evidence — exit 0, **3 passed in 30.18s**.
- `pvg verify app/web/camera.html app/web/camera_studio.js src/openjutsu/edit_service.py tests/test_sa_m4_camera_studio_browser.py --include-tests` — exit 0, `VERIFY: PASSED (3 files scanned, 0 issues)`.
- `pvg gates --changed ee280c3` — exit 0, `GATES: PASS (8 warn, 0 skipped)`. Warnings are three pre-existing `EditService` complexity warnings and five PNG file-LOC warnings; no gate blocks.

### Real integration receipt
- Evidence root: `docs/evidence/sa-m4-camera-studio/`
- Browser receipt: `browser-evidence.json`
- Operation: `native-camera-ba5527ecfb72b1a167badf94`; fingerprint `ba5527ecfb72b1a167badf946bcf0796003b27e1255fc52e5a935227a5d15748`
- Take: `take-22a8e229c252403ea95868a4d496bbcc`; output SHA-256 `63df470b2195b26e77de45eb921d5f2914bed0f7af86010ff6f118e41d6ecf0e`
- Keeper review: `review-0230058bd61947f9a006aa30b7b75664`
- Selection revision: 1 for the same take
- Export: `export-ac0661e04d87479eacc36d0ccb59b334`; export/download SHA-256 `cc68025085cfc0d19bddb1b0792bad0a581acae8a951493adea29971de28d29d`; download size 28,963 bytes
- Quiet SQLite SHA-256 before/after restart: `84e55d30e1b9ffecda0865ebd8b4d9a376c00ac82032005a317972fcafc84bdc`
- Final SQLite counts: operations 1, attempts 1, takes 1, reviews 1, selections 1, edit revisions 1, exports 1, provider receipts 0.
- Real output/export geometry: 320×180, 12 decoded frames. Comparison DOM geometry: 640×180.
- Network receipt: 49 browser requests, one `/native-cameras` POST, zero external HTTP/HTTPS requests, two loopback server processes.
- Screenshot/DOM/download artifacts and hashes: `contact-sheet.png`, `facts-preview.png`, `scope-mismatch.png`, `fixed-edit.png`, `restart.png`, `fixed-edit.mp4`, and `SHA256SUMS`.
- No spend: local FFmpeg/native camera only; `spend=none`; zero charge-bearing attempts, provider receipts, external account credentials, provider/model/GPU/depth/ReAngle execution, or credential use. The optional factory Ollama endpoint timed out and was not used.

### AC verification
| AC | Requirement | Code | Real test/evidence | Verdict |
|---|---|---|---|---|
| 1 | Inspect facts/preview, submit valid transform, compare, review/select, export fixed edit | `app/web/camera_studio.js:94-207`, `app/web/camera.html:18-48` | `tests/test_sa_m4_camera_studio_browser.py:51-95`; browser receipt and downloaded MP4 | PASS |
| 2 | Render/review/selection/edit/export hashes survive restart | `src/openjutsu/edit_service.py:221-234`; existing timeline/take services | test lines 96-121; equal pre/post restart SQLite hash and persisted operation/output/review/selection/export hashes | PASS |
| 3 | Invalid geometry, stale selection, missing take/scope mismatch visibly refuse with zero edit/export/download | `camera_studio.js:134-207` fail-closed controls/status | test lines 55-88; zero authoritative rows before render and `selection=1, edit=0, export=0, provider=0` after stale refusal | PASS |
| 4 | Native viewport/local FFmpeg/NOT 3D labels | `camera.html:11`, `camera_studio.js:69`, predecessor `NATIVE_CAMERA_LABELS` | DOM assertions and receipt labels `native_camera_transform`, `local_ffmpeg`, `is_3d=false`, `NOT 3D novel-view` | PASS |

## LEARNINGS
- Qualified native-camera FFV1 carriers can have a nonzero video PTS while preserving regular 1/24 frame cadence; the existing edit authority must preserve that origin for both native pins.
- Native camera export requires the transform output to retain frozen source dimensions because the edit assembler enforces one edit geometry.
- A quiet SQLite file hash must be captured after server shutdown; worker epoch release legitimately mutates the database during shutdown.
- Fresh git worktrees do not receive ignored `work/m2-execution` evidence even though completion-gate tests require it.
- Under a long full-suite run, the replay-import streaming loopback proxy intermittently disconnects or stalls at different phases while passing in isolation.

## DISCOVERED_BUG
  title: Fresh worktrees fail M2 completion-gate tests without ignored runtime evidence
  context: The first full suite failed two `tests/test_m2_completion_gate.py` tests because `work/m2-execution` is ignored and absent from a fresh worktree. Copying the canonical ignored evidence directory into the worktree made both tests pass.
  affected_files: tests/test_m2_completion_gate.py; work/m2-execution
  discovered_during: OJ-lbxq

## DISCOVERED_BUG
  title: Replay-import browser proxy is intermittently unstable under full-suite load
  context: Two full runs failed `test_replay_file_and_receipt_upload_with_visible_lineage_and_malformed_refusal` at different phases (`ERR_SOCKET_NOT_CONNECTED`/`ERR_EMPTY_RESPONSE`, then project-option timeout). The test plus both M2 gate tests passed in an isolated rerun.
  affected_files: tests/test_m1_replay_import_ui.py
  discovered_during: OJ-lbxq

## nd_contract
status: delivered

### evidence
- Final commit `c502dd55c1675073f77f98d9a15fbd9f3be030d3` on `story/OJ-lbxq`.
- Focused real-browser test PASS (1/1); compileall PASS; pvg verify PASS; pvg gates PASS.
- Full suite remains FAIL on one unrelated intermittent replay-import test (513 passed, 1 failed); initial environment failures were isolated and rerun PASS.

### proof
- [x] AC #1: complete browser facts/preview/transform/comparison/review/selection/edit/export/download flow.
- [x] AC #2: persisted hashes and byte-identical SQLite state survive a real server restart.
- [x] AC #3: invalid geometry, missing take, scope mismatch, unreviewed selection, and stale CAS visibly refuse without edit/export/download.
- [x] AC #4: native viewport transform/local FFmpeg/NOT 3D novel-view labels are enforced and asserted.
