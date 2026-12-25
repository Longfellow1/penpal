"""Opt-in, bounded rollup of anchored stored semantic records, not user authorship."""
from __future__ import annotations

import re
import sqlite3
from time import monotonic

from penpal.mcp import audit, tools
from penpal.mcp.auth import check_access
from penpal.search.engine import _NOT_ECHO_SQL, _NOT_SUPERSEDED_SQL, _event_stats_utc
from penpal.store.db import database_authority_stamp, initialized_db_path
from penpal.store.provenance import ROLES, view
from penpal.utils.paths import DatabasePathConflict

TOOL = "get_anchored_trace_rollup"
ROW_CAP = 2_000
CHAR_CAP = 1_000_000
BYTE_CAP = 256_000
SECONDS = 2.0
COVERAGE = "anchored_searchable_semantic_source_records_with_observed_provenance_only"


def incomplete():
    return {"status": "incomplete", "message": "No totals; select a smaller authorized source set or retry."}


def _read(token, client, grant, stamp, sources, since, until, roles, deadline):
    path = initialized_db_path()
    if path is None:
        return tools.permission_denied()
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
        conn.execute("BEGIN")
        database_authority_stamp(conn, expected=stamp)
        if check_access(token, client, "read", conn=conn).grant != grant:
            return tools.permission_denied()
        cells = {}
        scanned = chars_scanned = 0
        for source in sorted(set(tools._scope_sources(grant, sources) or [])):
            for bucket in sorted(set(grant.buckets)):
                rows = conn.execute(
                    "SELECT e.ts_start, CASE WHEN length(CAST(e.content_text AS BLOB)) <= ? "
                    "THEN e.content_text END AS text, "
                    "length(CAST(e.content_text AS BLOB)) AS bytes, "
                    "CASE WHEN length(CAST(e.provenance_observation_json AS BLOB)) <= 256 "
                    "THEN e.provenance_observation_json END AS provenance "
                    "FROM raw_events e INDEXED BY idx_raw_events_context_scope "
                    "WHERE source=? AND bucket=? AND event_type='semantic_event' "
                    "AND source_id IS NOT NULL AND session_id IS NOT NULL "
                    f"AND {_NOT_ECHO_SQL} AND {_NOT_SUPERSEDED_SQL} LIMIT ?",
                    (BYTE_CAP, source, bucket, ROW_CAP - scanned + 1),
                )
                for row in rows:
                    scanned += 1
                    if scanned > ROW_CAP or monotonic() >= deadline:
                        return incomplete()
                    ts = _event_stats_utc(row["ts_start"]) if isinstance(row["ts_start"], str) else None
                    if ts is None:
                        return incomplete()
                    if not since <= ts <= until:
                        continue
                    proof = view(row["provenance"])
                    if proof["observation_channel"] != "source_record":
                        continue
                    role = proof["source_declared_role"]
                    if roles is not None and role not in roles:
                        continue
                    text = row["text"]
                    if row["bytes"] is not None and (not isinstance(text, str) or row["bytes"] > BYTE_CAP):
                        return incomplete()
                    text = text or ""
                    chars_scanned += len(text)
                    if chars_scanned > CHAR_CAP:
                        return incomplete()
                    try:
                        chars = len(tools._redact_text(text))
                        key = (tools._redact_text(source), role, ts[:10], tools._stats_group(row, "length", chars))
                    except Exception:
                        return tools.redaction_failed()
                    count, total = cells.get(key, (0, 0))
                    cells[key] = (count + 1, total + chars)
        if monotonic() >= deadline:
            return incomplete()
        return {"status": "ok", "coverage": COVERAGE, "author_identity": "unknown",
                "input_action": "unknown",
                "count": sum(v[0] for v in cells.values()),
                "character_count": sum(v[1] for v in cells.values()),
                "groups": [{"source": k[0], "source_declared_role": k[1], "utc_day": k[2],
                            "length": k[3], "count": v[0], "character_count": v[1]}
                           for k, v in sorted(cells.items())]}
    except sqlite3.Error:
        return incomplete()
    finally:
        conn.close()


def get_rollup(token, start, end, sources, roles=None, *, client=None, projection_generations=None):
    try:
        stamp = database_authority_stamp()
        decision, denied = tools._gate(token, client, TOOL)
        if denied is not None:
            return denied
        if not (isinstance(sources, list) and 1 <= len(sources) <= 8
                and all(isinstance(s, str) and 0 < len(s) <= 200 for s in sources)):
            return {"status": "invalid_argument", "message": "Provide 1–8 explicit source names."}
        if roles is not None and not (isinstance(roles, list) and len(roles) <= len(ROLES) + 1
                                      and all(isinstance(r, str) and r in (*ROLES, "unknown") for r in roles)):
            return {"status": "invalid_argument", "message": "Invalid source-declared role filter."}
        if not all(isinstance(b, str) and len(b) <= 64
                   and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[Tt ]\S+)?", b.strip())
                   for b in (start, end)):
            return tools._EVENT_STATS_RANGE
        try:
            since, until = tools._parse_time_range({"start": start, "end": end})
            since, until = _event_stats_utc(since), _event_stats_utc(until)
        except (TypeError, ValueError, OverflowError):
            return tools._EVENT_STATS_RANGE
        if since is None or until is None or since > until:
            return tools._EVENT_STATS_RANGE
        policy = tools._publication_policy_stamp()
        deadline = monotonic() + SECONDS
        args = (token, client, decision.grant, stamp, sources, since, until, roles, deadline)
        reader = _read
        if projection_generations is not None:
            from penpal.mcp.time_projection_read import ProjectionRead

            reader = ProjectionRead(projection_generations)
        first = reader(*args)
        database_authority_stamp(expected=stamp)
        current = check_access(token, client, "read")
        if current.grant != decision.grant:
            first = tools.permission_denied()
        if first["status"] == "ok" and tools._publication_policy_stamp() != policy:
            first = tools.redaction_failed()
        audit.record(client=current.client, tool=TOOL, allowed=first["status"] != "permission_denied",
                     reason_code=first["status"], scope=current.scope)
        # Re-evaluate the whole bounded visible aggregate after tentative audit, in
        # a fresh snapshot. A global change counter could leak unrelated writes.
        result = reader(*args) if first["status"] == "ok" else first
        if first != result and result["status"] != "permission_denied":
            result = incomplete()
        database_authority_stamp(expected=stamp)
        current = check_access(token, client, "read")
        database_authority_stamp(expected=stamp)
        if current.grant != decision.grant:
            result = tools.permission_denied()
        elif first["status"] == "ok" and tools._publication_policy_stamp() != policy:
            result = tools.redaction_failed()
        if result != first:
            return tools._late_publication_denial(decision, TOOL, result)
        return result
    except (sqlite3.Error, DatabasePathConflict):
        return tools.permission_denied()
