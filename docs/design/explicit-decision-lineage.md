# Explicit decision evidence and revision readback (0.5 scope)

A host can already save a decision with `commit_memory`, attach exact
`evidence_ids`, and explicitly supersede one of its own memories. These are
**host-declared relationships**, not Penpal's determination that a real-world
event or judgment has been independently verified. User confirmation of a memory
is represented separately from model-inferred authority.

`get_judgment_lineage({"memory_ids":["mem_42"]})` reads that host's declared
decision evidence group, including references from multiple authorized sources.
With 2–8 known memory IDs it returns those explicitly connected revisions in
declared supersession order. The input order and timestamps do not establish the
relationship. An unrequested successor is not disclosed, and the last returned
revision is not asserted to be current or complete. No tool discovers earlier
revision IDs automatically. Keep the IDs returned by commit_memory, or use an
existing visible decision ID from search_context.

The source readback continues through `get_evidence(full=true)`: a reference
does not establish that the original still exists, or that a claim is true. A
decision from a different host, an unlinked decision, an inaccessible/missing/
deleted endpoint, a cycle/ambiguous/incomplete selection, or a bound exceeded
returns the same unknown response without partial results. A revoked token
returns the common permission-denied response. This applies uniformly to each
host identity and grants; host ownership is independent of the underlying
capture source. The explicit group may include any currently authorized
searchable sources. Limits are eight decisions, sixteen refs per decision,
and thirty-two refs total. No event graph/schema migration or external model.

The read projection uses the pinned DB authority and the same connection for
authorization, evidence revalidation and publication; it does not save or alter
memory records or follow arbitrary source paths. The normal local MCP audit
contains status/count but not judgment text. It uses the common response
redaction backstop. Grant/source changes cause a fresh authorization check
before publication. Revocation after that check cannot recall a returned reply.

Automatic cross-source event identity, event discovery from an arbitrary query,
verified artifact identity, inferred handoffs, and storage-time event-index
construction are separate #225 work. This tool must not be presented as those
capabilities.

The final publication check occurs after the tentative audit and also checks
process redaction settings. A late denial records a correction (null result
count) where the authoritative database remains available. The earlier audit
is not a delivery receipt; changes after the final check cannot recall a reply.
