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

A source capability declaration must separately establish `identity`, `order`, `parent`, `branch` and `role`. Namespace IDs by source instance, stream/branch and native record revision; distinguish import lineage (same observation replay) from independent repetitions. A trace identifier establishes native containment, not a unique user task. One frame can contain multiple intents, one reply can serve several requests, and regenerated/forked replies can have separate causal parents. Store typed many-to-many edges only when the declared semantics support them.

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
| L2 — task episode / event evidence | Explicit task or owner-confirmed handoff correlation across contexts; a shared artifact reference alone never establishes sameness of task | Initially a query-scoped, inspectable evidence bundle or task hypothesis; durable episode identity and membership require separately verified task boundaries and revision semantics. Unresolved cross-context association remains a proposal or separate record. Nested/ongoing/parallel events are allowed, not forced into a global cluster. |
| L3 — versioned assertion | Episode/atomic evidence references and scoped user/host attribution | User or host judgment with issuer, authority, subject and jurisdiction/scope, evidence, explicit effective interval and known-at time. A retraction without replacement is unknown, not approval; an unrelated scope is neither supersession nor conflict. |

Hard boundaries (source/actor identity and authorization, explicit independent task identifiers, branch/stream identity, evidence revisions) dominate heuristic candidates (time, linguistic continuation, similar titles). Session identity bounds a native frame, not a cross-context task. Shared immutable artifact identity only permits `references_artifact`; it is not proof of task membership or permission for artifact-mediated intent traversal. A native file's physical order, stable source record identifier and adapter-defined parent/trace boundary are distinct from wall-clock or cumulative batch numbers. Do not assign durable identity using cumulative session position. If ambiguous, preserve the separate records and mark reconstruction unknown.

**P0b — source-native frame diagnosis, not permission to implement.** After the strict-adjacency no-go, audit source adapter contracts for explicit turn/trace IDs, structural type transitions, physical sequence, and retention of boundaries when non-text steps are excluded from indexing. For each supported adapter determine what native containment, order, explicit parent and branch relationships are independently attested without inspecting hidden input to establish visible relationships. Structural order alone does not prove causality or reply-to. Prove a scope-safe positive and negative pair for each emitted rule. Store only approved structural identity/boundary metadata and authorized evidence references; do not retrospectively guess intent from keywords or make a hidden marker change visible ranks/aggregates. Separate known observed ordering from inferred task membership. No full database or public-tool change in this diagnostic.

Add a reconstruction audit by adapter: records with reliable identity/order/role; eligible frames; ambiguous, unsupported, missing-stage or cut-off frames; stable member order under tie/late/repeated events; explicit cross-context links and false joins. Then separately measure event admission, supporting evidence sufficiency, and agent outcome. These denominators must not silently exclude ineligible inputs or combine session-boundary accuracy with answer accuracy. Before a P0b shadow proposal, freeze a new independent holdout of long/interleaved turns and negative cross-task cases, require zero hard-boundary/privacy failures, and show concrete answer-bearing retrieval signals under fixed budgets. No architecture prototype can bypass #221 stability or #225 review.

## 4. P0 — bounded evidence diagnostic (read-only)

Before designing persistent event membership, test whether a missing answer has a verified structural source link that provides a genuine retrieval signal.

1. Use stable source instance, structured role, verified native ordering/explicit parent and source/session/file identity. The historical strict-adjacency experiment used consecutive physical records and yielded no signal. It is a diagnostic only, not an admissible production relationship rule. Adjacency (even after filtering) is not a reply-to proof; hidden insertion can change physical adjacency while authorized content stays constant. Emit a relationship only with adapter-attested native parent/trace membership whose complete verification is authorized and independent of hidden inserts; otherwise abstain, with lexical fallback in both visible and hidden-insert variants. A narrower physically isolated partition must be proven, not assumed.
2. Adapter semantics differ. Claude/Codex have native session/provenance metadata. For a generic Antigravity recipe, the structured tool/role/conversation ID and transcript file-offset semantics must be verified; a null raw session ID is not itself a usable identity. Other recipes without compatible identity/order remain unsupported. Git and terminal fragments need explicit artifact/operation evidence; do not attach them by time proximity.
3. Use the fixed query path to derive authorized anchor candidates. The previous request contributes retrieval context only; the original reply is the candidate answer evidence. Gold labels score the diagnostic after candidate construction, not provide anchors. For the narrow audit, previously missed gold records can also be inspected by point key to quantify coverage, not to claim retrieval success.
4. Report distinct-case denominators: relevant records, identity/role eligible records, verified structural pairs, query-bearing parent anchors actually accessible via the current allowed search path, answer-bearing reply in candidate budget, on-wire evidence and outcome. Resource-aborted or unsupported cases are unverified, not a failed hypothesis.

