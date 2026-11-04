# M3 studio-surface completion evidence

## Current verdict

**Complete. All technical checks and the operator promotion gate passed.**

All nine technical checks passed in a real two-process restart journey:

1. valid owner-approved package import;
2. two fresh deterministic dry-run operations;
3. durable queue state after restart;
4. append-only keeper review and explicit selection;
5. immutable exact-media export;
6. probe/contact-sheet/audio review artifacts;
7. deterministic public-safe gallery/provenance;
8. real Chrome receipts across two server processes;
9. v0.4/publication scope kept separate.

Operator `Jay` recorded final acceptance at `2026-11-02T23:43:52Z` after reviewing the two browser phases, fixed export playback, sequential contact sheet, and canonical hashes. The durable record is [`operator-acceptance.json`](operator-acceptance.json).

## Canonical hashes

| Artifact | SHA-256 |
|---|---|
| Fixed export | `aef5a1c57c6bc9432063bbd704eae3881458c4dc1e9216a84c39580e0f975fc5` |
| Public-safe provenance export | `03fa2a02b3c1c17dcc05253457beadd6dbc4b10436de1188024c3fd73e19b36c` |
| Imported package bytes | `d8314e94a4b01fc87d91cf18472e0f5bf69ee6289b866b78964c41a598efcd86` |
| Contact sheet | `bceac3f17010a829a1ab544e1657026b91bf8dbe205728810e7b64d35a3475d6` |
| Phase-1 browser receipt | `6a1b045623780007bca05dfdd23e65793f21ed8887319c00f3b63e76738c782b` |
| Phase-2 browser receipt | `f06fe78660aaa17c42263007d76452c4790d5f65730b37d733c827257dbbe908` |

The full machine-readable result is [`gate.json`](gate.json).

## Operator acceptance boundary

Operator acceptance binds all three canonical hashes:

```json
{
  "schema_version": 1,
  "operator": "Jay",
  "verdict": "accepted",
  "accepted_at": "<UTC timestamp ending in Z>",
  "review_medium": "<describe the actual browser/contact-sheet review>",
  "m3_export_sha256": "aef5a1c57c6bc9432063bbd704eae3881458c4dc1e9216a84c39580e0f975fc5",
  "provenance_sha256": "03fa2a02b3c1c17dcc05253457beadd6dbc4b10436de1188024c3fd73e19b36c",
  "gate_scope": "m3_studio_surface_only"
}
```

No publication, push, provider execution, GPU work, or v0.4 feature is authorized by this gate.
