# Experimental host-declared judgment assets

Opt in with `penpal mcp serve --experimental-judgment-assets`. The two tools
are absent by default. The v43 empty-table/index/trigger migration is **not**
opt-in; initializing an older database with the 0.6.0 candidate globally upgrades it to v45, even if these tools remain off. See [candidate upgrade and rollback](releases/v0.6.0.md).

- Read `get_evidence(full=true)` and optionally `validate_judgment_draft`. An
  explicit `create_judgment_asset` accepts the same declared kind (judgment,
  decision, metric, counterexample), payload, exact visible quote, Unicode
  offsets and projection hash. It independently revalidates inside a
  caller-owned write transaction with both read and write access. It stores
  the redacted declaration, exact anchor and offsets, with no separate raw quote field. A declaration may itself contain quoted text.
- Identical owner/kind/redacted declaration/anchor material is idempotent.
  A different span or evidence is separate. A save is unreviewed, not a
  verified interpretation, user authorship, identity or semantic membership.
  No automatic creation, inference, confirmation or memory mutation.
- `list_judgment_assets` returns only assets of this host under the exact creation grant and anchor scope, by kind
  and asset creation time (default last 30 days, maximum 366 days), up to 10 and 96,000 serialized UTF-8 response bytes.
  Exact current projections rederive the visible quote; changed visible
  anchors report stale with no quote. No total counts or historical/current
  semantic truth claim. Missing/forgotten anchors are not recoverable.
- Scope lanes bind immutable creation grant identity/revision and original anchor bucket/source. Grant reissue/rotation/scope change or anchor rebucket/source/type change permanently hides that asset (no automatic restoration); an explicit new save under current scope is separate. The shared scoped evidence resolver is still checked. Explicit deletion
  of evidence or events removes dependent assets regardless of FK pragma.
  Query candidates are bounded in each allowed lane before merge; no scan of
  denied asset lanes. Canonical local DB integrity remains the trust boundary.
- Write success is checked again after audit. A late denial cannot undo a
  commit already made; a previously authorized save may exist even without
  a successful reply. Identical retry under an authorized visible anchor
  returns the same asset. This is not distributed exactly-once delivery.
- The migration is transactional and pre-migration backup is retained with
  existing backup policy. Old readers must refuse the newer schema; rollback
  restores the v42 backup, losing only changes made after that backup.
  Existing backup retention policy applies. The normal user purge service removes pre-migration backups too. Asset purge follows the explicit anchor, not semantic claims: an unrelated fact that a host included in its own declaration is not independently traceable to another source. Independent local asset review/deletion and multi-anchor retention are future work; do not put material outside the selected evidence scope into declarations.

## Experimental typed query and paging extension

Existing list calls (without new arguments) retain the original recent-page
behavior. To query the declared inventory, pass up to six short `keywords`
(literal case-insensitive AND in the **host-declared, currently redacted
payload**; no semantic or project inference). Pass `keywords=[]` for
unfiltered cursor paging. A match is not verified interpretation or author
attribution. The anchor quote, when its current projection matches, remains
separately visible.

Optional `anchor_source` is an exact source name. `anchor_session` additionally
requires that source and an exact `{"source_instance_id": 1, "session_id": "..."}`
from a previous authorized query's `anchor.source_context`. This is existing
stored source context in the pinned database, requiring a concordant source registry type and ID, not native-session attestation or verified global identity.
Absent/ambiguous context is unknown; no guessed project tags or source paths.

Filter within current owner/creation-grant/anchor-scope lanes before the final
page. At most 64 authorized candidates are examined per call and at most 10
matching assets returned. `has_more` means unexamined candidates (not known
additional matches); `scan_complete` distinguishes a completed scan from an
incomplete page. An empty incomplete page with
`incomplete_reason=authorized_scan_budget` is **not** a no-match result. Continue
with `next_cursor` and the same kind/keyword/source/session/limit filters.
Unspecified time bounds reuse the first page's bounds; explicit changed
bounds or filters invalidate the cursor. An empty completed typed inventory
also says nothing about uncompiled raw history: use `search_context` and
`get_evidence` when raw discovery is needed.

Cursors are opaque process-local capabilities (128 bounded entries, ten-minute
expiry), scoped to exact grant/revision, redaction policy, query and pinned
database. The last examined authorized asset/anchor proof must still match;
rebucket, forget, mutation or changed grants invalidate that continuation.
Every page rechecks current scope and final publication. This is a live keyset, not an immutable cross-page snapshot. The path/device/inode authority stamp and current process redaction booleans cannot prove same-inode database restoration or an unobserved policy change-and-restore (ABA). The process-local cursor is not a durable receipt. No guarantee of
historical continuity or snapshot consistency across pages if other authorized
rows change; process restart, expiry or database replacement needs a fresh query.
No new schema, raw search index, derived project label or automatically created
asset is introduced.
