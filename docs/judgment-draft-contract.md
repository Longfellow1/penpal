# Host-declared judgment draft anchor contract (experimental)

Penpal can support a host compiling a captured trace into a structured draft without
pretending to know whether the person authored it, whether an interpretation follows
from it, or whether a model-generated assertion is a confirmed memory.

1. Read `get_evidence(evidence_id, full=true)`; when eligible, the response adds
   `projection_version` and `projection_sha256`. These describe the already redacted,
   at-most-32,000 stored-character projection `evidence.text`, **not** the external
   `original` or its contents. Redaction can change length. The evidence may be a
   captured copy even if the original source is now inaccessible.
2. A host proposes one explicit type (judgment, decision, metric, counterexample),
   text it declares (at most 1,000 characters), and an exact nonempty contiguous
   quote (up to 512 Unicode code points), with zero-based start and exclusive end
   offsets in that projected text. Call `validate_judgment_draft` with those values,
   the evidence_id and projection_sha256. No model call in Penpal is required.
3. An `ok` draft reports a verified projection span and an **unverified host
   interpretation**. The source identity and time are from the granted row; author,
   input modality and policy revision are unknown; persisted is false. The declared
   payload receives Penpal's response redaction. Independent source attribution
   or semantic judgment by the user is required before treating it as confirmed.
4. Missing, hidden, ineligible and malformed IDs share `not_found`; changed visible
   projection yields `stale` only after authorization is rechecked. A wrong quote has
   `invalid_anchor`. Invalid arguments and permission denial never echo the supplied
   text or hidden identifiers. A stale response contains no excerpt or new hash.

The hash is SHA-256 of ASCII JSON (ensure_ascii=true, no whitespace separators) of
`[projection_version, evidence_id, event_id, source, occurred_at, evidence.text]`.
It describes a visible projection, not a signature, proof of immutable history,
global generation, grant revision, policy revision, or cryptographic receipt. The
operation checks current store authority, current same-connection grant and row
equality before publication. An unchanged visible projection can match after a
new session, even if an unobserved intermediate change occurred. It does not prove
historical continuity. The source and grant restrictions are the same as evidence
reads. It accepts content-bearing event types only; layout labels and capture text
do not themselves attest user authorship. It does not persist drafts or change raw
events, evidence availability or memories; normal read audit records still apply.

This is a host-agnostic primitive, not an event aggregation or knowledge production
engine. Multi-evidence event links, historical revisions, capture provenance and
semantic adjudication remain separate work. Never use anchor validation as an
automatic memory confirmation or a substitute for #225 event-level design.

At response publication the same-grant/row snapshot is checked again **after**
the audit write, also rejecting drift in the process redaction settings. The
audit is a pre-publication outcome, not a delivery receipt: when a later gate
rejects it, a denial correction with no result count is recorded where database
authority remains available. No response is released after a failed final gate.
A change after the final check cannot recall a response; this is not absolute
TOCTOU elimination, and the visible hash is not a policy or store generation.
