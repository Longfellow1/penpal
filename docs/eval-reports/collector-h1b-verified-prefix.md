# H1b narrow verified committed-prefix fixture (#274)

Dependent isolated experiment on #280 f4926808dbe483a5904d263ecf310af341d97f13.
No default registration, new public API, schema, hidden sidecar, production
writer, pack distribution, deployment or user-machine change.

## Contract proved at fixture scale

Use #279 finite frozen bytes and #278 checkpoint owner. A bounded transient
vector (max 128 lines, pre-existing 16-file/64KiB fixture input cap) binds
every newly consumed complete raw line to its actual returned observation,
stock accept/filter decision and stock L4 survivor or uniquely corroborated
dedup target. Disjoint fixture slots only; unsupported parser skip,
ambiguous dedup, incomplete observation or unexpected sink outcome holds
cursor/window. Never replace stock acceptance/dedup/sink algorithms.
The local test registry callback substitutions are not a native route.

Recheck the existing fixture input seal (roster/actual bytes/stat, exact
bundled recipe, effective Config, cleaning config, DB policies and capture
status/disable state). The standalone subprocess test runner externally
retains the seal returned before a partial attempt; no product persistence.
Test fixed same installed package and same source/mapping. Reopen current
fixture and compare the seal before replay; missing or changed input/policy
is refused. This is not generalized user authorization or persistent
identity, and does not prove resistance to concurrent policy/file ABA.

Within one BEGIN IMMEDIATE checkpoint transaction, compare expected cursor
stamps and recheck seal, then call stock transaction-local material receipt
for every surviving candidate inside a savepoint. Only existing_exact with
same confirmed row id is admissible; this API also tries insert for missing
material, so always rollback the verification savepoint and reject all
other statuses. It verifies canonical/role/provenance, source/evidence
identity and content with stock sink checks. Checkpoint CAS group publishes
only after every verification passes. No new row created by verification.
Ordinary material commits occurred earlier, and scheduler window save still
occurs separately. No material+cursor/window atomicity claim.

## Actual installed evidence

Fixture wheel SHA256 3acc9e336a982f6eea19ba38b6395f703d6cae8e32cc8447e28bb5ef2665c767;
297/297 noneditable installed package files byte-identical to wheel. Actual
14 final worker processes, standard scheduler call with isolated registry;
Ruff and scorer pass. First install-path harness assertion rejected (saved),
and earlier prototype hardened with a completion bit for stock-dedup
fallback swallowed exceptions before final execution.

- Clean actual four lines: survivor, filtered low-signal, same-ID dedup
  loser, survivor. Two canonical/evidence rows exactly match #279 D across
  6/6 logical fields (normalize fixture paths/inode/mtime, not content).
- Graceful partial sink fault after one committed survivor: no window, one
  row. Fresh process verifies exact external seal, observes retained row,
  replays stable disposition vector, preserves row identities and publishes
  two cursors/window with same 6/6 full logical fields as clean; separate
  completed-checkpoint no-op restart also matches 6/6, no observed new lines.
- Abrupt actual subprocess os._exit(19) after first stock sink commit:
  next PID same raw/policy/mapping seal, 1 durable row/no window at entry,
  replay two rows and publishes cursors/window. 5/6 logical fields exact
  versus clean; raw metadata for first row lacks derived named_entities
  because stock backfill is asynchronous and exact replay does not
  re-enqueue enrichment. Independent canonical fields and evidence/FTS,
  cursor/window/schema stay equal. This is a real derived recovery gap,
  *not* full restart parity. No repair or requirement relaxation.
- Delete previously returned survivor before cursor publication: remaining
  canonical/evidence row 2 only, FTS row2 only, no repair during receipt
  check and no cursor/window. Mutate evidence hash: original two material
  rows remain, tampered hash unchanged, no cursor/window. Both actual
  verification aborts, not synthetic return stubs.
- Unsupported parser line {} holds cursor/window, ordinary surviving rows
  may already be committed. Change cleaning rule after partial attempt,
  or change raw content of same-length loser before fresh process:
  external seal mismatch rejects before replay and retained partial logical
  projection is unchanged.

## Limits / next decision

This supports only bounded same-mapping committed-prefix mechanism with
externally frozen fixture input; it does not solve #280's persistent
historical per-input disposition non-identifiability or authenticated
legacy cursor prefix. Existing DB schema unchanged. It uses actual
existing-receipt verification under cursor CAS, not an all-writer fence,
no atomicity with ordinary prior commits, no same-UID hostile filesystem
or policy ABA proof, bounded file byte reads but not bounded stock glob
traversal, no native/resource/permission/rollout proof. Proof seal is an
external test argument, not durable product receipt. Actual post-verify
filesystem mutation remains a separate residual; the SQL writer fence
only covers SQLite. Data, policy and mapping mismatch must refuse rather
than presume an unchanged checkpoint. Derived asynchronous recovery gap
requires a separately reviewed mechanism if full metadata parity is
required. H1b not sealed; no automatic migration or hot activation.

Reproduce final fixture wheel with original #278 builder and four modules
(observation, checkpoint, input boundary, verified prefix), noneditable
install into verified-final-installed under an isolated dependency
environment, run run_verified_prefix.py and run_verified_restart_controls.py
then score_verified_prefix.py verified-final-data. The evidence data are
actual per-worker JSONL and stderr; no user data.
