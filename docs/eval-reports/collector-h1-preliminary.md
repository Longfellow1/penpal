# H1 preliminary stock characterization and scan-session feasibility

Refs #274 and #275 (RFC exact eae92fb726a5e2e5fdbf418cbd19dac3420a21a8). **Test-only feasibility, not H1b gate acceptance.** No runtime source changes.

## Reproduction

Use an isolated Linux environment; create a non-editable virtual environment named stock-env and install the published penpal-mcp 0.6.0 wheel (SHA-256 25b9d40bbb24166008062f04441d8eccd6ab292e66d644211ad29e587330af67). All 293 penpal/ package files in the actual installed environment matched wheel bytes. Run from outside source checkout with PYTHONPATH unset and PYTHONDONTWRITEBYTECODE=1. Provide fresh nonexistent directories (script refuses existing root; all data synthetic). For each:
- A: stock scheduler mixed Pi JSONL
- B: same scheduler with fresh per-scan stock AiToolsSource registration, isolated harness only
- A and B with final positional argument clean: valid complete JSONL only
- CLI: stock import_source with batch_size=1 then batch_size=2; capture every callback
- sql: stock scheduler both actually discovered OpenCode history slots, SQLite fixture

Example: stock-env/bin/python scripts/bench/collector_h1_preliminary.py A /tmp/h1-A > A.json

The worker calls the shipped scheduler _scan_plugin and registry.read_all; no fake persistence. B uses dependency injection plus temporary registry replacement confined to one single-threaded fixture process; this is not a proposed production registry-mutation mechanism. It preserves the stock mapping and actual per-scan unit. No receipt/CAS/atomicity/authority interface is implemented. SQL and CLI are **only** stock characterization. Cases and comparison:
- 2 fixtures (clean and malformed/non-newline mixed), 3 phases each, 6 snapshot fields each: 36/36 equality A/B after normalization of independent fixture home and native inode/mtime. Actual raw/canonical rows 4 -> 5 -> 5; evidence, FTS (rowids and fixed vocabulary postings), source IDs/locators/cursor offsets/lines/sizes/error, schema hash and exact scheduler window are retained. This is a selected-column logical comparison, not a complete physical DB dump. Physical inode/mtime remain in JSON.
- Cursor owner ID 1 pi#0@root and material ID 2 root are distinct and preserved. No collapsing identity. Duplicate-text records with different source-native IDs both retained; not evidence dedup is broken, or cross-slot dedup tested.
- Mixed stock skips malformed broken input and filtered role, admits parseable final record without a newline, cursor advances across 6 raw lines. After appending newline + next record cursor line reaches 8 and canonical count 5. Not a proof of raw contiguous accepted input or no-newline correctness.
- CLI stock DONE after first four 1-event batches, 4 canonical outputs, no saved cursor; replay batch_size=2 reaches same canonical count and saves offset/line cursor. CLI callback snapshots retain lack of cursor even after last batch. This is a reproduced EOF cursor gap under exact full batch, not a general CLI failure claim; no CLI behavior changed.
- Native SQL #0 initial m1 at T, append m2 at T and m3 at T+1: only m3 material appears, final raw count 2 versus 3 known native message parts. m2 tied-watermark source omission reproduced for this synthetic format; no SQL fix. #1 reports schema_mismatch on the deliberately #0-compatible fixture while scheduler scan-window advances. The first SQL harness attempt asserted only one slot; corrected to the actual two. This is a fixture scope observation, not evidence of production source schema defect.
- Raw outputs included; package path normalized, absolute fixture home normalized by worker; native numbers preserved except SQL mtime explicitly normalized and comparison drops independent Pi inode/mtime. Output does not include user data.

## Next gate

H1b not accepted: explicit bounded owner-side observation contract remains unimplemented; no multi-slot same-root binding/failure, re-map, disabled policy, conflict propagation, partial commit or receipt/checkpoint experiments; no product package code/CI/native Mac tests. One-slot 64KiB limit is fixture scope, not a robust bounded native observation fence. H1c/H2/H3 not started. Do not merge/deploy/promote based on this preliminary demonstration.

Final harness import-only cleanup: repository Ruff F/E9/S110/S112 clean, six workers fully rerun; all 36 paired fields still equal. Raw outputs now correspond to lint-clean worker.
