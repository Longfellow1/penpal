"""Private test-only read-only shadow, not an adapter, store index, or MCP feature."""

from dataclasses import dataclass
from pathlib import Path
import sqlite3
from penpal.mcp import auth, tools
from penpal.search import engine
from penpal.store.db import database_authority_stamp
from penpal.utils.paths import DatabasePathConflict


@dataclass(frozen=True)
class Ref:
    evidence_id: int
    event_id: int
    source_id: int
    external_id: str
    evidence_hash: str
    locator: str
    line: int | None
    projection: str


@dataclass(eq=False, frozen=True)
class Edge:
    relation: str
    left: Ref
    right: Ref
    witness: Ref
    context: tuple[str, str, str]
    generation: tuple


# Fixture registry is explicit authority supplied by the test, not a claim of real adapter provenance.
class Shadow:
    MAX_DECLARATIONS = 96
    MAX_SPAN_READS = 1 + 3 * MAX_DECLARATIONS
    CAP = 2

    def __init__(self, db: Path, trusted: list[Edge], context_revisions: dict):
        self.db = db
        self.trusted = tuple(trusted)
        self.context_revisions = context_revisions
        self.generation = database_authority_stamp()
        if len(trusted) > self.MAX_DECLARATIONS:
            raise ValueError("test fixture declaration budget")

    def connect(self):
        c = sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA query_only=ON")
        return c

    @staticmethod
    def reference(c, ident, grant):
        scope = dict(
            sources=list(grant.sources) if grant.sources is not None else None,
            buckets=list(grant.buckets),
            event_type=tools.SEARCHABLE_EVENT_TYPES,
        )
        row = engine.scoped_evidence(ident, conn=c, **scope)
        if row is None or row["source_id"] is None or not row["external_id"]:
            return None
        where, params = engine._scope_clauses(
            since_ts=None, until_ts=None, include_penpal_echoes=False, **scope
        )
        if not c.execute(
            "SELECT 1 FROM raw_events e WHERE e.id=? AND " + " AND ".join(where),
            [row["event_id"], *params],
        ).fetchone():
            return None
        # Same v40 visible content projection, no original-source reads. Hash is comparison, not signature.
        redacted = tools._redact_payload(
            {"text": (row["excerpt_text"] or "")[: tools.FULL_TEXT_CHARS]}
        )
        if "text" not in redacted or not redacted["text"]:
            return None
        return Ref(
            ident,
            row["event_id"],
            row["source_id"],
            row["external_id"],
            row["evidence_hash"],
            row["locator"],
            row["line"],
            tools._judgment_projection_hash(row, redacted["text"]),
        )

    def select(self, token, client, anchor):
        missing = {"status": "not_found", "items": []}
        try:
            c = self.connect()
            with c:
                c.execute("BEGIN")
                database_authority_stamp(c, expected=self.generation)
                grant = auth.check_access(token, client, "read", conn=c).grant
                if grant is None:
                    return missing
                if self.reference(c, anchor, grant) is None:
                    return missing
                visible = []
                for e in self.trusted:
                    if e.generation != self.generation or e.relation not in (
                        "operation_result",
                        "explicit_handoff",
                    ):
                        continue
                    if anchor not in (e.left.evidence_id, e.right.evidence_id):
                        continue
                    if self.context_revisions.get(e.context[:2]) != e.context[2]:
                        continue
                    # Scope all three refs individually before matching/exposing/grouping/counting.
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
                    if target == anchor:
                        continue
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

    def publish(self, previous, token, client, anchor):
        # Recheck all refs and current grants. Not a daemon integration; final TOCTOU remains a production gate.
        latest = self.select(token, client, anchor)
        return latest if previous == latest else {"status": "not_found", "items": []}
