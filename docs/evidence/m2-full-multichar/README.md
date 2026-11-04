# Full multi-character M2 completion gate

## Current status

**M2 complete — technical gate 6/6 passed, final owner acceptance passed, full gate 7/7.**

The gate deliberately refuses to call M2 complete until Jay watches the final source-versus-result media and records a final acceptance linked to both hashes.

## Passing technical checks

| Check | Result |
|---|---|
| Real multi-person output | PASS — three targets in one provider job |
| Independent target QC | PASS — three records, nine criteria each |
| Independent target rights | PASS — three accepted target records; no legal-verification claim |
| Canonical provenance pack | PASS — SQLite and export hashes match |
| Probe and review media | PASS — H.264/AAC output and source-vs-result review verified |
| Restart persistence | PASS — operation, output, QC, and pack survive WorkspaceStore reopen |

## Final owner gate

| Check | Result |
|---|---|
| Operator final acceptance | **PASS** — Jay accepted at `2026-11-02T03:54:11Z` |

## Evidence

- Machine gate: `gate.json`
- Operator acceptance: `operator-acceptance.json`
- Canonical provenance pack: `provenance-pack.json`
- Completed QC UI: `multi-person-qc-complete.png`
- Final output SHA-256: `abac2d22d14a3d50a0bd1afea2038309e399ce7a594935e7293be818c6e94508`
- Machine-gate SHA-256: `656fb80ad933a7b33fe70216d767c9004d5b435ea24e4a77ef5470f79a3027cf`
- Operator-acceptance SHA-256: `a001fa811533d4dc11c3de268d4256e831a64fa2854be5933dac4ecf181a6cb8`
- Provenance export SHA-256: `96c2eaf9389ee46532ab00ebf107da5a13fe1cb0a0afaaae83b3e7e5a442473a`
- Provenance content SHA-256: `5077a98d6504788606c4f7e9ee64d8e3b78451ec1bb32c68f58f37a58476c677`

Local review media:

- Source: `../../../../work/m2-execution/upstream/distracted_guide.mp4`
- Final output: `../../../../work/m2-execution/run/joint-three-person.mp4`
- Side-by-side: `../../../../work/m2-execution/review/source_vs_output.mp4`

## Rights boundary

The pack records operator attestations and explicitly says `rights_legal_verification: not_verified`. It is provenance, not automated legal rights verification.

## Verification

```text
Completion-gate tests: 2 passed
Full suite: 448 passed, 1 known warning, 0 failed
pvg verify: PASSED, 0 issues
```
