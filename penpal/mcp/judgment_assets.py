"""Opt-in host-declared assets. Anchor validation is not semantic endorsement."""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from itertools import product

from penpal.mcp import audit, tools
from penpal.mcp.auth import AccessDecision, check_access
from penpal.search.engine import parse_time_bound, scoped_evidence
from penpal.store.db import database_authority_stamp, get_conn
from penpal.utils.paths import DatabasePathConflict

CREATE = "create_judgment_asset"
LIST = "list_judgment_assets"
MAX_PAGE = 10
MAX_LANES = 128
MAX_ROW_BYTES = 262_144
MAX_RESPONSE_BYTES = 96_000
UNAVAILABLE = {"status": "unavailable"}
INVALID = {"status": "invalid_argument"}
NOT_FOUND = {"status": "not_found"}


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, sort_keys=True,
                                     separators=(",", ":")).encode("ascii")).hexdigest()


def _authorize(conn, token, client, *, write=False):
    decision = check_access(token, client, "read", conn=conn)
    if write and decision.grant is not None:
        other = check_access(token, client, "write", conn=conn)
        if other.grant != decision.grant:
            return AccessDecision(None, other.reason, other.client, other.scope)
    return decision


def _scoped(conn, grant, evidence_id):
    # Bound the real row before the common resolver materializes it.
    columns = ("e.content_text", "e.window_title", "e.app_name", "e.metadata_json",
               "e.source", "e.external_id", "e.ts_start", "e.ts_end", "ev.locator", "ev.content_hash")
    bounds = "(" + " + ".join(f"length(CAST(COALESCE({c},'') AS BLOB))" for c in columns) + ")<=?"
    if not grant.buckets or grant.sources == ():
        return None
    types = tools.JUDGMENT_EVIDENCE_TYPES
    clauses = ["e.event_type IN (%s)" % ",".join("?" * len(types)),
               "e.bucket IN (%s)" % ",".join("?" * len(grant.buckets))]
    params = [*types, *grant.buckets]
    if grant.sources is not None:
        clauses.append("e.source IN (%s)" % ",".join("?" * len(grant.sources)))
        params.extend(grant.sources)
    # CASE is lazy: never compute raw BLOB length for an unauthorized event.
    row = conn.execute(
        "SELECT 1 FROM evidence ev JOIN raw_events e ON e.id=ev.event_id WHERE ev.id=? AND CASE WHEN "
        + " AND ".join(clauses) + " THEN " + bounds + " ELSE 0 END",
        (evidence_id, *params, MAX_ROW_BYTES),
    ).fetchone()
    if row is None:
        return None
    return scoped_evidence(evidence_id, buckets=list(grant.buckets),
                           sources=list(grant.sources) if grant.sources is not None else None,
                           event_type=tools.JUDGMENT_EVIDENCE_TYPES, conn=conn)


def _visible(row):
    return tools._redact_text((row["excerpt_text"] or "")[:tools.FULL_TEXT_CHARS])


def _args(evidence_id, kind, payload, projection, start, end, quote):
    return (isinstance(evidence_id, str) and re.fullmatch(r"evd_[1-9][0-9]{0,17}", evidence_id)
            and isinstance(kind, str) and kind in tools.JUDGMENT_TYPES
            and isinstance(payload, str) and 0 < len(payload) <= tools.JUDGMENT_PAYLOAD_MAX
            and payload.strip() and isinstance(projection, str) and re.fullmatch(r"[a-f0-9]{64}", projection)
            and type(start) is int and type(end) is int and 0 <= start < end <= tools.FULL_TEXT_CHARS * 16
            and end - start <= tools.JUDGMENT_QUOTE_MAX and isinstance(quote, str) and quote.strip()
            and len(quote) == end - start and not any(0xD800 <= ord(ch) <= 0xDFFF for ch in payload + quote))