**P0 direct adjacency: No-Go.** P0b may explore at least two distinct prior misses with independently verified explicit native links, query-bearing authorized anchors and sufficient reply evidence. This only qualifies a diagnostic for further testing; it is not an independent estimate of benefit or approval to persist an index. Fixtures must pass scope, duplicate, spoof, wrong source, hidden-gap and ambiguity negatives. If resources prevent execution, keep the status unverified. No production route or data mutation in P0.

## 5. P1 — disposable, rebuildable relationship index

Propose a shadow SQLite database or temporary in-memory relation table under the isolated evaluation environment. Store references and derivation metadata only; canonical evidence remains in the input database.

First rules: verified `request_for_reply`; later, a separately validated explicit `artifact_ref` using repository and immutable artifact identity. An `operation_result` edge requires an explicit tool/call correlation scoped to source instance, run and branch, not just a repeated call ID or timestamp. `references_artifact` cannot bridge unrelated tasks. No global entity merging, automatic episode boundaries, inferred completion, copied prompt text or model-dependent write path in the narrow prototype.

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

A future transport-neutral recall contract may expose versioned event-view IDs, member roles, provenance, visible time bounds, evidence availability and incomplete/conflicting states. Keep any new MCP tool additive and capability-negotiated; existing clients need not learn a new route. `as_of` would require separate event observation time, transaction/known-at time, explicit effective interval and current access epoch; no historical query resurrects revoked or forgotten evidence. No new public API is approved by this RFC.

### Lifecycle and authorization

- Ingest/replay is idempotent by stable source identity and revision. Identical retry is a no-op; identical claimed identity/revision with unequal canonical contents, role or parent is a collision to quarantine and invalidate, never first/last-writer-wins. Adapters must specify rotation/truncation, rewritten streams, reused native IDs and exact revision resolution (or unavailable). Late or reordered records enqueue affected bounded neighbors; non-verifiable order remains unknown. A distinct genuine action must not deduplicate by text/time.
- Scope on both endpoints **and the complete rule-specific proof** before traversal, scoring statistics, ranking, counts and limits. Proof includes explicit identity/parent/branch/role witnesses, source lineage and adapter/rule version; a bare list of evidence references is not proof of independence from hidden inputs. An inaccessible bridge cannot connect visible nodes. Don't infer absence/presence of hidden records from a gap. Ranking/selection itself must be projection-invariant. A query uses a consistent authorized snapshot and validates the live monotonic grant/data epoch at response publication; on change retry or fail closed the whole response (including cursor, hints, counters and caches), not just remove stale rows after ranking.
- Same-database relations may use FK/cascade; a separate sidecar must rejoin live authorized canonical data. Introduce no cross-database FK illusion. Deletion, revoke, rebucket and source removal invalidate immediately; distinguish unavailable original with retained permitted snapshot from explicit forget requiring erasure.
- Derivation generation carries input DB incarnation, schema, adapter and rule versions. Incremental updates/dirty markers must be replayable; a restored/mismatched source disables derived access until a fresh generation is built and checked, then atomically switched. Do not import the sidecar as authoritative memory. A restored generation alone does not prove an erasure was preserved: require surviving authoritative monotonic erasure state keyed by stable identity/lineage, or quarantine an unverifiable old restore until owner-authorized reconciliation. Never replay a still-forgotten observation or silently treat stale grant state as current. Missing upstream source with permitted stored copy is not explicit forget. No promise to recover forgotten data from old backups.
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
- The 46 examined cases are a frozen regression/diagnostic suite, not an untouched confirmation set. Independent holdouts must be source/task/branch-cluster separated before design is tuned (all paraphrases, mirrors, forks, revisions and counterfactual twins in the same split). Begin bounded discovery with 12–20 independently selected native-format event families, across at least two proven adapters if feasible; use disposable nonpersonal projects or locally adjudicated authorized records, not only known misses. Include eligible and ineligible examples, changed decisions, interrupted handoffs and missing receipts. Blind annotators independently label sufficient evidence, typed relations, boundaries and correct next action/abstention; adjudicate disagreement without viewing system scores. Keep synthetic hard-negative assertions distinct from natural-data outcome rates. At least two new correctly cited outcomes over the strongest simpler baseline is an exploratory review signal only, not a statistically reliable effect, production threshold or release approval. Preserve previously correct deterministic evidence projections; use paired repeated pinned-host runs for stochastic outcomes. Cite spans/revisions that entail each decisive claim, not a plausible answer from host prior. Report paired wins/losses, ambiguity and denominator for every layer.
- Compare same hardware/baseline with repeated cold and warm workload blocks and absolute as well as relative latency; include background work. P95 capture-write and query <=110% baseline initially proposed; track index cost per 10k events, WAL/checkpoints, queue catch-up, max/steady physical footprint and RSS. No additional long-lived service, no sustained growth, and existing #221 real-device stability remains unchanged. A resource cap or unavailable environment is inconclusive, not pass.
- If no structural signal, don't force the index: record missing adapter field/identity/boundary and review the next design. User-facing explanations and manual scoped corrections/unlink, cold cross-agent handoffs and judgment compilation belong to future reviewed increments, not automatic P1 changes.

