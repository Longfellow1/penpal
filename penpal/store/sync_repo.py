"""Persistence for sources, sync cursors and evidence rows (schema v20)."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from penpal.store.db import get_conn
from penpal.store.locators import is_unresolvable_locator


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_source(
    source_type: str, locator: str, *, conn: Optional[sqlite3.Connection] = None, commit: bool = True
) -> int:
    """Return/create the source ID; commit=False leaves the caller's transaction open."""
    if conn is None:
        conn = get_conn()
    conn.execute(
        "INSERT INTO sources(type, locator, created_at) VALUES (?,?,?) ON CONFLICT(type, locator) DO NOTHING",
        (source_type, locator, _now()),
    )
    row = conn.execute(
        "SELECT id FROM sources WHERE type = ? AND locator = ?", (source_type, locator)
    ).fetchone()
    if commit:
        conn.commit()
    return int(row[0])


def get_cursor(source_id: int) -> dict[str, Any]:
    row = get_conn().execute(
        "SELECT cursor FROM sync_cursors WHERE source_id = ?", (source_id,)
    ).fetchone()
    if not row or not row[0]:
        return {}
    try:
        value = json.loads(row[0])
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def read_cursor_admission(source_id:int,*,material_locator=None):
    """Ordinary source reader captures a consistent route+cursor snapshot."""
    conn=get_conn()
    from penpal.store.recorded_relation_owner import installed,ordinary_admission
    if not installed(conn):
        return get_cursor(source_id),None
    if conn.in_transaction:
        raise RuntimeError("ordinary route requires independent read snapshot")
    conn.execute("BEGIN")
    try:
        prior,stamp=ordinary_admission(conn,source_id,material_locator)
        value=json.loads(prior[0]) if prior and prior[0] else {}
        return value if isinstance(value,dict) else {},stamp
    except json.JSONDecodeError:
        return {},None
    finally:
        conn.rollback()


def save_cursor(source_id: int, cursor: dict[str, Any], *, ordinary_stamp=None) -> None:
    now = _now()
    conn = get_conn()
    from penpal.store.recorded_relation_owner import installed, guard_cursor
    if installed(conn):
        # Qualified candidate: guard and entire cursor write share the owned
        # transaction, including rollback if either statement fails.
        if conn.in_transaction:
            raise RuntimeError("recorded cursor requires independent writer")
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            guard_cursor(conn, source_id,ordinary_stamp)
            _save_cursor_rows(conn,source_id,cursor,now)
    else:
        _save_cursor_rows(conn,source_id,cursor,now)
        conn.commit()


def _save_cursor_rows(conn,source_id,cursor,now):
    conn.execute(
        """INSERT INTO sync_cursors(source_id, cursor, last_success, last_error)
           VALUES (?,?,?,NULL)
           ON CONFLICT(source_id) DO UPDATE SET
             cursor=excluded.cursor, last_success=excluded.last_success, last_error=NULL""",
        (source_id, json.dumps(cursor, sort_keys=True), now),
    )
    conn.execute(
        "UPDATE sources SET last_sync=?, health='ok' WHERE id=?", (now, source_id)
    )


def record_sync_error(source_id: int, message: str, *, ordinary_stamp=None) -> None:
    conn = get_conn()
    from penpal.store.recorded_relation_owner import installed, guard_cursor
    if installed(conn):
        # A queued ordinary error must not poison the cohort's exact CAS row.
        if conn.in_transaction:
            raise RuntimeError("recorded cursor requires independent writer")
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            guard_cursor(conn,source_id,ordinary_stamp)
            _record_sync_error_rows(conn,source_id,message)
    else:
        _record_sync_error_rows(conn,source_id,message)
        conn.commit()


def _record_sync_error_rows(conn,source_id,message):
    conn.execute(
        """INSERT INTO sync_cursors(source_id, cursor, last_error) VALUES (?,NULL,?)
           ON CONFLICT(source_id) DO UPDATE SET last_error=excluded.last_error""",
        (source_id, message[:500]),
    )
    conn.execute("UPDATE sources SET health = 'error' WHERE id = ?", (source_id,))


@dataclass(frozen=True)
class EvidenceWriteResult:
    inserted_id: int | None


def add_evidence(
    event_id: int, locator: str, offset_or_line: Optional[int], content_hash: Optional[str], *,
    conn: Optional[sqlite3.Connection] = None, commit: bool = True,
) -> None:
    """Legacy evidence write API; duplicate inserts remain idempotent."""
    add_evidence_with_disposition(event_id, locator, offset_or_line, content_hash, conn=conn, commit=commit)


def add_evidence_with_disposition(
    event_id: int, locator: str, offset_or_line: Optional[int], content_hash: Optional[str], *,
    conn: Optional[sqlite3.Connection] = None, commit: bool = True,
) -> EvidenceWriteResult:
    """Idempotent: one evidence row per (event, locator). An "unresolvable://" locator (knowledgec,
    approved_sqlite: no openable original) is stored with available=0."""
    if conn is None:
        conn = get_conn()
    available = 0 if is_unresolvable_locator(locator) else 1
    cursor = conn.execute(
        """INSERT INTO evidence(event_id, locator, offset_or_line, content_hash, available, created_at)
           SELECT ?,?,?,?,?,?
           WHERE NOT EXISTS (SELECT 1 FROM evidence WHERE event_id = ? AND locator = ?)""",
        (event_id, locator, offset_or_line, content_hash, available, _now(), event_id, locator),
    )
    if commit:
        conn.commit()
    return EvidenceWriteResult(cursor.lastrowid if cursor.rowcount > 0 else None)
