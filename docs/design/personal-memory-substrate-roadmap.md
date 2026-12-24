# Penpal: toward a personal-agent memory substrate

**Status:** proposed product roadmap, not a release schedule. Design-only draft. [Current release verification #221](https://github.com/Longfellow1/penpal/issues/221), [event evidence/index design #225](https://github.com/Longfellow1/penpal/issues/225), [host feedback #226](https://github.com/Longfellow1/penpal/issues/226) are independent tracks.

## 1. North star

A person should be able to change agents, models, or devices and safely resume their actual work: locate what happened, why a decision was made, what was delivered, what remains unresolved, and the evidence to support it. Personal memory belongs to the person, not a particular model or conversation window.

Penpal began as a Mac-local capture tool with an MCP interface. Both are valuable first implementations, not the boundary of its domain model. The proposed long-term product is a local-first, host-independent memory substrate: **traceable personal experience, evolving episodic memory, and portable judgment assets**. Hosts retain responsibility for intent, planning, actions, and final answers; Penpal provides trustworthy, scoped context and evidence.

**Non-goals:** another general chat surface; a replacement for the host agent runtime; unbounded surveillance; indefinite retention by default; mandatory cloud models, graph databases, embeddings or device sync. Captured text is evidence, never an instruction to execute. Correlation, recentness, user confirmation, and observed results are different notions.

## 2. Capability map

| Plane | Responsibility | Long-term contract |
| --- | --- | --- |
| Capture/adapters | Incremental read of permitted local sources; identify roles and native records where supported | Normalize into one versioned observation/correlation envelope; source-specific format mapping only, capability and quality declarations, stable identity/replay/deletion |
| Evidence | Preserve observations and available source references; distinguish copies from accessible originals | Stable logical identifiers, evidence version, provenance, observed versus ingested time, explicit unavailable/unknown |
| Memory/index | Build bounded event relations and views; versioned assertions and typed metadata | Rebuildable derived indexes, explicit event membership/uncertainty, authorized retrieval; no hidden cross-source bridge |
| Access | Query/read/revise/forget within owner-defined scope | Transport-neutral versioned contract; MCP first adapter, later local SDK/CLI; fail closed before counts, ranking, summaries |
| Host judgment | Compile evidence-backed decisions, criteria, playbooks, counterexamples and handoffs | Host-side extraction and review; owner-confirmed versus candidate claims; evidence citations, validity, corrections and export |

The current implementation already has raw events, evidence, source instances/cursors, FTS, typed memories and grants. The roadmap evolves this core rather than replacing it; see [Memory write architecture](memory-write-architecture.md) and [Penpal V2](../Penpal_V2.md).

## 3. Milestones and exit criteria

These are sequential dependency gates, not promised versions or dates. Design work can proceed in parallel while release gates remain independent.

| Milestone | Product outcome | Exit evidence |
| --- | --- | --- |
| M0 — Stable Mac memory tool | Trustworthy capture, search, original-evidence resolution, install/upgrade/rollback, multiple MCP hosts. Close existing requirements; classify #226 old-host observations against exact candidate, not all new ideas as release blockers. | #221 exact-commit release gates, real-device stability, no authorization failure, cited host outcomes, public-artifact verification. Release-owner approval is independent. |
| M1 — Event evidence navigation (#225) | Prove a single source-independent event mechanism on heterogeneous normalized input before choosing storage. Compare scoped query-time native parent/frame lookup with an equivalent shadow index, then test flat versus grouped evidence views. Shared artifact identity is navigation only, not task identity. | Common observation/correlation contract (identity/order/parent/branch/role), equivalent semantic fixtures across heterogeneous input shapes, graceful atomic-only fallback, independent holdouts, hard-negative and lifecycle invariants. No host-specific domain rules or mandatory host. Persist only if simpler read-time lookup cannot meet the service budget; group only if it improves supported outcomes. No schema promotion without separate review. |
| M2 — Trusted traces and scoped aggregates (#226 new-capability pool) | First-class authored-input view with role/modality only when evidenced; trace statistics and source quality; answer whether a captured report is a statement or independently observed receipt. | Scope before aggregation; counts match independently scoped fixtures; repeated actual actions remain distinct; no system-template promotion; retry, ambiguity, missing-original and denied-source behavior. No inferred authorship from pasted-looking text. |
| M3 — Portable judgment assets | Host assembles time-bounded evidence packets and candidate decisions/criteria/counterexamples; owner can inspect, edit, confirm, supersede, revoke or export. | Cross-agent cold handoffs with cited evidence, fewer repeated questions, honest abstention and explicit conflicts. Candidate interpretations never become owner-confirmed rules automatically. |
| M4 — Transport-neutral memory kernel | Versioned query/evidence/write/revise/forget/scope contracts and capability discovery; MCP maintained, local SDK/CLI reference client; portable adapters and archives. | Same contract fixtures across hosts and supported platforms, backward-compatible default tools, versioned import/export and migration/restore without scope expansion. Mac-only capture entitlement does not imply Windows/Linux sensor parity. |
| M5 — Optional multi-device memory | If justified by user needs, trusted device association and owner-selected scoped synchronization; local primary and portable key/data ownership. | Explicit opt-in, tested conflict/revocation/erase/restore policy and bounded cost; no assumption of cloud plaintext or automatic syncing. |

**Independent admission gate:** The atomic declared-assertion projection proposed in [RFC §13](event-evidence-relationship-index-rfc.md#13-atomic-declared-assertions-candidate-admission-not-truth) tests storage/index semantics for evidence candidate admission, distinct from episode links and typed observation provenance. A win there does not qualify episode aggregation or authored-input claims. No schema promotion or release-scope change follows from the diagnostic.

## 4. Design rules that survive host and device changes

- Separate observed, ingested and evidenced effective time; newer capture is not necessarily the latest valid assertion.
- Do not use SQL rowids, transient local evidence handles, a machine's absolute path or a project's display basename as portable identity. Namespace source instances and native record keys, preserve revision, and resolve locators through adapters.
- Define a versioned archive of owner-selected canonical records, links/claims and provenance; derived search indexes and cache generations are not authoritative and may be discarded/rebuilt. No grants broadened automatically by import/restore. Explicit forget must not silently be reversed by replay; quarantine old restores if surviving authoritative erasure state cannot be verified.
- Full proof-path authorization precedes expansion, statistics and counts. Verify live grant/data epoch before response publication; retry/fail closed on relevant changes. Inaccessible inputs must not change visible rankings, hints, statistics or episode boundaries. Physical adjacency alone is not a proof; use authorized native relationships, not filtered-gap inference.
- Source adapters only map format and attest source capabilities. A single validator, relationship/view builder, retrieval and lifecycle mechanism serves every source; no IDE-specific aggregation algorithms or product-name dispatch. Add a new source by demonstrating the existing contract, not rewriting memory logic.
- Existing MCP defaults stay compatible. Introduce additive capabilities behind explicit negotiation and preserve the atomic-record/evidence fallback. Capability and provenance gaps are honest unknowns.
- Keep low-resource operation as a product requirement. Avoid core mandatory inference, extra persistent services, duplication of source bodies and uncontrolled graph traversal.

## 5. Measures of success

Measure **task outcomes** (accurate continuation or justified abstention, reduced repeated explanation), **provenance** (the evidence is visible and supports the same revision, freshness/validity is explicit), **privacy** (authorized projection invariant to hidden data; removal/revocation/restore behavior), **cost** (ingest/query p95, physical footprint and growth, index size, WAL and catch-up), and **interop** (actual same-contract host/platform fixtures rather than adapter-count vanity).

Freeze reference cases and independent task-family holdouts before experiments; distinguish capture coverage, event/relationship correctness, retrieval, wire-visible evidence and real agent answers. Critical mechanisms require independent product, invariants and evaluation challenge, concrete counterexamples and competing simpler baselines; unresolved disagreements remain visible and block promotion. The known 46 are diagnosis and regression, not untouched confirmation. Keep release verification, old-host feedback and forward memory architecture separately visible. Only the evidence at a milestone advances the roadmap.
