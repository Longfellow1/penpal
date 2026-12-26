# RFC: decouple collector updates from the stable storage contract (#274)

**Status:** design-only, 2026-12-26. Baseline: release 0.6.0, `672f26946f73cd9f8d5ceb2906e30612afed2dfb`. Separate from the event-evidence architecture (#225/#227) and its current isolated candidate (#273). No production code, migration, release, user-machine change, authorization or background update is made by this RFC.

## 1. Product decision

Penpal should have two independent release cadences. The local memory database and its stable core are the substrate. Compatible collector fixes and source-format mappings should be deliverable as independently versioned collector packs; an owner should not need to reinstall Penpal or restart AI hosts for every such change. Changes that break the stable contract, native permissions or storage compatibility remain explicit cold upgrades through the project's supported package managers.

The useful distinction is **hot capability update, not arbitrary hot code replacement**. The first product promise is an updated collector format becoming available for subsequent scans while the actual daemon, native watchers, database and MCP connections continue normally. This is not a promise that every watcher implementation or database change can be hot updated, or that a non-replayable capture gap is magically recoverable.

One initial core release is required to install a trusted pack loader and stable boundary; existing 0.6.0 cannot be retrofitted into a secure unattended updater by replacing arbitrary files. Until then, the current manual upgrade and owner recipe workflow remains valid.

## 2. Existing seams, not a rewrite

Code inspection of the exact released version, plus independent architecture and release/evaluation reviews:

| Current mechanism | Reuse | Why it is insufficient for this goal |
|---|---|---|
| `sources/types.py`: DataSource discover/read → SemanticEvent | Source-neutral event model, timezone, optional exact origin/evidence identity | Not a versioned, enforced ingress contract; optional identities differ by producer. |
| `sources/recipes/catalog.py`, `plugins/ai_tools.py`, recipe engine and approval flow | Declarative JSONL/JSON/SQLite mappings, bounded parser and path validation | Discovery/read may load different mutable catalog copies; array-position-derived history slots can drift; local recipes and shipped structural authority are intentionally distinct. |
| `sources/registry.py`, `importer.py`, `sources/scheduler.py` | Shared acceptance/cleaning, dedupe, scan admission, persisted progress and resume | Plugins (including ai_tools) own some cursor/source-registration calls. Material and cursor can be committed separately; timeout or generic cursor failure is not positive quiescence/success. In-process scheduler ownership does not cover independent CLI imports. |
| `sources/sink.py`, `store/repository.py`, `store/sync_repo.py` | Current privacy/bucket resolution, exact canonical material/evidence receipt, transaction and replay primitives. #273 provides additional cursor CAS/isolated lifecycle concepts. | Receipt inside a transaction is not durable commit; old code cannot be bypassed just by splitting packages. |
| `capture/manager.py`, native watcher callbacks, `capture/manager_storage.py` | Stable keyboard/window/clipboard/AX/browser acquisition, policy/fusion, queue, ingestion | Native event flow is not replayable like files; rebuilding or swapping AppKit/TCC identity risks loss and permission prompts. |
| `app.py`, `foundation/runtime_identity.py` | Existing whole-daemon identity watcher and flush/exec self-reload, stable launchd entry | It stops scheduler and capture manager then execs a new daemon, sometimes retaining PID. This is not a per-collector hot switch; per-host MCP processes have independent lifetime. |

Thus the first decoupling is a **core-owned ingress and scheduling contract**. No new database, no new mandatory server/service, no per-IDE adapter update runtime. Existing schema v45 remains exactly the same. Ordinary canonical material, FTS, merge/replay rules and search tools remain the baseline; no historical reindexing/backfill bundled with an update.

## 3. Target architecture

```
         existing Penpal Core (stable release)
  native capture / TCC ───────┐       existing MCP query + HUD
                             │                │
  scheduler ── immutable ────┴─ ingress ──────┼── ONE authoritative SQLite
               collector          owner       │   schema / evidence / FTS /
               generation        policy +     │   cursors / grants / app_state
                  │              transaction  │
       compatible signed pack    receipts     │
       (declarative mappings) ────┘             │
                  ▲
        separate opt-in distribution,
        stage → validate → safe-point → verify
```

**Core remains the sole state owner and security boundary** (for collector writes, not a new requirement that every existing MCP read must proxy through it). It alone determines registered source identity, allowed input paths, privacy tier/bucket, exclusion and redaction, provenance eligibility, deduplication, exact event/evidence/FTS transaction, cursor/window checkpoint, active generation, grants and lifecycle. A pack describes how to parse authorized inputs; it does not get an arbitrary DB path/connection, SQL write API, grant, scheduler control, retention policy, shell, imports, new network destinations or independently trusted author/relationship fields. It cannot promote an untrusted local recipe to producer authority. No user source list, file paths, content, grants, host identifiers or telemetry sent to update distribution. Ordinary network metadata from a requested download is unavoidable; the update endpoint receives publicly applicable release metadata/pack requests only.

The long-lived privileged watcher and TCC identity stay inside core initially. An official pack can only use the already implemented grammar/reader capabilities. A new native parser, API, platform watcher, privileged permission, retention/redaction behavior, stronger provenance/structural authority not pinned by the core, or incompatible cursor/event identity is a cold-core change. A newly detectable source may be advertised but collection stays off until approved under existing scope/path rules.

### Alternatives considered

1. Replace package files or `importlib.reload` live Python objects: small initial effort, but stale threads/generators, multiple DB writers, loaded modules with incompatible identities, TCC and code identity watcher make behavior hard to verify. Reject.
2. Versioned declarative pack interpreted by fixed core: smallest useful change reuses current engine, no new resident worker or dynamic dependencies, safe at a scan boundary. **Recommended first stage**.
3. Separately versioned code worker/IPC for non-declarative collectors: potential later support behind the same ingress. A separate same-UID process is not a filesystem/DB security sandbox. Only consider after actual least-path OS isolation, identity/lifecycle and resource proof. Native capture remains core. No speculative subprocess fleet.

## 4. Collector contract v1 (proposed logical interface)

Separate version dimensions: core release, DB schema, collection contract major/minor, collector pack version, producer-format/recipe revision, cursor codec. A semantic minor version is not by itself proof of compatibility.

| Interface | Stable core responsibilities |
|---|---|
| `describe/validate` | Validate exact immutable manifest and bounded grammar, supported contract/core/schema/codec, permitted scope and source identities. |
| `begin_scan(lane)` | Establish current authorized source/instance/registration incarnation, fixed pack digest and activation epoch, policy gate, persisted cursor/window version, per-lane ownership and bounded work budget. |
| `observe(scan, batch)` | Pack returns parsed observations, explicit source-native fields if actually supported, stable native locator/id and a proposed next cursor. It does not assert arbitrary authority or determine final policy/bucket. Core validates type/size and currently approved scope; preserve existing canonical SemanticEvent meaning and provenance. |
| `commit(scan, batch)` | Positive owner-side current epoch/source incarnation/cursor CAS and pause/source permission validation under the existing single DB writer transaction; canonical sink + accepted/rejected reason and cursor checkpoint are coupled. ACK only after durable commit. Reject stale generation, incomplete scan, collisions, unknown identity or invalid policy; no cursor advance beyond unaccounted records. |
| `finish/abort` | Return explicit committed/replayed/filtered/incomplete/denied state, progress and known coverage; never say capture was complete when the source is unavailable. |

Use the existing source/evidence and cursor APIs; refactor a caller-owned batch transaction using the current schema. Existing postcommit backfills stay bounded and outside the core commit. A material receipt obtained from inside the transaction is not authorization to publish a cursor before commit. Apply legitimate policy-filter drops only when the current core has deterministically accounted for those records; a prohibited source/pause, unknown identity, read failure, material conflict or lost receipt is not an eligible cursor advance. Existing accepted exact replays are idempotent. Do not infer old/new identity by name, timestamp or recipe list index. If a format update changes native identity or cursor encoding, require separately proven bidirectional compatibility and existing mapping; otherwise cold/explicit repair, no guessing. Never auto-rewrite authoritative historical records.

The first ABI must preserve the actual existing `tool.id#history_idx@resolved_root` → semantic slot binding exactly. Reject slot reordering, rebinding, deletion or cursor meaning changes; explicit new slot/source enablement is a separate owner action. A later stable ID migration is not smuggled into a pack update.

First implementation scope is one entire `ai_tools` plugin lane, because current cross-instance dedup and scheduler ownership are lane-level; manual CLI import must acquire the same ownership/fence. Isolating smaller sublanes is later evidence-based work, not silently changing dedup semantics. Both old stock and candidate use the existing sink and core policy. No new persistent duplicate corpus; one bounded per-batch buffer.

## 5. Pack publishing and cutover

The pack is immutable data, independent of installed executable and runtime identity fingerprint. An example manifest contains:
- pack version, contract version range, supported exact core/schema compatibility;
- stable source slot keys and producer-format versions, cursor codec and rollback compatibility, capability/path/scope delta (never grants);
- exact allowlisted entry files/size/SHA-256, signature metadata, monotonic release metadata and expiry.

Use a maintained authenticated-update implementation (e.g. TUF roles and trust metadata, not homemade signing/verification): baked trust root, bounded downloads and safe extraction, current signed metadata, exact bytes, expiry/anti-rollback/freeze checks, signed revocation/rotation policy. Reject archive symlinks/traversal, invalid/missing/expired/incompatible metadata, unsupported grammar and dependencies. Official signature proves publisher authenticity, not authorization to access local data. Keep user-approved local recipe namespace separate; remote update never clears disabled settings, widens source routes or reads protected stores. Remote rollback/replay is rejected; explicit local rollback to a separately proven safe last-known-good pack is not a reduction of the highest-seen remote metadata. No rollback to a known revoked package.

**State machine:** downloaded → verified → ready → draining → committed activation → verification → good, or abort/rollback.

1. An opt-in owner checks for updates or enables low-frequency automatic checks. Download to a private immutable version directory, verify, validate against synthetic fixtures off the live write path. No live DB changes during preparation. No network or update polling on each observation. Initial feature is manual check/stage/activate; automatic stable channel is separately enabled after verified.
2. At a bounded safe point, stop admitting new work in the affected lane. Wait for *positive* end of current reader/batch, material+cursor committed or explicit abort, no old in-flight work. A stop timeout is failure/defer, not permission to kill an unrelated session or to start a concurrent writer. Native watcher queue, other source lanes and MCP reads continue.
3. Activate the staged immutable pack only when current core/policy/owner scope, old generation and checkpoint still match. The authoritative active digest plus monotonic activation epoch may use existing `app_state` (no DDL); transact it under the same ownership/fence as write admission and cursor. A file symlink or cache cannot be a second commit authority. Fully write/fsync candidate bytes before committing reference; startup resumes the committed generation after crash, never guesses from latest directory. Each scan pins one exact generation for discovery, read and commit; late old work rejected. Every activation including A→B→A increments epoch.
4. Verify first bounded real batch plus independent core health/normal reads. Source with no new activity means no positive first-batch proof; keep status pending, not success. Keep one bounded last-known-good pack (and staged current) subject to safety/revocation.
5. On failed validation defer without changes. On runtime failure, stop admissions, settle active transaction, reactivate last-known-good with new epoch at current verified checkpoint only when rollback codec and record identity are compatible; do not restore or rewind database, remove legitimate committed new events or quietly skip conflicts. A semantic bug that already committed incorrect data cannot be undone by switching pack bytes: report a scoped repair request, preserve audit and require an explicit repair plan. If no safe rollback is possible, leave affected lane paused with reason, not entire memory system damaged.

Existing whole-daemon self-exec/launchd behavior remains for core/cold upgrades; avoid writing packs into installed package/config fingerprint paths. Core, DB schema or compatibility-breaking changes: stop affected old processes (daemon and MCP), independently verify authoritative backup and compatible version, install via actual supported package path (Homebrew/PyPI; other distribution only if separately provided), migrate, verify and reconnect. Keep user configuration, original grants and database path unchanged unless explicitly changed. Code rollback across a DB migration is a separate cold recovery problem.

User-visible status proposal: Core/DB/Collector version shown together (`penpal status`/HUD); explicit states latest, staged, deferred, verified, rollback, incompatible with instruction for cold upgrade, source-level availability unknown. Proposed `penpal collectors check`, `update`, `rollback` are interface names for review, **not existing commands**. Do not auto-update installed package or silently reauthorize an AI host.

## 6. Prospective validation and stop rules

Two independent reviewers agree that a hot switch, rollback and permissions need actual installed-product evidence, not unit test counts. Freeze source input, expected identities/material+FTS+cursor, active generations, exact wire results and independent scorer before changing code. Baseline A = actual frozen 0.6.0 ordinary ingestion; B = same core boundary with bundled pack/no hot swap; C = B with compatible new pack, changed test input format and safe-point activation. Compare A/B exact common supported semantics, B/C controlled improvement on new source format. Distinguish preexisting unsupported input from regressions. Use two distinct existing native formats (at least actual JSONL and SQL read-only inputs) and one unchanged concurrent source, shared dedup lane, ordinary MCP reader already connected. Gold includes native expected IDs/bytes, explicit policy-filtered records and raw gap counters. No user DB, no real credentials, no personal computer workload.

| Test layer | Required outcome |
|---|---|
| Contract/parity | v45 schema/table/index/trigger fingerprint unchanged; same ordinary canonical raw/evidence/FTS/cursor on no-change arms; approved new input added exactly once, no unauthorized metadata or newly inferred authorship; prior query results for frozen old records remain unchanged. |
| Switch and replay | Old and candidate parser support compatible boundary; concurrent append and repeated switch A→B→A, source relocation/same-path replacement, recipe reorder, CLI import while scheduler scans, sleep/wake, late batch completion. 0 missing expected replayable accepted records, 0 unintended duplicates/overwrites, 0 cursor skips, 0 stale-generation admissions; unchanged other sources remain live. |
| Faults | Interruption/crash before/during/after download, stage, quiescence, activation, material/cursor transaction and ACK; disk full, lock timeout, corrupt package, revoked/expired metadata, wrong core/schema/ABI/codec, scope expansion, disabled source resurrection, concurrent pause/revoke/rebucket, forget/replay. No competing active generation or partial publish; explicit deferral or safe local rollback, no schema change. |
| User experience | Ordinary connected MCP queries keep responding across compatible pack activation (no host reconnect, no restart generation, no reauthorization); live stable watcher queue independently checked with unique test events and actual gap tracking, not inferred from replayable imports. No new TCC prompt observed on legitimate scoped native fixture. If measurable live gaps occur disclose; fail zero-gap claim. |
| Resources | Matched workload measurements (selected and unrelated source, small and large batches), p50/p95 scan wall/CPU/read latency, physical process-group memory and I/O, peak buffers and retained pack disk size; no new resident collector worker in v1. Initial proposed guard: no-update B p95 CPU/wall/read latency ≤1.10× paired A, physical sampled peak ≤1.10× A or +16 MiB (whichever stricter), 0 unbounded growth, safe-point activation median≤1 s/p95≤2 s after positive quiescence, unhealthy/missing sample never counted as pass. Freeze thresholds before measured runs; report absolute floors/baseline noise and do not relax post hoc. |

Run independent isolated Linux package/reference checks first, then real hosted Mac using exact package/fixture, positive process identity and native health; cloud results do not prove the owner's live Mac. Repeat interruption controls and trace actual state transitions. Separate redesigned ingress parity from update feature adoption; if B changes existing capture semantics or resource budget, stop before C. If compatible update cannot add real useful collection coverage without manual reinstall or permission widening, do not publish autoupdater; retain explicit recipe review/manual package updates. Report capability eligibility, exact passed/failed/unsupported/NOT RUN, no test score yet.

## 7. Milestones (design order)

- H0: interface/capture authority and release governance review (this RFC).
- H1: isolate the existing declarative scan → core admission, canonical material+cursor transaction and actual version/generation control, default unchanged; freeze and pass B parity. No distribution or public activation.
- H2: signed immutable pack + safe-point local switch/rollback with two distinct real input formats, paired actual fixture, crash and active MCP controls. No auto-download until validation.
- H3: first explicit compatible pack distribution channel and visible status; native acceptance, staged opt-in use and failure recovery, then consider automatic checking/activation. One initial core cold release must be separately approved and verified.
- H4: evaluate whether any genuinely necessary non-declarative functionality warrants a bounded worker isolation/transport contract. Do not implement speculative platform adapters or change the canonical DB.

This track can be designed while #273 remains isolated. Do not depend on its experimental v46 store or silently activate that schema. Carry its exact source/cursor/lifecycle lessons into a stable v45 implementation; record any conflict with #225/#273 as a separate integration decision rather than copy the mechanism into two divergent implementations.

## References

- [Penpal v0.6.0 release upgrade/rollback requirements](https://github.com/Longfellow1/penpal/blob/v0.6.0/docs/releases/v0.6.0.md)
- [Chromium Component Updater](https://chromium.googlesource.com/chromium/src/+/refs/heads/main/components/component_updater/README.md): independent component release cadence, useful analogy rather than a dependency or equivalent trust model.
- [The Update Framework security model](https://theupdateframework.io/docs/security/) and [metadata roles](https://theupdateframework.io/docs/metadata/): authenticated, versioned and expiring metadata, compromise/replay/freeze controls; use a maintained implementation, avoid inventing cryptography.
- [SQLite WAL](https://www.sqlite.org/wal.html): concurrent reader snapshots and single-database atomicity; does not by itself certify this product's durability or no-loss behavior.

Only public repository facts and synthetic scenario designs appear in this RFC.
