# H1b retained material versus durable per-input disposition (#274)

Evidence-only experiment on exact #279 74df663a0cfc82ef90ea59dc71b86086423bb75d.
Five actual installed fixture workers in cloud. No product code or DB schema
change, hidden sidecar, migration, release or activation. Rebuilt original
stock-wheel-derived #279 fixture wheel after cloud temporary reset; packaging
timestamps differ, module bytes are exact #279 and 296/296 package bytes match
noneditable installation. Final fixture wheel SHA256
74f8be8b126482b1d659d29b5c8c174c066e3700adca603dbcbfe7e18c1f2873.
The earlier five-worker pass was lost when the executor reset; results checked
again here. Synthetic content only. Instrumentation wraps actual stock
acceptance/dedup/sink without changing their decisions; existing FiniteOwner
and CheckpointOwner route unchanged, except synthetic injected fault control.
Read-only independent SQLite connection after sink return and at checkpoint
shows actual committed logical data, not in-transaction assumptions.

## Actual counterexample

Two same-root WorkBuddy JSONL slots; four records per lane. Twin A and B
change punctuation-only filtered record !!! vs ??? and same-native-ID
dedup loser text following shared 50-character prefix (ALPHA vs OMEGA).
Equal raw line lengths, both raw file SHA256s and both discarded record
intent digests differ. Actual acceptance 3/4; L4 dedup 3→2; two surviving
material rows and evidence proven independently after write. On first scan
and unchanged repeat 12/12 normalized logical snapshot fields are identical:
canonical, evidence, FTS, cursor, window and schema. Normalize fixture
home paths and physical inode/mtime, not record content, offsets, IDs or
hashes. This is not an assertion that entire DB bytes are identical;
it proves that retained material/evidence plus cursor coordinates lack a
durable mapping of discarded input identity. Survivor dedup_count=2 cannot
identify which exact source record or its content was merged. No surviving
row means no proof about an individual filtered record. Physical metadata
cannot attest that lost content.

## Actual controls

- Injected sink fault after one committed survivor: 1 row, no cursor/window;
  exact unchanged retry yields 2 rows, same first ID, two evidence rows,
  cursor/window publish (sink successful IDs 1, error, 1, 2).
- Native identity collision with different non-dedup content: actual
  SourceMaterialConflict on both runs, 2 other rows retained, window and
  cursor held, no additional canonical material.
- Direct actual caller-owned material receipt: pending new_exact contains
  identity but independent reader sees no raw/evidence/FTS; rollback leaves
  none. After commit, exact identity is visible independently. Exact replay
  returns existing_exact (same row, no new identity); changed candidate
  mismatch returns row0, no identity, existing durable content unchanged.
  Transaction-local receipt is not itself durable; parse, cursor and sink
  return alone are insufficient.

## Decision

A narrow **verified committed-prefix** contract remains plausible, not passed
here. For the same finite immutable raw bytes, mapping, policy and authority,
core may track exact per-input parse/filter/dedup disposition in bounded
memory, require actual durable surviving-material and evidence readback, and
then publish an expected cursor group. Hold if unknown/ambiguous or mismatch.
After interrupted scan before checkpoint, deterministic replay can reconstruct
transient disposition only if the same raw bytes, mapping, policy and authority
can be positively re-established. Actual fault/retry and exact sink replay
support that narrower direction; they are not crash-proof or whole-lane
atomicity claims. Full disposition vector, policy snapshot, authenticated
historical prefix, all-writer/lifecycle fences, finite discovery and actual
publication boundary/restart proof remain open.

A **persistent per-input audit receipt** is unsupported by the unchanged
schema as used. The exact filtered/dedup-loser material identity is not
recoverable from canonical survivor, dedup_count, successful parse or
cursor. If product requirements demand historical proof after original
data is gone or changed, require a separately reviewed storage-contract
and lifecycle decision (or report unknown). Do not overload arbitrary
app_state keys/evidence fields or introduce a hidden sidecar. No DB changes
from this finding and no conclusion that all future hot updates are impossible.

Run the exact #279 fixture wheel with receipt_probe.py D <new fixture root>
<twin_a|twin_b|fault|conflict|transaction>; save JSON output, recompute with
score_receipt_probe.py <data dir>. Actual test-only and no native claim.
