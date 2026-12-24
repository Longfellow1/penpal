# Experimental host-declared judgment assets

Opt in with `penpal mcp serve --experimental-judgment-assets`. The two tools
are absent by default. The v43 empty-table/index/trigger migration is **not**
opt-in; installing a newer binary upgrades the database.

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
