# H1b finite opened-object and input-prefix fixture proof (#274)

Dependent experiment on exact #278 `d81cb849b35114c7764bee8303979f7cbd9a11c8`.
No default route, CLI feature, schema, migration, production activation or release change.

## Design and scope

C is #278 CheckpointOwner with stock reader; D subclasses that owner in a fixture registry.
A bounded same-root two-slot bundled WorkBuddy JSONL lane uses stock catalog/role mapping,
event evaluation, tracker and whole-lane acceptance/dedup/persistence. D freezes per-slot
rosters and opens resolved paths via component-wise directory-relative no-follow opens,
regular-file fstat and actual byte cap. It stores an immutable vector of the exact finite
bytes, checks fstat/path stamp after reading, refuses unterminated input and enforces a
complete line-boundary resume offset and line count. The stock parser and tracker consume
that bounded vector, not a second unbounded file read. Revalidate the roster and full
opened bytes before the fixture registry call and before checkpoint publication. The latter
holds checkpoint/window if input changed even if some ordinary material was already
committed. Existing checkpoint-group CAS still applies. C/D are both isolated; C is not
stock installed runtime as a whole, but its reading path uses stock RecipeEngine.

This deliberately accepts only bounded quiescent fixture inputs. The captured bytes are
not a durable receipt or authenticated historical prefix. It retains stock behavior for
complete malformed records (skip/consume); the stricter no-newline gate is a deliberate
safety delta, not parity or proof of correctly parsing every line. Revalidation is not
atomic with cursor commit; concurrent mutations after revalidation and same-UID hostile
directory/roster traversal/restore ABA remain outside this result. Glob discovery itself
is stock and has no bound on traversal/cardinality before filtering. Full byte copies
and repeated validation are not a production memory/latency design. No material+cursor
atomicity, lifecycle/writer admission, policy handoff, native resources, secure pack
distribution or H1b seal.

## Evidence

Stock wheel SHA256 25b9d40bbb24166008062f04441d8eccd6ab292e66d644211ad29e587330af67.
Fixture wheel adds exactly three isolated modules: SHA256
92cb264246d58354d88ac414b4d859d10a179202b4273180e89f211e3d217d87;
actual noneditable installed package 296/296 files byte-identical to wheel.
28 actual isolated workers (14 cases × C/D). Recomputed source/ordinary material,
evidence, FTS, cursor, window and schema: 84/84 unchanged logical fields across
14 ordinary/control phases (clean, dedup, conflict, injected sink failure, actual
SQLite cursor group failure and recovery, disabled, cap, competing-cursor stale).
The stale D detects input mutation earlier than checkpoint CAS; prior C tests remain
the evidence for CAS, and D preserves competing cursor and holds other slot/window.

Four intentional pre-read refusal pairs: real >70KB growth after preflight (C 5 rows),
path replacement (C 3), newly matching file (C 5), parseable unterminated input (C 3);
C advances window, D refuses with 0 material/evidence/FTS/source or cursor registration
and no window. No stock defect repair in C.

Mid-parser append: C reads beyond its initial stat size and commits five rows with
offset615 > stored size416. D consumes only four frozen-prefix observations; detects
changed bytes before checkpoint, holds both cursors/window, ordinary four rows retained.
Upon retry both arms have five identical canonical/evidence/FTS rows and window. D
records actual size615; C continues its inconsistent size416. During persistence append,
C advances earlier window after four material rows; D holds it and both recover to
identical five rows/cursors/window. These are actual deterministic mutation barriers,
not timing-race coverage or a claim of a fully durable receipt.

Preserved first failed fixture harness (duplicate injected hook caused recursive recovery;
raw late D and stderr preserved), rejected scorer claiming full midread cursor parity
before observing exact size difference. Final scorer explicitly tests actual safety
delta rather than suppressing cursor fields. Ruff repository F,E9,S110,S112 green.
Synthetic data only.

Reproduce: build via existing #278 script using the exact public stock wheel and
three modules (observation, checkpoint, input-boundary), install noneditable in an
isolated dependency environment, run `collector_h1b_input.py C|D <new-work-root> <case>`;
combine raw JSON into per-case {"C":..., "D":...}, run `score_collector_input.py <folder>`.
For late-growth tests fixture sources and output remain disposable; no actual user log.

Next gate: qualify a durable exact disposition receipt including dropped/dedup/conflicts,
justify a material-prefix vs complete transaction contract; separately bounded discovery
and actual source lifecycle fencing. Do not infer authorization/boundedness from
PENPAL_ISOLATED or enable hot update.