## 7. Independent challenge and experiment matrix

Critical architecture decisions require independent reviews of product semantics, correctness/privacy and evaluation validity on the same frozen proposal, before implementation. Record disagreements, specific counterexamples, evidence, decision rationale, and unresolved questions. Independent votes do not establish truth; counterexamples override consensus. Re-review materially changed contracts.

Compare on identical scope, query, ranking/packing where appropriate, top-K, serialized wire budget (6,000 Unicode characters for the fixed search response, including relationship metadata; identical documented readback-call and model-context caps), pre-rank scoring/fan-out budget and pinned host:

| Arm | Mechanism | What it establishes |
| --- | --- | --- |
| A | Current lexical and structured retrieval | Reference behavior |
| B | Stronger exact/native identifier lookup and scoped query-time native parent/frame join | Whether native relationships are useful without persistence |
| C | Same B semantics and candidates via disposable precomputed relation projection | Whether indexing is needed for cost/reliability, not whether a different ranker wins |
| D | Flat versus grouped evidence views over the same evidence and token budget; optional offline placebo/shuffled links | Whether event packaging helps the host beyond simply retrieving more evidence |

Include negative cases and identical inputs; use oracle candidates only to diagnose later ranking/packing/host failure, never to claim retrieval. Collect independent annotation and outcomes with blinded graders; report paired wins/losses and resource distributions. If B ties C at acceptable latency/cost/rebuild and revocation, prefer B, not a new persistent index. If D fails to improve continuation/correct abstention, don't promote episode membership. If no trustworthy adapter relationships exist, improve source contracts or keep atomic recall rather than manufacture links.

### Required counterexample fixtures (proposed, not yet passed)

- Native branch/regeneration: two tasks in one session, shared reply plus regenerated fork, repeated call IDs across runs. Verify only explicit parents/results, never accidental cross-run success.
- Same immutable commit used for preview, review and rollback: no inference production shipped; actual correlated production receipt required. Exact artifact identity is not task identity.
- Scope-aware decisions: production hold, preview go, later retraction without replacement, and late import of earlier statement. Ask known-at and effective-at separately; current production outcome remains unknown. Report only the latest decision verifiable from visible evidence, not global truth.
- Hidden insertion: compare request/reply with and without a denied intervening record and denied duplicate; no adjacency-derived relationship in either projection; explicit wholly authorized parent must still work. Insert hidden records before candidate limits and scoring and require identical visible output including hints/counts/ranks/cursors.
- Query race: pause after candidate selection, revoke only a proof witness while endpoints remain authorized, resume; no stale relation, hint, rank or continuation. Retry/abstain atomically.
- Restore/replay: restore stale database and sidecar with previously forgotten event, reused local IDs, same schema; never rediscover forgotten content. Include independently repeated observation versus true replay and rewritten source revisions.