def _grant_binding(conn, grant):
    row = conn.execute("SELECT created_at,rotated_at FROM access_grants WHERE id=?", (grant.id,)).fetchone()
    if row is None:
        raise ValueError("grant disappeared")
    return _digest([grant.id, grant.client_id, row["created_at"], row["rotated_at"],
                    sorted(set(grant.buckets)), None if grant.sources is None else sorted(set(grant.sources)),
                    sorted(set(grant.operations)), grant.purpose, grant.expires_at])


def _material(grant, binding, kind, payload, row, projection, start, end):
    return [grant.client_id, grant.id, binding, kind, payload, row["evidence_id"], row["event_id"],
            tools.JUDGMENT_PROJECTION, projection, start, end]


def _stored(row):
    return [row[k] for k in ("owner_host", "grant_id", "grant_binding", "declared_kind", "declared_payload", "evidence_id",
                             "event_id", "projection_version", "projection_sha256", "span_start", "span_end")]


def _create_in_tx(conn, grant, args):
    evidence, kind, payload, projection, start, end, quote = args
    row = _scoped(conn, grant, int(evidence[4:]))
    if row is None:
        return dict(NOT_FOUND), None, None
    proof = _digest(row)
    visible = _visible(row)
    clean = tools._redact_text(payload.strip())
    if not clean.strip() or len(clean) > tools.JUDGMENT_PAYLOAD_MAX:
        return dict(INVALID), proof, None
    if tools._judgment_projection_hash(row, visible) != projection:
        return {"status": "stale"}, proof, None
    if end > len(visible) or visible[start:end] != quote:
        return {"status": "invalid_anchor"}, proof, None
    material = _material(grant, _grant_binding(conn, grant), kind, clean, row, projection, start, end)
    digest = _digest(material)
    old = conn.execute("SELECT * FROM judgment_assets WHERE owner_host=? AND material_digest=? AND scope_invalidated=0",
                       (grant.client_id, digest)).fetchone()
    if old is not None:
        if _stored(old) != material or old["anchor_bucket"] != row["bucket"] or old["anchor_source"] != row["source"]:
            return dict(UNAVAILABLE), proof, None
        ident = old["id"]
    else:
        ident = "jud_" + uuid.uuid4().hex
        conn.execute("""INSERT INTO judgment_assets(id,owner_host,grant_id,grant_binding,declared_kind,declared_payload,
            evidence_id,event_id,projection_version,projection_sha256,span_start,span_end,
            anchor_bucket,anchor_source,created_at,material_digest) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                     (ident, *material, row["bucket"], row["source"],
                      datetime.now(timezone.utc).isoformat(), digest))
    saved = conn.execute("SELECT * FROM judgment_assets WHERE id=?", (ident,)).fetchone()
    return {"status": "ok", "id": ident, "deduplicated": old is not None,
            "review_state": "unreviewed", "assertion_status": "unverified_host_interpretation",
            "author": "unknown", "input_modality": "unknown"}, proof, _digest(dict(saved))


def _create_proof(conn, grant, evidence, ident):
    row = _scoped(conn, grant, int(evidence[4:]))
    if row is None:
        return None, None
    saved = conn.execute("SELECT * FROM judgment_assets WHERE id=? AND owner_host=? AND grant_binding=? AND scope_invalidated=0",
                         (ident, grant.client_id, _grant_binding(conn, grant))).fetchone() if ident is not None else None
    return _digest(row), _digest(dict(saved)) if saved is not None else None


def _snapshot(conn, stamp, token, client, action, *, write=False):
    database_authority_stamp(conn, expected=stamp)
    if conn.in_transaction:
        raise ValueError("busy transaction")
    conn.execute("BEGIN")
    try:
        decision = _authorize(conn, token, client, write=write)
        proof = action(decision.grant) if decision.grant is not None else None
        database_authority_stamp(conn, expected=stamp)
        return decision, proof
    finally:
        conn.rollback()


def _audit(decision, tool, result):
    audit.record(client=decision.client, tool=tool, allowed=decision.grant is not None,
                 reason_code=result["status"] if decision.grant is not None else decision.reason,
                 scope=decision.scope, result_count=(1 if tool == CREATE else len(result.get("assets", [])))
                 if result["status"] == "ok" else None)


def create_judgment_asset(token, evidence_id, kind, declared_payload, projection_sha256,
                          start, end, quote, *, client=None):
    """Explicit one-anchor unreviewed save; commit once, never trust a past draft."""
    try:
        stamp = database_authority_stamp()
        policy = tools._publication_policy_stamp()
        conn = get_conn()
        database_authority_stamp(conn, expected=stamp)
        if conn.in_transaction:
            return dict(UNAVAILABLE)
        args = (evidence_id, kind, declared_payload, projection_sha256, start, end, quote)
        valid = _args(*args)
        conn.execute("BEGIN IMMEDIATE")
        try:
            decision = _authorize(conn, token, client, write=True)
            if decision.grant is None:
                result, proof, saved = tools.permission_denied(), None, None
            elif not valid:
                result, proof, saved = dict(INVALID), None, None
            else:
                result, proof, saved = _create_in_tx(conn, decision.grant, args)
            if (_authorize(conn, token, client, write=True).grant != decision.grant
                    or tools._publication_policy_stamp() != policy):
                conn.rollback()
                return tools.permission_denied()
            database_authority_stamp(conn, expected=stamp)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        _audit(decision, CREATE, result)
        if decision.grant is None:
            return result
        if get_conn() is not conn:
            return tools.permission_denied()
        latest, checked = _snapshot(conn, stamp, token, client,
            lambda g: _create_proof(conn, g, evidence_id, result.get("id")) if valid else (None, None), write=True)
        if latest.grant != decision.grant:
            return tools._late_publication_denial(decision, CREATE, tools.permission_denied())
        if checked != (proof, saved) or tools._publication_policy_stamp() != policy:
            return tools._late_publication_denial(decision, CREATE, dict(UNAVAILABLE))
        database_authority_stamp(conn, expected=stamp)
        return result
    except DatabasePathConflict:
        return tools.permission_denied()
    except Exception:
        return dict(UNAVAILABLE)


def _range(start, end):
    now = datetime.now(timezone.utc)
    if any(v is not None and (not isinstance(v, str) or len(v) > 64) for v in (start, end)):
        raise ValueError("range")
    hi = parse_time_bound(end, end_of_day=True) if end is not None else now.isoformat()
    lo = parse_time_bound(start) if start is not None else (datetime.fromisoformat(hi) - timedelta(days=30)).isoformat()
    if not lo or not hi or not timedelta(0) <= datetime.fromisoformat(hi) - datetime.fromisoformat(lo) <= timedelta(days=366):
        raise ValueError("range")
    return lo, hi


def _list_project(conn, grant, kind, lo, hi, limit):
    buckets = sorted(set(grant.buckets))
    sources = [None] if grant.sources is None else sorted(set(grant.sources))
    kinds = [kind] if kind is not None else list(tools.JUDGMENT_TYPES)
    if len(buckets) * len(sources) * len(kinds) > MAX_LANES:
        return dict(INVALID), None
    selected = []
    binding = _grant_binding(conn, grant)
    for bucket, source, k in product(buckets, sources, kinds):
        index = "idx_judgment_assets_bucket" if source is None else "idx_judgment_assets_scope"
        where = "owner_host=? AND grant_binding=? AND scope_invalidated=0 AND anchor_bucket=? AND declared_kind=? AND created_at BETWEEN ? AND ?"
        params = [grant.client_id, binding, bucket, k, lo, hi]
        if source is not None:
            where += " AND anchor_source=?"
            params.append(source)
        # Each equality-prefix lane returns at most limit+1 visible candidates.
        selected.extend(conn.execute(f"""SELECT id,created_at FROM judgment_assets INDEXED BY {index}
            WHERE {where} ORDER BY created_at DESC,id DESC LIMIT ?""", (*params, limit + 1)).fetchall())
    selected.sort(key=lambda row: (row["created_at"], row["id"]), reverse=True)
    assets, proofs = [], []
    for item in selected[:limit + 1]:
        a = conn.execute("SELECT * FROM judgment_assets WHERE id=? AND owner_host=? AND grant_binding=? AND scope_invalidated=0 "
                         "AND length(CAST(declared_payload AS BLOB))<=4000",
                         (item["id"], grant.client_id, binding)).fetchone()
        if a is None:
            return dict(UNAVAILABLE), None
        row = _scoped(conn, grant, a["evidence_id"])
        if (row is None or row["event_id"] != a["event_id"] or row["bucket"] != a["anchor_bucket"]
                or row["source"] != a["anchor_source"]):
            return dict(UNAVAILABLE), None
        visible = _visible(row)
        current = (a["projection_version"] == tools.JUDGMENT_PROJECTION
                   and a["projection_sha256"] == tools._judgment_projection_hash(row, visible)
                   and 0 <= a["span_start"] < a["span_end"] <= len(visible))
        clean = tools._redact_text(a["declared_payload"])
        if len(clean) > tools.JUDGMENT_PAYLOAD_MAX:
            return dict(UNAVAILABLE), None
        asset = {"id": a["id"], "kind": a["declared_kind"], "declared_payload": clean,
                 "review_state": "unreviewed", "assertion_status": "unverified_host_interpretation",
                 "author": "unknown", "input_modality": "unknown", "created_at": a["created_at"],
                 "anchor": {"evidence_id": f"evd_{row['evidence_id']}", "event_id": f"evt_{row['event_id']}",
                            "source": row["source"], "occurred_at": row["occurred_at"],
                            "status": "verified_projection_span" if current else "stale"}}
        if current:
            asset["anchor"].update(start=a["span_start"], end=a["span_end"],
                                   quote=visible[a["span_start"]:a["span_end"]],
                                   projection_sha256=a["projection_sha256"], projection_version=a["projection_version"])
        if len(assets) < limit:
            assets.append(asset)
        proofs.append(_digest([dict(a), row]))
    result = {"status": "ok", "assets": assets, "has_more": len(selected) > limit,
              "content_notice": tools.CONTENT_NOTICE}
    if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > MAX_RESPONSE_BYTES:
        return dict(UNAVAILABLE), None
    return result, (proofs, len(selected) > limit)


def list_judgment_assets(token, kind=None, start=None, end=None, limit=10, *, client=None):
    try:
        stamp = database_authority_stamp()
        policy = tools._publication_policy_stamp()
        conn = get_conn()
        valid = (kind is None or isinstance(kind, str) and kind in tools.JUDGMENT_TYPES) and type(limit) is int and 1 <= limit <= MAX_PAGE
        try:
            lo, hi = _range(start, end)
        except (ValueError, TypeError, OverflowError):
            valid = False
            lo = hi = ""
        action = lambda g: _list_project(conn, g, kind, lo, hi, limit) if valid else (dict(INVALID), None)
        first, checked = _snapshot(conn, stamp, token, client, action)
        if first.grant is None:
            result = tools.permission_denied()
        else:
            result, proof = checked
        _audit(first, LIST, result)
        if first.grant is None:
            return result
        if get_conn() is not conn:
            return tools.permission_denied()
        final, fresh = _snapshot(conn, stamp, token, client, action)
        if final.grant != first.grant:
            return tools._late_publication_denial(first, LIST, tools.permission_denied())
        if fresh != checked or tools._publication_policy_stamp() != policy:
            return tools._late_publication_denial(first, LIST, dict(UNAVAILABLE))
        database_authority_stamp(conn, expected=stamp)
        return result
    except DatabasePathConflict:
        return tools.permission_denied()
    except Exception:
        return dict(UNAVAILABLE)
