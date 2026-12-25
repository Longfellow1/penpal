# Canonical event-time projection (v45 initial design; historical)

> **Current 0.6.0 candidate:** the design notes below describe the initial dormant schema, not the current activation path. The schema is globally migrated even with experimental tools off. The owner-only CLI can explicitly prepare selected lanes; the opt-in indexed rollup and pageable inventory use those prepared lanes only. See [current opt-in instructions and boundaries](anchored-trace-rollup-v0.md). There is still no automatic backfill or automatic activation, and no remote preparation tool.

Migration creates three empty tables, their indexes and invalidation triggers.
No historical raw rows are scanned, rewritten or activated. Existing raw stats
and trace rollup remain unchanged; this is not a query-side performance claim.

The local administrative boundary is a trusted, authoritative connection and
caller-owned short BEGIN IMMEDIATE transaction for each operation:
`begin_scope(source,bucket)` returns a fresh generation, then
`rebuild_batch(source,bucket,generation)` advances a durable watermark/cursor or
drains pending material; commit after each batch. No public MCP or CLI rebuild
or query tool is registered. An old generation or authority mismatch returns
unknown; never use that as a complete time result.

Each historical batch selects at most 128 actual row identities in primary-key
order (including sparse gaps, negative IDs and out-of-lane identities), reading
only ID and exact lane membership bit. Only requested-lane timestamps are
materialized. A cooperative 100ms deadline stops between rows, resumes from the
last processed identity; SQLite indexed I/O/locking is not a hard 100ms wall
guarantee. Pending replay also processes at most 128 rows. Invalid/unknown
material is indexed in a lane, without returning global counts.

Preserve raw timestamp exactly. A bounded parse yields UTC microsecond ISO and
parse provenance: explicit_offset or assumed_utc; malformed/nontext is invalid;
oversized text is unknown rather than pretending a parse result. This is not
clock accuracy or independently verified time. Coverage ready means historical
scan completed plus no current-generation pending rows, only under the trusted
writer lifecycle. Time state is separately valid/invalid/unknown; ready does not
make an invalid/unknown time lane complete for a date-range count. A malformed or oversized event_type is projected as NULL (unknown type); a future type-filtered reader must explicitly account for that unknown coverage and must not silently exclude it while declaring completeness.

Tracked raw insert/delete and time/source/bucket/type/ID updates queue or erase
material in the same SQLite transaction; rollback applies to both. Before
unique-key conflict writes, possible victims are conservatively dirtied, even
if a supported dedup retry is a no-op. This catches SQLite REPLACE victim paths
when recursive triggers are disabled. With no tracked scope, trigger guards
avoid extra raw lookups and no material is created. Projection never claims
visibility/redaction or identity beyond its source/bucket scope and time plane.

Scope generations use the currently pinned database path/device/inode authority
and normalizer version. A copied/restored DB at a different identity is unknown
until explicit new generation; the design cannot prove same-inode external
restoration, unobserved policy ABA or arbitrary canonical DB tampering. No
reader is activated from readiness in this version. Future publication requires
a trustworthy recovery generation and exact scoped raw visibility, plus
independent resource and correctness review. Old binaries refuse schema v45.

A new generation is O(1) metadata work; no deletion/backfill of old material at
start. Current raw rows overwrite prior per-ID material as rebuilt. No old
generation is eligible in readiness. This deliberately leaves cleanup/retention
for obsolete generations and external restore protocol to a later review.
