"""Dormant canonical event-time materialization, local administrative only.

Raw rows are never updated. The existing rollup/search paths do not consume
this projection. Trusted admin callers own a short BEGIN IMMEDIATE transaction
for each operation; no commits or historical migration scan occur here.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timezone
from time import monotonic

from penpal.store.buckets import normalize_bucket
from penpal.store.db import database_authority_stamp

NORMALIZER_VERSION = 1
BATCH = 128
BATCH_SECONDS = 0.1
MAX_TIMESTAMP_BYTES = 512
MAX_EVENT_TYPE_BYTES = 128


def normalize_time(value: object) -> tuple[str | None, str]:
    """UTC microseconds and parse provenance, not attested real-world time."""
    if type(value) is not str:
        return None, "invalid"
    try:
        if len(value.encode("utf-8")) > MAX_TIMESTAMP_BYTES:
            return None, "unknown"
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        assumed = parsed.tzinfo is None or parsed.utcoffset() is None
        if assumed:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds"), ("assumed_utc" if assumed else "explicit_offset")
    except (ValueError, OverflowError, UnicodeError):
        return None, "invalid"


def _authority(conn: sqlite3.Connection) -> str:
    path, identity = database_authority_stamp(conn)
    return hashlib.sha256(json.dumps([str(path), list(identity)], separators=(",", ":")).encode()).hexdigest()


def _scope_args(source: str, bucket: str) -> tuple[str, str]:
    if not isinstance(source, str) or not source.strip() or len(source.encode("utf-8")) > 128:
        raise ValueError("invalid source")
    return source, normalize_bucket(bucket)


def _require_tx(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        raise ValueError("caller-owned write transaction required")


def begin_scope(conn: sqlite3.Connection, source: str, bucket: str) -> str:
    """Start a fresh generation in O(1) metadata work, no backfill or old-row deletion."""
    _require_tx(conn)
    source, bucket = _scope_args(source, bucket)
    authority = _authority(conn)
    generation = uuid.uuid4().hex
    watermark = conn.execute("SELECT MAX(id) FROM raw_events").fetchone()[0]
    conn.execute("""INSERT INTO event_time_scope(source,bucket,generation,authority,normalizer_version,watermark,cursor,scanned)
        VALUES(?,?,?,?,?,?,NULL,?) ON CONFLICT(source,bucket) DO UPDATE SET
        generation=excluded.generation,authority=excluded.authority,normalizer_version=excluded.normalizer_version,
        watermark=excluded.watermark,cursor=NULL,scanned=excluded.scanned""",
                 (source,bucket,generation,authority,NORMALIZER_VERSION,watermark,int(watermark is None)))
    if _authority(conn) != authority:
        raise ValueError("authority changed")
    return generation


def _state(conn, source, bucket):
    row = conn.execute("SELECT * FROM event_time_scope WHERE source=? AND bucket=?", (source,bucket)).fetchone()
    if row is None or row["authority"] != _authority(conn) or row["normalizer_version"] != NORMALIZER_VERSION:
        return None
    return row


def _materialize(conn, source, bucket, generation, ident):
    # Only the selected lane is authorized for parsing. Do not materialize
    # oversized raw timestamp text or BLOBs; unknown is not invalid.
    row = conn.execute("""SELECT
        CASE WHEN typeof(event_type)='text' AND length(CAST(event_type AS BLOB))<=? THEN event_type END AS typ,
        typeof(ts_start) AS ts_type,
        CASE WHEN typeof(ts_start)='text' AND length(CAST(ts_start AS BLOB))<=? THEN ts_start END AS ts
        FROM raw_events WHERE id=? AND source=? AND bucket=?""",
                       (MAX_EVENT_TYPE_BYTES,MAX_TIMESTAMP_BYTES,ident,source,bucket)).fetchone()
    if row is None:
        conn.execute("DELETE FROM event_time_projection WHERE id=? AND source=? AND bucket=?",
                     (ident,source,bucket))
    else:
        utc, quality = (None,"unknown") if row["ts_type"]=="text" and row["ts"] is None else normalize_time(row["ts"])
        conn.execute("""INSERT INTO event_time_projection(id,source,bucket,generation,event_type,utc,quality,raw_ts,raw_hash,raw_source_id,raw_external_id)
            SELECT id,source,bucket,?,?,?,?,ts_start,content_hash,source_id,external_id FROM raw_events
            WHERE id=? AND source=? AND bucket=? ON CONFLICT(id) DO UPDATE SET source=excluded.source,bucket=excluded.bucket,
            generation=excluded.generation,event_type=excluded.event_type,utc=excluded.utc,quality=excluded.quality,
            raw_ts=excluded.raw_ts,raw_hash=excluded.raw_hash,raw_source_id=excluded.raw_source_id,raw_external_id=excluded.raw_external_id""",
                     (generation,row["typ"],utc,quality,ident,source,bucket))
    # A stale worker cannot erase another generation's pending work.
    conn.execute("DELETE FROM event_time_pending WHERE id=? AND source=? AND bucket=? AND generation=?",
                 (ident,source,bucket,generation))


def rebuild_batch(conn: sqlite3.Connection, source: str, bucket: str, generation: str) -> dict:
    """Materialize at most 128 historical row identities or pending rows.

    Backfill walks the global rowid order, reading only id and an exact lane
    membership bit; it never reads out-of-lane raw payloads or hides an
    unbounded source/bucket scan behind LIMIT. Global watermark is internal.
    """
    _require_tx(conn)
    source, bucket = _scope_args(source,bucket)
    state = _state(conn,source,bucket)
    if state is None or state["generation"] != generation:
        return {"status":"unknown"}
    deadline = monotonic() + BATCH_SECONDS
    if not state["scanned"]:
        where = "id<=?"
        params = [source,bucket,state["watermark"]]
        if state["cursor"] is not None:
            where += " AND id>?"
            params.append(state["cursor"])
        rows = conn.execute(f"""SELECT id,CASE WHEN source=? AND bucket=? THEN 1 ELSE 0 END AS in_lane
            FROM raw_events NOT INDEXED WHERE {where} ORDER BY id LIMIT ?""",(*params,BATCH)).fetchall()
        cursor = state["cursor"]
        processed = 0
        for row in rows:
            if monotonic() >= deadline:
                break
            if row["in_lane"]:
                _materialize(conn,source,bucket,generation,row["id"])
            cursor = row["id"]
            processed += 1
        scanned = int(processed == len(rows) and (len(rows)<BATCH or cursor==state["watermark"]))
        conn.execute("UPDATE event_time_scope SET cursor=?,scanned=? WHERE source=? AND bucket=? AND generation=?",
                     (cursor,scanned,source,bucket,generation))
    else:
        pending = conn.execute("SELECT id FROM event_time_pending INDEXED BY idx_event_time_pending_scope "
                               "WHERE source=? AND bucket=? AND generation=? ORDER BY id LIMIT ?",
                               (source,bucket,generation,BATCH)).fetchall()
        for row in pending:
            if monotonic() >= deadline:
                break
            _materialize(conn,source,bucket,generation,row["id"])
    if _authority(conn) != state["authority"]:
        raise ValueError("authority changed")
    return scope_status(conn,source,bucket,generation)


def scope_status(conn: sqlite3.Connection, source: str, bucket: str, generation: str) -> dict:
    """Internal readiness in a caller-owned transaction, not a global census."""
    _require_tx(conn)
    source,bucket = _scope_args(source,bucket)
    state = _state(conn,source,bucket)
    if state is None or state["generation"]!=generation:
        return {"status":"unknown"}
    if not state["scanned"]:
        return {"status":"rebuilding","time_state":"unknown"}
    pending = conn.execute("SELECT 1 FROM event_time_pending WHERE source=? AND bucket=? AND generation=? LIMIT 1",
                           (source,bucket,generation)).fetchone()
    if pending is not None:
        return {"status":"dirty","time_state":"unknown"}
    quality = {q: conn.execute("SELECT 1 FROM event_time_projection INDEXED BY idx_event_time_scope_quality "
                              "WHERE source=? AND bucket=? AND generation=? AND utc IS NULL AND quality=? LIMIT 1",
                              (source,bucket,generation,q)).fetchone() is not None for q in ("unknown","invalid")}
    return {"status":"ready","time_state":"unknown" if quality["unknown"] else "invalid" if quality["invalid"] else "valid"}