Thirty-plus deterministic hard-negative fixtures are a correctness gate, not a population safety estimate. Keep natural held-out outcome tests independent; report uncertainty and avoid selecting an architecture merely because it rescues known misses. Document which tests are proposed, executed and blocked.

## 8. External design review and alternatives

[Event segmentation research](https://pmc.ncbi.nlm.nih.gov/articles/PMC3314399/) motivates meaningful hierarchical boundaries, not fixed windows. [Graphiti episodes](https://help.getzep.com/graphiti/core-concepts/adding-episodes) are ingestion units; its [provenance design](https://www.getzep.com/blog/how-zep-tracks-provenance-in-agent-memory/) motivates source backpointers and explicit fact validity. [W3C PROV](https://www.w3.org/TR/prov-dm/) and [OpenTelemetry trace links](https://opentelemetry.io/docs/specs/otel/trace/data-model/) provide useful typed relationship concepts, without implying our passive captures prove causality. [GraphRAG local search](https://microsoft.github.io/graphrag/query/local_search/) links entity navigation to source text; co-occurrence is not proof of a relation. [Mem0's published extraction architecture](https://arxiv.org/html/2504.19413v1#S2) demonstrates a different, model-dependent approach; don't import automatic semantic overwrites or make embeddings a required core service. [SQLite FTS consistency](https://www.sqlite.org/fts5.html#external_content_table_pitfalls), [foreign keys](https://www.sqlite.org/foreignkeys.html#fk_enable) and [WAL](https://www.sqlite.org/wal.html) inform rebuild and transaction choices.

Independent review supports the **read-only P0b diagnostic only**, not production schema or a persistent shadow index. Retain lexical fallback and evidence-first design. Defer automatic semantic event grouping, cross-language alias induction, vector/graph services, cross-device sync and autonomous assertion compilation until separately justified by evidence, privacy and resource review.

## 9. P0b checkpoint — adapter capability audit

Candidate audited: [b759966](https://github.com/Longfellow1/penpal/tree/b759966dcba05df7f7524a45dd25a615f80e18eb). This is a code/isolated synthetic audit, not a claim of native corpus coverage, end-to-end retrieval improvement, or release readiness.

| Adapter | Actually retained | Relationship qualification |
| --- | --- | --- |
| [Claude Code](https://github.com/Longfellow1/penpal/blob/b759966dcba05df7f7524a45dd25a615f80e18eb/penpal/sources/plugins/claude_code.py#L206-L256) | Structured row actor; session; native uuid/messageId when present (line fallback); `parent_uuid`; project source locator and evidence file/line. Tool-only and other unsupported content is skipped. | Direct explicit parent is a **diagnostic candidate**, not certified causality. Require independently matching retained native identity, source instance/session/branch proof where applicable, exact evidence provenance and authorization of parent/child. No jumping across omitted tool/hidden records. Missing native ID, collision or missing proof => unknown. No independent revision/branch contract yet. |
| [Codex CLI](https://github.com/Longfellow1/penpal/blob/b759966dcba05df7f7524a45dd25a615f80e18eb/penpal/sources/plugins/codex_cli.py#L353-L445) | Structured message actor, session/thread identity, ordinal/line locator; `turn_context` contributes cwd, not persisted parent/turn/branch. | Native parent association **unsupported** in current projection. Session or chronological order alone is navigation, not a reply link. |
| [Antigravity recipe](https://github.com/Longfellow1/penpal/blob/b759966dcba05df7f7524a45dd25a615f80e18eb/penpal/sources/catalog/antigravity.toml#L10-L18), [generic engine](https://github.com/Longfellow1/penpal/blob/b759966dcba05df7f7524a45dd25a615f80e18eb/penpal/sources/recipes/engine.py#L693-L800) | Type-mapped user/planner text; tool + normalized role + conversation (path-derived fallback), message/external ID (line/path-derived fallback), evidence locator. System/tool/unknown steps excluded. Generic configured IDs may be stronger but arbitrary parent/branch/revision not retained. | Same transcript membership may be navigational, not task or reply proof. Recipe/cursor identity and emitted source ID differ; don't equate raw source_id with installation/recipe. Hidden insertion or rewrite may shift generated IDs/locators. **Unsupported** for explicit parent. |

Cross-cutting issue: [sink](https://github.com/Longfellow1/penpal/blob/b759966dcba05df7f7524a45dd25a615f80e18eb/penpal/sources/sink.py#L78-L103) persists adapter metadata but uses raw ID returned by [repository](https://github.com/Longfellow1/penpal/blob/b759966dcba05df7f7524a45dd25a615f80e18eb/penpal/store/repository.py#L102-L155). [Evidence insertion](https://github.com/Longfellow1/penpal/blob/b759966dcba05df7f7524a45dd25a615f80e18eb/penpal/store/sync_repo.py#L71-L90) deduplicates by event and locator. In a disposable in-memory SQLite test executing the exact extracted `insert_raw_event` and `add_evidence` functions (minimal schema, unrelated capture/normalization stubs), five assertions held: identical replay reused ID; changed text/parent under the same external ID reused the first row; old parent remained; old evidence line/hash remained; a distinct new native record obtained a distinct ID. This demonstrates a collision/revision ambiguity in the isolated write path, not an observed production incident. Existing external_id and timestamps are insufficient to certify immutable linked provenance. Treat the projected row as a retained observation, not necessarily the latest source revision.

Additional identity counterexample: generic path fallback creates a 40-hex SHA1 conversation ID inside the artifact string. The actual [commit extraction helper](https://github.com/Longfellow1/penpal/blob/b759966dcba05df7f7524a45dd25a615f80e18eb/penpal/sources/sink.py#L269-L277) matched that non-Git digest in an isolated exact-function test. A `commit_hash` entity alone is therefore not a verified Git artifact link; require source-typed immutable commit/receipt and repository identity. Also, [existing session-neighbor lookup](https://github.com/Longfellow1/penpal/blob/b759966dcba05df7f7524a45dd25a615f80e18eb/penpal/search/engine.py#L674-L705) scopes by source label and session, not origin instance/tool/history: equal conversation IDs in distinct generic `ai_tools` transcripts could mix. This is a code-level risk, not a reproduced live incident. Do not repurpose that neighbor lookup as event membership.

Other checks:
- Exact extracted parser methods with synthetic Claude and Codex inputs: **2/2** assertions families passed. Claude retained explicit parent despite intervening row; Codex discarded deliberately provided parent/turn metadata. Text/noise helpers and SemanticEvent envelope were stand-ins; not full registry-to-MCP tests.
- Independent reference model (manifest fingerprint `fnv1a32-js-json-manifest:d7e0c981`): **14/14** deterministic variants, 5 permitted links and 9 abstentions; query-time and precomputed projection agreed, 137 denied matching insertions did not change the normalized visible projection. These are reference model assertions, **not Penpal privacy or retrieval results**. Flat/grouped host outcomes untested. Include exposed locators/handles and all wire metadata in actual privacy differential, not only ranks.
- Next: freeze actual adapter+sink fixtures with isolated nonpersonal native files, including parent swap, fork, replay and rewritten same ID, authorization twins and positive explicit parent; compare current A, A+ exact/structured-only (edges off), B query-time native join, C same join via projection, D flat/grouped under identical budgets. Real authorized corpus diagnostics must not derive candidates from gold; unsupported adapters count in all-case denominator. Require fresh task-family holdout before any design promotion.

**Decision:** continue read-only capability diagnosis, initially Claude direct-native-parent only. Do not infer a relation from time/line/gaps, do not introduce a persistent relation or episode schema, do not claim recall gain until the actual scoped query-time versus strongest simpler baseline is tested. Add and validate stable revision/collision and source binding contract before any production-proof use. Release #221 remains independent.

This RFC contains only public project facts and synthetic examples. No personal corpus, paths, transcript text, or private research report is published here.
