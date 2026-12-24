"""Opt-in host-declared assets. Anchor validation is not semantic endorsement."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import threading
import uuid
from collections import OrderedDict
from time import monotonic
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
MAX_SCAN = 64
MAX_CURSORS = 128
CURSOR_TTL_SECONDS = 600
_CURSOR_SECRET = secrets.token_bytes(32)
_CURSORS = OrderedDict()
_CURSOR_LOCK = threading.Lock()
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


def _load_asset(conn, grant, binding, ident):
    a = conn.execute("SELECT * FROM judgment_assets WHERE id=? AND owner_host=? AND grant_binding=? AND scope_invalidated=0 "
                     "AND length(CAST(declared_payload AS BLOB))<=4000",
                     (ident, grant.client_id, binding)).fetchone()
    if a is None:
        raise ValueError("asset unavailable")
    row = _scoped(conn, grant, a["evidence_id"])
    if (row is None or row["event_id"] != a["event_id"] or row["bucket"] != a["anchor_bucket"]
            or row["source"] != a["anchor_source"]):
        raise ValueError("asset unavailable")
    visible = _visible(row)
    current = (a["projection_version"] == tools.JUDGMENT_PROJECTION
               and a["projection_sha256"] == tools._judgment_projection_hash(row, visible)
               and 0 <= a["span_start"] < a["span_end"] <= len(visible))
    clean = tools._redact_text(a["declared_payload"])
    if len(clean) > tools.JUDGMENT_PAYLOAD_MAX:
        raise ValueError("asset unavailable")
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
    return asset, _digest([dict(a), row]), row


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
        asset, proof, _ = _load_asset(conn, grant, binding, item["id"])
        if len(assets) < limit:
            assets.append(asset)
        proofs.append(proof)
    result = {"status": "ok", "assets": assets, "has_more": len(selected) > limit,
              "content_notice": tools.CONTENT_NOTICE}
    if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > MAX_RESPONSE_BYTES:
        return dict(UNAVAILABLE), None
    return result, (proofs, len(selected) > limit)


def _cursor_get(token):
    if not isinstance(token, str) or not re.fullmatch(r"cur_[0-9a-f]{64}", token):
        return None
    with _CURSOR_LOCK:
        item = _CURSORS.get(token)
        if item is None or monotonic() >= item[0]:
            _CURSORS.pop(token, None)
            return None
        _CURSORS.move_to_end(token)
        return item[1]


def _cursor_token(state):
    # Opaque, process-local token; does not expose unmatched candidate IDs.
    return "cur_" + hmac.new(_CURSOR_SECRET, _digest(state).encode("ascii"), hashlib.sha256).hexdigest()


def _cursor_save(state):
    token = _cursor_token(state)
    with _CURSOR_LOCK:
        _CURSORS[token] = (monotonic() + CURSOR_TTL_SECONDS, state)
        _CURSORS.move_to_end(token)
        while len(_CURSORS) > MAX_CURSORS:
            _CURSORS.popitem(last=False)
    return token


def _inputs(keywords, anchor_source, anchor_session):
    if keywords is not None and (not isinstance(keywords, list) or len(keywords) > 6 or
            any(not isinstance(k, str) or not k.strip() or len(k) > 64
                or any(0xD800 <= ord(ch) <= 0xDFFF for ch in k) for k in keywords)):
        raise ValueError("keywords")
    terms = sorted(set(k.strip().casefold() for k in (keywords or [])))
    if anchor_source is not None and (not isinstance(anchor_source, str)
                                     or not 0 < len(anchor_source) <= 128):
        raise ValueError("source")
    if anchor_session is not None and (
            anchor_source is None or not isinstance(anchor_session, dict)
            or set(anchor_session) != {"source_instance_id", "session_id"}
            or type(anchor_session["source_instance_id"]) is not int
            or not 0 < anchor_session["source_instance_id"] < 10**18
            or not isinstance(anchor_session["session_id"], str)
            or not 0 < len(anchor_session["session_id"]) <= 256
            or any(0xD800 <= ord(ch) <= 0xDFFF for ch in anchor_session["session_id"])):
        raise ValueError("session")
    return terms, anchor_source, anchor_session


def _source_context(conn, row):
    ident, session = row.get("source_id"), row.get("session_id")
    if (type(ident) is not int or ident <= 0 or not isinstance(session, str)
            or not 0 < len(session) <= 256 or tools._redact_text(session) != session
            or not conn.execute("SELECT 1 FROM sources WHERE id=? AND type=?", (ident, row["source"])).fetchone()):
        return None
    return {"source_instance_id": ident, "session_id": session}


def _query_project(conn, grant, kind, lo, hi, limit, terms, source, session, cursor_state, scope_stamp, policy):
    binding = _grant_binding(conn, grant)
    filter_digest = _digest([kind, lo, hi, limit, terms, source, session])
    if cursor_state is not None:
        if (cursor_state["binding"] != binding or cursor_state["scope_stamp"] != scope_stamp
                or cursor_state["policy"] != list(policy) or cursor_state["filter"] != filter_digest):
            return {"status": "invalid_cursor"}, None, None
        try:
            _, previous_proof, previous_raw = _load_asset(conn, grant, binding, cursor_state["id"])
            previous_proof = _digest([previous_proof, _source_context(conn, previous_raw)])
        except ValueError:
            return {"status": "invalid_cursor"}, None, None
        if previous_proof != cursor_state["proof"]:
            return {"status": "invalid_cursor"}, None, None
    buckets = sorted(set(grant.buckets))
    if source is not None:
        sources = [source] if grant.sources is None or source in grant.sources else []
    else:
        sources = [None] if grant.sources is None else sorted(set(grant.sources))
    kinds = [kind] if kind is not None else list(tools.JUDGMENT_TYPES)
    if len(buckets) * len(sources) * len(kinds) > MAX_LANES:
        return dict(INVALID), None, None
    selected = []
    for bucket, lane_source, k in product(buckets, sources, kinds):
        index = "idx_judgment_assets_bucket" if lane_source is None else "idx_judgment_assets_scope"
        where = "owner_host=? AND grant_binding=? AND scope_invalidated=0 AND anchor_bucket=? AND declared_kind=? AND created_at BETWEEN ? AND ?"
        params = [grant.client_id, binding, bucket, k, lo, hi]
        if lane_source is not None:
            where += " AND anchor_source=?"
            params.append(lane_source)
        if cursor_state is not None:
            where += " AND (created_at,id)<(?,?)"
            params.extend([cursor_state["created_at"], cursor_state["id"]])
        # Bounded equality-prefix lanes; never scan denied grant/bucket/source lanes.
        selected.extend(conn.execute(f"""SELECT id,created_at FROM judgment_assets INDEXED BY {index}
            WHERE {where} ORDER BY created_at DESC,id DESC LIMIT ?""", (*params, MAX_SCAN + 1)).fetchall())
    selected.sort(key=lambda row: (row["created_at"], row["id"]), reverse=True)
    assets, proofs, state = [], [], None
    for item in selected[:MAX_SCAN]:
        asset, proof, raw = _load_asset(conn, grant, binding, item["id"])
        context = _source_context(conn, raw)
        proof = _digest([proof, context])
        proofs.append(proof)
        if (session is None or context == session) and all(term in asset["declared_payload"].casefold() for term in terms):
            asset["match_basis"] = "host_declared_payload_literal" if terms else "explicit_filters"
            asset["anchor"]["source_context"] = context if context is not None else {"status": "unknown"}
            assets.append(asset)
        state = {"binding": binding, "scope_stamp": scope_stamp, "policy": list(policy), "filter": filter_digest,
                 "lo": lo, "hi": hi, "id": item["id"], "created_at": item["created_at"], "proof": proof}
        if len(assets) >= limit:
            break
    # has_more means unexamined authorized candidates, not confirmed matching assets.
    more = len(proofs) < len(selected)
    result = {"status": "ok", "assets": assets, "has_more": more, "scan_complete": not more,
              "content_notice": tools.CONTENT_NOTICE,
              "scope_notice": "Saved host declarations only; an empty/incomplete typed page does not mean raw history is absent."}
    if more and state is not None:
        result["next_cursor"] = _cursor_token(state)
        if len(proofs) >= MAX_SCAN and len(assets) < limit:
            result["incomplete_reason"] = "authorized_scan_budget"
    else:
        state = None
    if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > MAX_RESPONSE_BYTES:
        return dict(UNAVAILABLE), None, None
    return result, (proofs, more), state


def list_judgment_assets(token, kind=None, start=None, end=None, limit=10, *,
                         keywords=None, anchor_source=None, anchor_session=None, cursor=None, client=None):
    try:
        stamp = database_authority_stamp()
        policy = tools._publication_policy_stamp()
        conn = get_conn()
        valid = (kind is None or isinstance(kind, str) and kind in tools.JUDGMENT_TYPES) and type(limit) is int and 1 <= limit <= MAX_PAGE
        query_mode = any(x is not None for x in (keywords, anchor_source, anchor_session, cursor))
        cursor_state = _cursor_get(cursor) if cursor is not None else None
        invalid_cursor = cursor is not None and cursor_state is None
        try:
            terms, source, session = _inputs(keywords, anchor_source, anchor_session)
            if any(v is not None and (not isinstance(v, str) or len(v) > 64) for v in (start, end)):
                raise ValueError("range")
            if cursor_state is not None:
                lo, hi = cursor_state["lo"], cursor_state["hi"]
                if ((start is not None and parse_time_bound(start) != lo)
                        or (end is not None and parse_time_bound(end, end_of_day=True) != hi)):
                    invalid_cursor = True
            else:
                lo, hi = _range(start, end)
        except (ValueError, TypeError, OverflowError):
            valid = False
            lo = hi = ""
            terms, source, session = [], None, None
        scope_stamp = _digest([str(stamp[0]), list(stamp[1])])

        def action(g):
            if not valid:
                return dict(INVALID), None, None
            if invalid_cursor:
                return {"status": "invalid_cursor"}, None, None
            if query_mode:
                return _query_project(conn, g, kind, lo, hi, limit, terms, source, session, cursor_state, scope_stamp, policy)
            payload, proof = _list_project(conn, g, kind, lo, hi, limit)
            return payload, proof, None
        first, checked = _snapshot(conn, stamp, token, client, action)
        if first.grant is None:
            result = tools.permission_denied()
        else:
            result, proof, next_state = checked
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
        if next_state is not None:
            _cursor_save(next_state)
        return result
    except DatabasePathConflict:
        return tools.permission_denied()
    except Exception:
        return dict(UNAVAILABLE)
