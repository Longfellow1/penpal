"""Scoped, pageable inventory of stored source records; not authorship or a live capture census."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from collections import OrderedDict
from threading import Lock
from time import monotonic

from penpal.mcp import audit, auth, tools, trace_rollup as roll
from penpal.mcp.time_projection_read import ready_lane
from penpal.search.engine import _NOT_ECHO_SQL, _NOT_SUPERSEDED_SQL, _event_stats_utc
from penpal.store import event_time as et
from penpal.store.buckets import BUCKETS
from penpal.store.db import database_authority_stamp, initialized_db_path
from penpal.store.provenance import ROLES, view
from penpal.utils.paths import DatabasePathConflict

TOOL = "list_anchored_trace_records"
VERSION = 1
SCAN_CAP = 128
MAX_LIMIT = 20
EXCERPT_CAP = 600
MAX_CURSORS = 128
CURSOR_TTL = 180.0
MAX_RESPONSE_BYTES = 48_000
_SECRET = secrets.token_bytes(32)
_LOCK = Lock()
_CURSORS = OrderedDict()
INVALID = {"status": "invalid_argument", "message": "Use explicit sources, valid ISO bounds and supported trace filters."}
INVALID_CURSOR = {"status": "invalid_cursor", "message": "Cursor expired, changed or unavailable. Restart with the same filters and no cursor."}
NOT_READY = {"status": "incomplete", "reason_code": "projection_unavailable",
             "message": "No complete page. Ask the local owner to prepare or resume the selected lanes with prepare-time-projection and serve with its manifest."}
INCOMPLETE = {"status": "incomplete", "reason_code": "bounded_read_unavailable",
              "message": "No complete page. Narrow the time/source/session filters or retry."}
SCOPE_NOTICE = ("Stored semantic source observations only; not verified human authorship or typing, "
                "not continuous capture, not a frozen historical snapshot. source_context is a stored row/session selector, not source lineage. Pages are current scoped reads; "
                "records may change between pages. No totals. has_more means unexamined authorized candidates.")


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
        default=lambda x: {"bytes_hex": x.hex()} if isinstance(x, bytes) else None).encode()).hexdigest()


def _cursor_token(state):
    return "trc_" + hmac.new(_SECRET, _digest(state).encode("ascii"), hashlib.sha256).hexdigest()


def _cursor_get(cursor):
    if not isinstance(cursor, str) or re.fullmatch(r"trc_[a-f0-9]{64}", cursor) is None:
        return None
    with _LOCK:
        item = _CURSORS.get(cursor)
        if item is None or monotonic() >= item[0]:
            _CURSORS.pop(cursor, None)
            return None
        _CURSORS.move_to_end(cursor)
        return item[1]


def _cursor_save(state):
    token = _cursor_token(state)
    with _LOCK:
        _CURSORS[token] = (monotonic() + CURSOR_TTL, state)
        _CURSORS.move_to_end(token)
        while len(_CURSORS) > MAX_CURSORS:
            _CURSORS.popitem(last=False)
    return token


def _valid_label(value, maximum):
    return isinstance(value, str) and 0 < len(value) <= maximum and not any(
        0xD800 <= ord(ch) <= 0xDFFF for ch in value)


def _safe_session(value):
    # A stored session may be a path or arbitrary string. Expose only a bounded
    # plain identity; do not leak path-like or redaction-sensitive values.
    return _valid_label(value, 256) and re.fullmatch(r"[A-Za-z0-9_.:-]+", value) is not None


def _inputs(start, end, sources, buckets, roles, length_band, session, limit):
    if not (isinstance(sources, list) and 1 <= len(sources) <= 8
            and all(_valid_label(s, 128) for s in sources)
            and (buckets is None or isinstance(buckets, list) and 1 <= len(buckets) <= len(BUCKETS)
                 and all(isinstance(b, str) and b in BUCKETS for b in buckets))
            and (roles is None or isinstance(roles, list) and 1 <= len(roles) <= len(ROLES) + 1
                 and all(isinstance(r, str) and r in (*ROLES, "unknown") for r in roles))
            and (length_band is None or isinstance(length_band, str) and length_band in ("0", "1–99", "100–999", "1000+"))
            and type(limit) is int and 1 <= limit <= MAX_LIMIT):
        raise ValueError("filters")
    if session is not None and not (
            len(set(sources)) == 1 and isinstance(session, dict) and set(session) == {"source_instance_id", "session_id"}
            and type(session["source_instance_id"]) is int and 0 < session["source_instance_id"] < 10**18
            and _safe_session(session["session_id"])):
        raise ValueError("session")
    if not all(isinstance(b, str) and len(b) <= 64 and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[Tt ]\S+)?", b.strip())
               for b in (start, end)):
        raise ValueError("range")
    since, until = tools._parse_time_range({"start": start, "end": end})
    since, until = _event_stats_utc(since), _event_stats_utc(until)
    if since is None or until is None or since > until:
        raise ValueError("range")
    return since, until, sorted(set(sources)), None if buckets is None else sorted(set(buckets)), (
        None if roles is None else sorted(set(roles))), length_band, session, limit


SELECT = f"""SELECT p.id,p.utc,p.quality,e.id AS raw_id,
    CASE WHEN typeof(e.ts_start)='text' AND length(CAST(e.ts_start AS BLOB))<=512 THEN e.ts_start END AS ts_start,
    CASE WHEN COALESCE(length(CAST(e.metadata_json AS BLOB)),0)<=256000
         THEN CASE WHEN e.source_id IS NOT NULL AND e.session_id IS NOT NULL
              AND {_NOT_ECHO_SQL} AND {_NOT_SUPERSEDED_SQL} THEN 1 ELSE 0 END END AS eligible,
    CASE WHEN length(CAST(e.content_text AS BLOB))<=? THEN e.content_text END AS text,
    length(CAST(e.content_text AS BLOB)) AS bytes,
    CASE WHEN length(CAST(e.provenance_observation_json AS BLOB))<=256 THEN e.provenance_observation_json END AS provenance,
    CASE WHEN typeof(e.source_id)='integer' THEN e.source_id END AS source_id,
    CASE WHEN length(CAST(e.session_id AS BLOB))<=256 THEN e.session_id END AS session_id,
    EXISTS(SELECT 1 FROM sources s WHERE s.id=e.source_id AND s.type=e.source) AS known_instance
    FROM event_time_projection p INDEXED BY idx_event_time_scope_utc
    LEFT JOIN raw_events e ON e.id=p.id AND e.source=p.source AND e.bucket=p.bucket AND e.event_type=p.event_type
    WHERE p.source=? AND p.bucket=? AND p.generation=? AND p.event_type='semantic_event' AND p.utc BETWEEN ? AND ?"""


def _rows(conn, lane, since, until, after, cap):
    sql = SELECT
    args = [roll.BYTE_CAP, *lane, since, until]
    if after is not None:
        sql += " AND (p.utc,p.id)>(?,?)"
        args.extend(after)
    return conn.execute(sql + " ORDER BY p.utc,p.id LIMIT ?", (*args, cap))


def _boundary(conn, lane, since, until, cursor):
    return conn.execute(SELECT + " AND p.utc=? AND p.id=?",
        (roll.BYTE_CAP, *lane, since, until, cursor["utc"], cursor["id"])).fetchone()


class RedactionFailure(Exception):
    """Do not publish a partial record on redaction failure."""


def _redact(value):
    try:
        return tools._redact_text(value)
    except Exception as exc:
        raise RedactionFailure from exc


def _candidate(conn, row, source, bucket, roles, length_band, session):
    """Read only current in-lane raw material; proof stays private."""
    if row["raw_id"] is None or row["eligible"] is None:
        raise ValueError("unknown row")
    utc, quality = et.normalize_time(row["ts_start"])
    if utc != row["utc"] or quality != row["quality"]:
        raise ValueError("time changed")
    proof = _digest(dict(row))
    if not row["eligible"]:
        return None, proof, 0
    observed = view(row["provenance"])
    if observed["observation_channel"] != "source_record":
        return None, proof, 0
    role = observed["source_declared_role"]
    if roles is not None and role not in roles:
        return None, proof, 0
    sid, session_id = row["source_id"], row["session_id"]
    context = None
    # Current source type/row existence is a stored context check, not a proof
    # that historical records belong to the current source incarnation.
    if (row["known_instance"] and type(sid) is int and 0 < sid < 10**18
            and _safe_session(session_id) and _redact(session_id) == session_id):
        context = {"source_instance_id": sid, "session_id": session_id}
    if session is not None:
        if context is None:
            raise ValueError("unknown session context")
        if context != session:
            return None, proof, 0
    text = row["text"]
    if row["bytes"] is not None and (not isinstance(text, str) or row["bytes"] > roll.BYTE_CAP):
        raise ValueError("oversized text")
    text = text or ""
    clean = _redact(text)
    band = tools._stats_group(row, "length", len(clean))
    if length_band is not None and band != length_band:
        return None, proof, len(text)
    # Only the stored event association, never an original path or availability
    # probe. Multiple historical associations do not certify a unique reference.
    refs = [r[0] for r in conn.execute("SELECT id FROM evidence INDEXED BY idx_evidence_event "
                                     "WHERE event_id=? ORDER BY id LIMIT 2", (row["id"],))]
    ref = f"evd_{refs[0]}" if len(refs) == 1 else None
    record = {"id": f"evt_{row['id']}", "source": _redact(source), "bucket": bucket,
              "occurred_at": utc, "time_quality": quality, "observation_channel": "source_record",
              "source_declared_role": role, "author_identity": "unknown", "input_action": "unknown",
              "source_context": context if context is not None else {"status": "unknown"},
              "source_context_basis": "stored_source_row_and_session" if context is not None else "unknown",
              "source_incarnation": "unknown",
              "evidence_id": ref, "evidence_state": "stored_association_original_unverified" if ref else
              "ambiguous_stored_association" if refs else "not_recorded",
              "character_count": len(clean), "length_band": band, "excerpt": clean[:EXCERPT_CAP],
              "excerpt_truncated": len(clean) > EXCERPT_CAP}
    return record, _digest([proof, refs, context]), len(text)


def _scope_digest(conn, grant, token, stamp, policy, lanes, filters):
    # The raw token and source contents are never persisted in the registry.
    g = conn.execute("SELECT created_at,rotated_at FROM access_grants WHERE id=?", (grant.id,)).fetchone()
    if g is None:
        raise ValueError("grant missing")
    return _digest([VERSION, auth.hash_token(token), grant.id, grant.client_id,
                    list(grant.buckets), grant.sources, grant.operations, grant.purpose, grant.expires_at,
                    g["created_at"], g["rotated_at"], str(stamp[0]), stamp[1], list(policy), lanes, filters])


def _read(token, client, grant, stamp, filters, policy, generations, cursor, deadline):
    path = initialized_db_path()
    if path is None:
        return tools.permission_denied(), None, None
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
        conn.execute("BEGIN")
        database_authority_stamp(conn, expected=stamp)
        if auth.check_access(token, client, "read", conn=conn).grant != grant:
            return tools.permission_denied(), None, None
        since, until, sources, buckets, roles, length_band, session, limit = filters
        lanes = [(source, bucket, generations.get((source, bucket)))
                 for source in sorted(set(tools._scope_sources(grant, sources) or []))
                 for bucket in sorted(set(grant.buckets)) if buckets is None or bucket in buckets]
        if any(generation is None or not ready_lane(conn, source, bucket, generation)
               for source, bucket, generation in lanes):
            return dict(NOT_READY), None, None
        binding = _scope_digest(conn, grant, token, stamp, policy, lanes, filters)
        first_lane, after = 0, None
        if cursor is not None:
            if cursor["binding"] != binding or not 0 <= cursor["lane"] < len(lanes):
                return dict(INVALID_CURSOR), None, None
            first_lane = cursor["lane"]
            previous = _boundary(conn, lanes[first_lane], since, until, cursor)
            if previous is None:
                return dict(INVALID_CURSOR), None, None
            _, proof, _ = _candidate(conn, previous, *lanes[first_lane][:2], roles, length_band, session)
            if proof != cursor["proof"]:
                return dict(INVALID_CURSOR), None, None
            after = (cursor["utc"], cursor["id"])
        results, proofs = [], []
        scanned = chars = 0
        state, more = None, False
        for i in range(first_lane, len(lanes)):
            lane = lanes[i]
            for row in _rows(conn, lane, since, until, after if i == first_lane else None, SCAN_CAP-scanned+1):
                if scanned >= SCAN_CAP or len(results) >= limit:
                    more = True
                    break
                record, proof, n = _candidate(conn, row, *lane[:2], roles, length_band, session)
                scanned += 1
                chars += n
                if chars > roll.CHAR_CAP or monotonic() >= deadline:
                    return dict(INCOMPLETE), None, None
                proofs.append([i, proof])
                state = {"binding": binding, "lane": i, "utc": row["utc"], "id": row["id"], "proof": proof}
                if record is not None:
                    results.append(record)
            if more:
                break
        result = {"status": "ok", "coverage": roll.COVERAGE, "results": results,
                  "has_more": more, "scan_complete": not more, "scope_notice": SCOPE_NOTICE,
                  "content_notice": tools.CONTENT_NOTICE}
        if more and state is not None:
            result["next_cursor"] = _cursor_token(state)
            if scanned >= SCAN_CAP and len(results) < limit:
                result["incomplete_reason"] = "authorized_scan_budget"
        else:
            state = None
        if monotonic() >= deadline or len(json.dumps(result, ensure_ascii=False).encode()) > MAX_RESPONSE_BYTES:
            return dict(INCOMPLETE), None, None
        database_authority_stamp(conn, expected=stamp)
        return result, _digest([binding, proofs, more]), state
    except RedactionFailure:
        return tools.redaction_failed(), None, None
    except DatabasePathConflict:
        return tools.permission_denied(), None, None
    except (sqlite3.Error, ValueError, TypeError, UnicodeError):
        return dict(INCOMPLETE), None, None
    finally:
        conn.close()


def list_records(token, start, end, sources, buckets=None, roles=None, length_band=None, session=None,
                 limit=10, cursor=None, *, client=None, projection_generations=None):
    try:
        stamp = database_authority_stamp()
        decision, denied = tools._gate(token, client, TOOL)
        if denied is not None:
            return denied
        try:
            filters = _inputs(start, end, sources, buckets, roles, length_band, session, limit)
        except (TypeError, ValueError, OverflowError):
            return dict(INVALID)
        cursor_state = _cursor_get(cursor) if cursor is not None else None
        if cursor is not None and cursor_state is None:
            return dict(INVALID_CURSOR)
        if projection_generations is None:
            return dict(NOT_READY)
        policy = tools._publication_policy_stamp()
        deadline = monotonic() + roll.SECONDS
        args = (token, client, decision.grant, stamp, filters, policy, projection_generations, cursor_state, deadline)
        first, proof, state = _read(*args)
        database_authority_stamp(expected=stamp)
        current = auth.check_access(token, client, "read")
        if current.grant != decision.grant:
            first = tools.permission_denied()
        if first["status"] == "ok" and tools._publication_policy_stamp() != policy:
            first = tools.redaction_failed()
        audit.record(client=current.client, tool=TOOL, allowed=first["status"] != "permission_denied",
                     reason_code=first["status"], scope=current.scope)
        result, second_proof, second_state = _read(*args) if first["status"] == "ok" else (first, proof, state)
        if (first, proof, state) != (result, second_proof, second_state) and result["status"] != "permission_denied":
            result = dict(INCOMPLETE)
        database_authority_stamp(expected=stamp)
        current = auth.check_access(token, client, "read")
        database_authority_stamp(expected=stamp)
        if current.grant != decision.grant:
            result = tools.permission_denied()
        elif first["status"] == "ok" and tools._publication_policy_stamp() != policy:
            result = tools.redaction_failed()
        if result != first:
            return tools._late_publication_denial(decision, TOOL, result)
        if result["status"] == "ok" and second_state is not None:
            _cursor_save(second_state)
        return result
    except (sqlite3.Error, DatabasePathConflict):
        return tools.permission_denied()
