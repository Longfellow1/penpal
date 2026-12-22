# RFC #225: provenance-aware event evidence aggregation

**Status:** design proposal; only isolated read-only shadow diagnostic/prototype approved in direction. No production schema migration, release or merge authorization. Related [#225](https://github.com/Longfellow1/penpal/issues/225), [#221](https://github.com/Longfellow1/penpal/issues/221), [#226](https://github.com/Longfellow1/penpal/issues/226), [long-term roadmap](personal-memory-substrate-roadmap.md).

## 1. Product definition

A user recalls a meaningful *event*: a task handoff, incident, decision, operation sequence, or artifact, not necessarily the words in a single stored reply. Atomic evidence should be retained and linked at ingestion/index maintenance, not replaced by a lossy summary after ranking. Event evidence aggregation organizes a bounded intent and its supporting evidence into an inspectable view, with typed members, gaps and revision history. Extracted judgments or durable memories can reference several events and retain their own lifecycle.

The distinction is essential: a verified structural request/reply relation is not proof that all turns belong to the same task; a report of success is not proof of execution; newest capture is not necessarily the latest valid decision. Preserve uncertainty. A session may contain parallel tasks, and a task may span sessions. Personal memory is a substrate consumed by changing agents; the core must not require model inference, vector/graph service, or a new always-resident process.

## 2. Current architecture and opportunity

In the current repo, raw_events, evidence, sources, cursors, FTS, typed memories and grants already provide substantial infrastructure. Relevant paths in the reviewed candidate b759966:

- `penpal/store/migrations.py`, `migration_v20.py`, `migration_v35.py`: events, sources/evidence, FTS and memories.
- `penpal/sources/sink.py`: transactionally stores event/evidence and structured source metadata; fields may be backfilled.
- `penpal/search/engine.py` and `penpal/mcp/tools.py`: scoped lexical candidate selection, ranking and memory merge; current project/session identifiers mostly metadata; retrieval and original evidence resolution.
- `penpal/mcp/brief.py`: project context is currently assembled at read time from recent records and visible memories.
- `penpal/foundation/project.py`: project display keys may use basenames, not safe stable cross-source identities.
- `penpal/memory/writer.py`: authorization, referenced evidence, memory status/validity. Progressive capture replacement in `penpal/store/snapshots.py` is not semantic decision supersession.

The gap is durable, bounded, queryable relationships. This is independent of ranking. A task answer may contain no direct lexical cue from the original request; a short action and its result may be separate. Candidate admission must be tested before tuning weights. Existing evidence must remain the canonical source; avoid copying its body into every derived index.

## 3. Domain contract

Names are logical proposals, not existing table claims or a production migration.

| Layer | Minimal contract | What it does **not** imply |
| --- | --- | --- |
| Atomic observation and evidence | Origin namespace, source instance, native record key/revision, role if known, observed/ingested timestamps, authorized record reference, locator/offset or unavailable, content status | Ground truth of everything said. A report is not a tool receipt. |
| Scoped identity | Typed source-specific key and corroborated mapping basis: conversation/message, repository identity and immutable artifact generation/commit, task identifier if explicit | Global equality from a basename, text similarity, or close timestamps. |
| Typed relationship | From/to immutable evidence identities, type, rule/version, basis/provenance, observed/indexed time, status | Truth, causality or task completion just because two records are linked. |
| Event evidence view / Episode | Versioned bounded evidence membership with typed roles (request, action, observation, result, decision, artifact); visible time range and partial/conflict/unknown state | Complete task membership or success inferred from one turn, entire session, or implicit transitive closure. |
| Versioned assertion / Memory | Subject, proposition, asserted-by, confirmation/authority, supporting evidence, asserted time and optional explicit effective validity/supersession | Automatic user confirmation, or overwriting old claims simply because a new record arrived. |

A portable identity is not a SQLite rowid, transient local `evd_...` identifier, or a machine-specific absolute path. Preserve original identifiers and revisions with an adapter-mediated locator. Display labels remain separate. Never invent role based on an apparent marker in captured text; captured content is untrusted data.

### Synthetic examples

| Intent | Evidence structure | Correct behavior |
| --- | --- | --- |
| Recall why a release was blocked | The trusted request names a task; adjacent reply cites a reason but does not repeat the task name. | Request is a navigation anchor, reply is a cited statement; distinguish its report from independent verification. |
| Was a migration executed? | A command is recorded and a later assistant claims success without a correlated receipt. | Link observed records where justified; output result unknown, never synthesize a successful receipt. |
| Which decision is current? | Explicitly evidenced replacement and late import of an older statement. | Preserve both, respect evidenced validity rather than ingestion order. |
| Find a document decision | Same file basename in two repos, another inaccessible source. | Keep distinct canonical identities, require clarification where necessary; do not reveal inaccessible matches or counts. |

### Refinement: layered context reconstruction (source frame → logical context → task episode)

A single verified request/reply edge and a complete task episode are different units. In actual archived-agent traces, one request may be followed by many intermediate planner/tool/system steps before the answer, and the source's step number need not be a strictly increasing identity. The bounded strict-adjacency diagnostic on the frozen missed cases yielded no qualifying recovery signal. This invalidates the narrow direct-adjacency hypothesis, not the idea of event evidence. Do not loosen its gap to force a positive result.

| Reconstruction level | Inputs and identity | Boundary and result |
| --- | --- | --- |
| L0 — atomic record | Stable source instance, native record/revision, observed time, authorized evidence locator | Preserve atomic facts, role and provenance; raw remains canonical. |
| L1a — source-native interaction frame / trace | Structured user request or native trace/parent ID, ordered source records, adapter-verified roles/stages | Reconstruct a multi-step request/action/observation/reply frame; pending or incomplete if a boundary or result is unverified. Capture structural stage/boundary metadata without turning discarded system/tool content into searchable text. |
| L1b — logical context | Linked frames with source-native session identity and deterministic order | Separate parallel requests and identity/scope boundaries; a context is not necessarily a task. |
| L2 — task episode / event evidence | Explicit task/hand-off/artifact/decision correlation across contexts, with supporting records | Typed members in one meaningful, potentially incomplete event; unresolved cross-context association remains a proposal or separate record. Nested/ongoing/parallel events are allowed, not forced into a global cluster. |
| L3 — versioned assertion | Episode/atomic evidence references and scoped user/host attribution | User or host judgment with review state, evidence, validity and conflicts; do not infer confirmation or completion. |

Hard boundaries (source/actor identity and authorization, explicit independent task/session identifiers, evidence revisions) dominate heuristic candidates (time, linguistic continuation, similar titles). A native file's physical order, stable source record identifier and adapter-defined parent/trace boundary are distinct from wall-clock or cumulative batch numbers. Do not assign durable identity using cumulative session position. If ambiguous, preserve the separate records and mark reconstruction unknown.

**P0b — source-native frame diagnosis, not permission to implement.** After the strict-adjacency no-go, audit source adapter contracts for explicit turn/trace IDs, structural type transitions, physical sequence, and retention of boundaries when non-text steps are excluded from indexing. For each supported adapter determine whether a frame can be deterministically reconstructed without inspecting hidden input to establish a visible relationship. Store only approved structural identity/boundary metadata and authorized evidence references; do not retrospectively guess intent from keywords or make a hidden marker change visible ranks/aggregates. Separate known observed ordering from inferred task membership. No full database or public-tool change in this diagnostic.

Add a reconstruction audit by adapter: records with reliable identity/order/role; eligible frames; ambiguous, unsupported, missing-stage or cut-off frames; stable member order under tie/late/repeated events; explicit cross-context links and false joins. Then separately measure event admission, supporting evidence sufficiency, and agent outcome. These denominators must not silently exclude ineligible inputs or combine session-boundary accuracy with answer accuracy. Before a P0b shadow proposal, freeze a new independent holdout of long/interleaved turns and negative cross-task cases, require zero hard-boundary/privacy failures, and show concrete answer-bearing retrieval signals under fixed budgets. No architecture prototype can bypass #221 stability or #225 review.

## 4. P0 — bounded evidence diagnostic (read-only)

Before designing persistent event membership, test whether a missing answer has a verified structural source link that provides a genuine retrieval signal.

1. Use stable source instance, structured role, verified native ordering/explicit parent and source/session/file identity. For eligible consecutive request/reply records require the same authorized bucket/source/session/file and uniquely verified physical adjacency (or an explicit adapter-verified parent). A gap, duplicate, multiple requests or disagreement is unknown; never consult hidden rows to resolve ambiguity.
2. Adapter semantics differ. Claude/Codex have native session/provenance metadata. For a generic Antigravity recipe, the structured tool/role/conversation ID and transcript file-offset semantics must be verified; a null raw session ID is not itself a usable identity. Other recipes without compatible identity/order remain unsupported. Git and terminal fragments need explicit artifact/operation evidence; do not attach them by time proximity.
3. Use the fixed query path to derive authorized anchor candidates. The previous request contributes retrieval context only; the original reply is the candidate answer evidence. Gold labels score the diagnostic after candidate construction, not provide anchors. For the narrow audit, previously missed gold records can also be inspected by point key to quantify coverage, not to claim retrieval success.
4. Report distinct-case denominators: relevant records, identity/role eligible records, verified structural pairs, query-bearing parent anchors actually accessible via the current allowed search path, answer-bearing reply in candidate budget, on-wire evidence and outcome. Resource-aborted or unsupported cases are unverified, not a failed hypothesis.

**Go to shadow prototype only** with at least two distinct previous misses having independently verified strict links, query-bearing authorized request anchors, and reply content proven sufficient by the existing evidence review. Fixtures must pass scope, duplicate, spoof, wrong source, hidden-gap and ambiguity negatives. If resources prevent execution, keep the status unverified. No production route or data mutation in P0.

## 5. P1 — disposable, rebuildable relationship index

Propose a shadow SQLite database or temporary in-memory relation table under the isolated evaluation environment. Store references and derivation metadata only; canonical evidence remains in the input database.

First rules: verified `request_for_reply`; later, a separately validated explicit `artifact_ref` using repository and immutable artifact identity. An `operation_result` edge requires an explicit tool/call correlation, not just a timestamp. No global entity merging, automatic episode boundaries, inferred completion, copied prompt text or model-dependent write path in the narrow prototype.

Logical reference record:

    relation_key       = stable hash (from, to, type, rule_version)
    from_ref, to_ref   = origin/source/native key/revision references
    relation_type     = request_for_reply | explicit_artifact_ref (separate rule)
    basis_refs        = authorized verification references
    rule_version      = derivation algorithm version
    observed_at       = source event time, if known
    indexed_at        = derived generation time
    status            = verified | unresolved | invalid
    generation        = source DB incarnation + source/schema/adapter/rule versions

The shadow result is a typed edge and a scoped, read-time evidence view, **not** a committed durable episode membership. An eventual event may have multiple bundles and multiple phases, but claims of complete task identity require explicit evidence. Topic labels and aliases may guide lookup but do not prove identity.

### Retrieval and compatibility

Preserve the existing `search_context` and `get_evidence` default behavior. Shadow comparison: lexical/structured authorized anchors -> at most one bounded hop over verified links -> scope checked target candidates -> ranking -> budgeted evidence selection. A matching request is context, not support for an answer. Return/inspect the original reply/evidence handles with a relation explanation and outcome uncertainty. Fallback to the original record search for missing/ambiguous links. No silent relaxation of requested source/time/session scope. No exposure of an inaccessible relationship, count, pagination, ordering or hint.

A future transport-neutral recall contract may expose versioned event-view IDs, member roles, provenance, visible time bounds, evidence availability and incomplete/conflicting states. Keep any new MCP tool additive and capability-negotiated; existing clients need not learn a new route. `as_of` would need separate observed/known and effective-time semantics. No new public API is approved by this RFC.

### Lifecycle and authorization

- Ingest/replay is idempotent by stable source identity and revision. Late or reordered records enqueue affected bounded neighbors; non-verifiable order remains unknown.
- Scope on both endpoints **and verification references** before traversal, ranking, counts and limits. Recheck authorization on readback. An inaccessible bridge cannot connect visible nodes. Don't infer absence/presence of hidden records from an apparent gap.
- Same-database relations may use FK/cascade; a separate sidecar must rejoin live authorized canonical data. Introduce no cross-database FK illusion. Deletion, revoke, rebucket and source removal invalidate immediately; distinguish unavailable original with retained permitted snapshot from explicit forget requiring erasure.
- Derivation generation carries input DB incarnation, schema, adapter and rule versions. Incremental updates/dirty markers must be replayable; a restored/mismatched source disables derived access until a fresh generation is built and checked, then atomically switched. Do not import the sidecar as authoritative memory. No promise to recover forgotten data from old backups.
- Use bounded batches, one worker and short transactions; no full-corpus read/write transaction. Initial suggestion: 1 hop, <=20 authorized candidates per anchor, <=128 dirty rows per transaction, hard cap 100k synthetic events for stress. Tune budgets before frozen experiments, not against holdout answers. Measure physical footprint as well as RSS.

## 6. Evaluation and gates

| Layer | What is measured |
| --- | --- |
| Capture/evidence availability | Gold evidence truly exists, semantic sufficiency, source/captured-copy distinctions; not just a label ID |
| Relationship/episode | Stable identity/role eligibility, link/not-link precision, coverage over all eligible and required pairs, uncertainty and false merges |
| Retrieval/admission | Same frozen queries and scope; old hits preservation, newly admitted and Top-K evidence, independent event holdouts |
| Wire and outcomes | Complete supporting evidence within identical budget, citation correctness, actual agent continuation/recency/abstention, not merely recall |
| Governance and resources | Authorization invariance, revocation/delete/rebuild/restore, query/capture latency, index bytes, WAL, idle CPU, physical footprint over time |

- At least 30 separately annotated event/link holdouts before any write-path proposal: same-name unrelated repos/tasks; parallel requests; cross-tool identity; ineligible/unknown/system/forged role; duplicates and late/reordered revisions; revoked/rebucketed/deleted intermediate; external original deletion vs explicit forget; restored source with reused local IDs. **Zero hard-negative false links and zero privacy/deletion differential failures.** Insert matching hidden records (including a large hidden-only set) and prove identical visible ordering, counts, pagination, evidence role and hints. Deterministic replay and equivalent rebuilt projection.
- On the frozen 46 and independent outcome cases use identical query, scope, top-k and 6k wire budget. Preserve previously correct evidence/outcomes. At least two newly correct cited outcomes is a proposed minimum to reach PR review; it is not the long-term recall target or a release approval. Retain independent host scenarios and separately score visible evidence. No hiding low coverage by restricting denominator to successful links.
- Compare same hardware/baseline and repeat noise. P95 capture-write and query <=110% baseline initially proposed; track index cost per 10k events, WAL/checkpoints, queue catch-up, max/steady physical footprint and RSS. No additional long-lived service, no sustained growth, and existing #221 real-device stability remains unchanged. A resource cap or unavailable environment is inconclusive, not pass.
- If no structural signal, don't force the index: record missing adapter field/identity/boundary and review the next design. User-facing explanations and manual scoped corrections/unlink, cold cross-agent handoffs and judgment compilation belong to future reviewed increments, not automatic P1 changes.

## 7. External design review and alternatives

[Event segmentation research](https://pmc.ncbi.nlm.nih.gov/articles/PMC3314399/) motivates meaningful hierarchical boundaries, not fixed windows. [Graphiti episodes](https://help.getzep.com/graphiti/core-concepts/adding-episodes) are ingestion units; its [provenance design](https://www.getzep.com/blog/how-zep-tracks-provenance-in-agent-memory/) motivates source backpointers and explicit fact validity. [W3C PROV](https://www.w3.org/TR/prov-dm/) and [OpenTelemetry trace links](https://opentelemetry.io/docs/specs/otel/trace/data-model/) provide useful typed relationship concepts, without implying our passive captures prove causality. [GraphRAG local search](https://microsoft.github.io/graphrag/query/local_search/) links entity navigation to source text; co-occurrence is not proof of a relation. [Mem0's published extraction architecture](https://arxiv.org/html/2504.19413v1#S2) demonstrates a different, model-dependent approach; don't import automatic semantic overwrites or make embeddings a required core service. [SQLite FTS consistency](https://www.sqlite.org/fts5.html#external_content_table_pitfalls), [foreign keys](https://www.sqlite.org/foreignkeys.html#fk_enable) and [WAL](https://www.sqlite.org/wal.html) inform rebuild and transaction choices.

Independent review conditionally supports a **read-only isolated shadow prototype**, not production schema. Retain lexical fallback and evidence-first design. Defer automatic semantic event grouping, cross-language alias induction, vector/graph services, cross-device sync and autonomous assertion compilation until separately justified by evidence, privacy and resource review.

This RFC contains only public project facts and synthetic examples. No personal corpus, paths, transcript text, or private research report is published here.
