"""Test-only SQL-scoped adjacency over explicitly supplied trusted declaration fixtures.
No production schema/table/write, no adapter attestation. Bounded input is a fixture contract,
not a production index. The relation proofs are selected before projection validation/output cap.
"""

import sqlite3
from reference import Shadow
from penpal.mcp import tools, auth
from penpal.search import engine
from penpal.store.db import database_authority_stamp
from penpal.utils.paths import DatabasePathConflict

FIELDS = (
    "evidence_id",
    "event_id",
    "source_id",
    "external_id",
    "evidence_hash",
    "locator",
    "line",
)
PREFIX = ("l", "r", "w")
COLS = ["edge_idx"] + [p + "_" + f for p in PREFIX for f in FIELDS]


def scoped_declarations(conn, edges, anchor, grant):
    """Only grant-visible, identity-matching record triples selected via PK joins.
    Values are fixture declarations, not untrusted input. No counts returned publicly.
    Projection hash remains Python-validated because production redaction is not SQL.
    """
    if not edges:
        return []
    scope = engine._scope_clauses(
        since_ts=None,
        until_ts=None,
        sources=list(grant.sources) if grant.sources is not None else None,
        buckets=list(grant.buckets),
        event_type=tools.SEARCHABLE_EVENT_TYPES,
        include_penpal_echoes=False,
    )
    if scope is None:
        return []
    where, scope_params = scope
    params = []
    vals = []
    for i, e in edges:
        params.extend(
            [
                i,
                *[
                    getattr(ref, f)
                    for ref in (e.left, e.right, e.witness)
                    for f in FIELDS
                ],
            ]
        )
        vals.append("(" + ",".join("?" for _ in COLS) + ")")
    sql = (
        "WITH declared("
        + ",".join(COLS)
        + ") AS (VALUES "
        + ",".join(vals)
        + ") SELECT d.edge_idx FROM declared d "
    )
    for p in PREFIX:
        sql += f" JOIN evidence {p}ev ON {p}ev.id=d.{p}_evidence_id AND {p}ev.event_id=d.{p}_event_id AND {p}ev.content_hash IS d.{p}_evidence_hash AND {p}ev.locator=d.{p}_locator AND {p}ev.offset_or_line IS d.{p}_line"
    sql += " WHERE (d.l_evidence_id=? OR d.r_evidence_id=?)"
    params.extend([anchor, anchor])
    for p in PREFIX:
        sql += (
            f" AND EXISTS (SELECT 1 FROM raw_events e WHERE e.id={p}ev.event_id AND e.source_id=d.{p}_source_id AND e.external_id=d.{p}_external_id AND "
            + " AND ".join(where)
            + ")"
        )
        params.extend(scope_params)
    # Do not LIMIT before projection equality; full candidate list is bounded by trusted fixture max 96.
    sql += " ORDER BY d.edge_idx"
    plan = [x[3] for x in conn.execute("EXPLAIN QUERY PLAN " + sql, params)]
    # Diagnostics in test only: raw/evidence identities must not full-scan respective tables.
    if any(
        (
            "SCAN e " in s
            or s.endswith("SCAN e")
            or any("SCAN " + p + "ev" in s for p in PREFIX)
        )
        for s in plan
    ):
        raise AssertionError(plan)
    return [r[0] for r in conn.execute(sql, params)]


class SQLShadow(Shadow):
    def select(self, token, client, anchor):
        missing = {"status": "not_found", "items": []}
        try:
            c = self.connect()
            with c:
                c.execute("BEGIN")
                database_authority_stamp(c, expected=self.generation)
                grant = auth.check_access(token, client, "read", conn=c).grant
                if grant is None or self.reference(c, anchor, grant) is None:
                    return missing
                # Prevalidate fixture authority generation/type/context but never publish candidate counts.
                candidates = [
                    (i, e)
                    for i, e in enumerate(self.trusted)
                    if e.generation == self.generation
                    and e.relation in ("operation_result", "explicit_handoff")
                    and self.context_revisions.get(e.context[:2]) == e.context[2]
                ]
                visible = []
                for i in scoped_declarations(c, candidates, anchor, grant):
                    e = self.trusted[i]
                    if not all(
                        self.reference(c, ref.evidence_id, grant) == ref
                        for ref in (e.left, e.right, e.witness)
                    ):
                        continue
                    target = (
                        e.right.evidence_id
                        if anchor == e.left.evidence_id
                        else e.left.evidence_id
                    )
                    if target != anchor:
                        visible.append((target, e.witness.evidence_id, e.relation))
                values = sorted(set(visible))[: self.CAP]
                database_authority_stamp(c, expected=self.generation)
                return {
                    "status": "ok",
                    "items": [
                        {
                            "evidence_id": f"evd_{a}",
                            "witness_id": f"evd_{b}",
                            "relation": r,
                            "claim_status": "unknown",
                            "author_status": "unknown",
                        }
                        for a, b, r in values
                    ],
                    "completeness": "unknown",
                }
        except (sqlite3.Error, DatabasePathConflict):
            return missing
        finally:
            if "c" in locals():
                c.close()
