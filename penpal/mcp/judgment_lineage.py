"""Bounded, read-only projection of a host's explicitly declared decision evidence.

No discovery, semantic association, source-side I/O, or mutation of memory/graph state.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Any, Optional

from penpal.mcp import audit, tools
from penpal.mcp.auth import Grant, check_access
from penpal.search.engine import scoped_evidence
from penpal.store.db import database_authority_stamp, get_conn
from penpal.utils.paths import DatabasePathConflict

TOOL = "get_judgment_lineage"
MAX_REVISIONS = 8
MAX_EVIDENCE_PER_REVISION = 16
MAX_TOTAL_EVIDENCE = 32
MAX_ROW_BYTES = 262144
_MEMORY_ID = re.compile(r"mem_([1-9][0-9]{0,17})\Z")
_EVIDENCE_ID = re.compile(r"evd_([1-9][0-9]{0,17})\Z")
_UNKNOWN = {"status": "unknown", "relation": "not_established"}


def _unknown() -> dict:
    return dict(_UNKNOWN)


def _ids(values: Any, pattern: re.Pattern, max_count: int) -> Optional[list[int]]:
    if not isinstance(values, list) or not 1 <= len(values) <= max_count:
        return None
    if any(not isinstance(s, str) or not pattern.fullmatch(s) for s in values):
        return None
    ids = [int(pattern.fullmatch(s)[1]) for s in values]
    return ids if len(set(ids)) == len(ids) else None


def _proof_digest(data: dict) -> str:
    # Keep only a local signature, not a second copy of raw source bodies.
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _project(conn: sqlite3.Connection, grant: Grant, ids: list[int]):
    """Project only caller-supplied, host-owned decisions, at an authorized snapshot.

    Return payload and an internal proof signature; never disclose an unselected
    successor, whether a hidden revision exists, or any completeness claim.
    """
    rows, refs = {}, {}
    total = 0
    for i in ids:
        r = conn.execute(
            "SELECT id, type, scope, project, content, created_at, confirmed_at, "
            "evidence_ids, buckets, superseded_by FROM memories "
            "WHERE id=? AND type='decision' AND source='host' AND source_tool=? "
            "AND status IN ('active','superseded') AND length(CAST(evidence_ids AS BLOB))<=? "
            "AND length(CAST(buckets AS BLOB))<=1024 AND length(CAST(content AS BLOB))<=8000 "
            "AND length(CAST(COALESCE(project,'') AS BLOB))<=1024",
            (i, grant.client_id, MAX_EVIDENCE_PER_REVISION * 26),
        ).fetchone()
        if r is None:
            return _unknown(), None
        try:
            buckets = json.loads(r["buckets"])
            ev_ids = _ids(json.loads(r["evidence_ids"]), _EVIDENCE_ID, MAX_EVIDENCE_PER_REVISION)
            if (not isinstance(buckets, list) or not buckets or
                    not all(isinstance(b, str) and b in grant.buckets for b in buckets) or ev_ids is None):
                return _unknown(), None
        except (ValueError, TypeError):
            return _unknown(), None
        total += len(ev_ids)
        if total > MAX_TOTAL_EVIDENCE:
            return _unknown(), None
        rows[i] = dict(r)
        refs[i] = ev_ids

    # Only exact links between the caller-supplied, already authorized endpoint
    # IDs are considered. Out-of-input successors are deliberately unobservable.
    edges = {i: rows[i]["superseded_by"] for i in ids if rows[i]["superseded_by"] in rows}
    indegree = {i: 0 for i in ids}
    for b in edges.values():
        indegree[b] += 1
    starts = [i for i in ids if indegree[i] == 0]
    if (len(starts) != 1 or any(d > 1 for d in indegree.values()) or
            len({(r["scope"], r["project"]) for r in rows.values()}) != 1):
        return _unknown(), None
    order = []
    cur = starts[0]
    while cur is not None and cur not in order:
        order.append(cur)
        cur = edges.get(cur)
    if cur is not None or len(order) != len(ids):
        return _unknown(), None

    proof = []
    revisions = []
    sources = set()
    for i in order:
        row = rows[i]
        evidence = []
        proof_row = {**row, "superseded_by": edges.get(i)}
        proof.append(_proof_digest(proof_row))
        for ev_id in sorted(refs[i]):
            # Limit materialization of old/unusually large event rows before the
            # shared scoped_evidence resolver. No partial results on limit.
            bounded = conn.execute(
                "SELECT 1 FROM evidence ev JOIN raw_events e ON e.id=ev.event_id "
                "WHERE ev.id=? AND length(CAST(COALESCE(e.content_text,'') AS BLOB))<=? "
                "AND length(CAST(COALESCE(e.window_title,'') AS BLOB))<=? "
                "AND length(CAST(COALESCE(e.metadata_json,'') AS BLOB))<=? "
                "AND length(CAST(COALESCE(ev.locator,'') AS BLOB))<=?",
                (ev_id, MAX_ROW_BYTES, MAX_ROW_BYTES, MAX_ROW_BYTES, MAX_ROW_BYTES),
            ).fetchone()
            if bounded is None:
                return _unknown(), None
            resolved = scoped_evidence(
                ev_id, buckets=list(grant.buckets),
                sources=list(grant.sources) if grant.sources is not None else None,
                event_type=tools.SEARCHABLE_EVENT_TYPES, conn=conn,
            )
            if resolved is None:
                return _unknown(), None
            proof.append(_proof_digest(resolved))
            sources.add(resolved["source"])
            evidence.append({
                "evidence_id": f"evd_{ev_id}",
                "event_id": f"evt_{resolved['event_id']}",
                "source": resolved["source"],
                "occurred_at": resolved["occurred_at"],
            })
        revisions.append({
            "id": f"mem_{i}", "content": row["content"],
            "authority": "user_confirmed" if row["confirmed_at"] else "model_inferred",
            "created_at": row["created_at"], "evidence": evidence,
        })
    return {
        "status": "ok",
        "relation": "explicit_declared_revision_chain" if len(order) > 1 else "explicit_declared_evidence_group",
        "semantic_membership": "not_independently_verified",
        "cross_source": len(sources) > 1,
        "revisions": revisions,
        "content_notice": tools.CONTENT_NOTICE,
    }, proof


def _snapshot(conn, token, client, stamp, ids, expected_grant=None):
    """The proof and authorization use one connection/snapshot; DB identity is pinned."""
    database_authority_stamp(conn, expected=stamp)
    if conn.in_transaction:
        return None, tools.permission_denied(), None
    conn.execute("BEGIN")
    try:
        decision = check_access(token, client, "read", conn=conn)
        if decision.grant is None or (expected_grant is not None and decision.grant != expected_grant):
            return decision, tools.permission_denied(), None
        payload, proof = _project(conn, decision.grant, ids) if ids is not None else (_unknown(), None)
        database_authority_stamp(conn, expected=stamp)
        return decision, payload, proof
    finally:
        conn.rollback()


def get_judgment_lineage(token: Optional[str], memory_ids: Any, *, client: Optional[str] = None) -> dict:
    """Return only a declared evidence group or explicit selected revision chain."""
    try:
        stamp = database_authority_stamp()
        policy = tools._publication_policy_stamp()
        conn = get_conn()
        ids = _ids(memory_ids, _MEMORY_ID, MAX_REVISIONS)
        first, payload, proof = _snapshot(conn, token, client, stamp, ids)
        if first is None:
            return tools.permission_denied()
        if first.grant is None:
            audit.record(client=first.client, tool=TOOL, allowed=False, reason_code=first.reason, scope=first.scope)
            return tools.permission_denied()
        if payload.get("status") == "ok":
            payload = tools._redact_payload(payload)
        # Publication: after redaction, read the exact grant and proof again.
        if get_conn() is not conn:
            return tools.permission_denied()
        latest, fresh, fresh_proof = _snapshot(conn, token, client, stamp, ids, first.grant)
        if latest is None or latest.grant != first.grant or fresh.get("status") == "permission_denied":
            audit.record(client=first.client, tool=TOOL, allowed=False, reason_code="publication_denied",
                         scope=first.scope)
            return tools.permission_denied()
        if proof != fresh_proof:
            payload = _unknown()
        audit.record(client=first.client, tool=TOOL, allowed=True, reason_code=payload["status"],
                     scope=first.scope, result_count=len(payload.get("revisions", [])))
        # Audit is outside the read snapshot. Final identity/authorization/proof
        # check avoids publishing data from a changed scope during that write.
        if get_conn() is not conn:
            return tools.permission_denied()
        final, final_payload, final_proof = _snapshot(conn, token, client, stamp, ids, first.grant)
        if final is None or final.grant != first.grant or final_payload.get("status") == "permission_denied":
            return tools._late_publication_denial(first, TOOL, tools.permission_denied())
        database_authority_stamp(conn, expected=stamp)
        if tools._publication_policy_stamp() != policy:
            return tools._late_publication_denial(first, TOOL, tools.redaction_failed())
        if proof != final_proof:
            return tools._late_publication_denial(first, TOOL, _unknown())
        return payload
    except (DatabasePathConflict, sqlite3.Error, ValueError, TypeError):
        return tools.permission_denied()
