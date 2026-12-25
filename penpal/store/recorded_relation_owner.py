"""Unregistered recorded-declaration storage and ownership fence.

Private candidate only. No migration registry, scheduler or MCP activation.
An owner-local integration must supply a managed restore lineage before enabling
an actual installation. Python API privacy is not a sandbox.
"""
from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass


class RecordingRefused(RuntimeError):
    """No admitted immutable capture or ordinary writer owns this scope."""


@dataclass(frozen=True)
class RecordingTicket:
    enrollment: str
    material_id: int
    cursor_id: int


def installed(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='recorded_owner'"
    ).fetchone() is not None


def install_candidate(conn: sqlite3.Connection) -> None:
    """Install only in a disposable explicitly isolated candidate DB."""
    if os.environ.get("PENPAL_ISOLATED") != "1" or conn.in_transaction or installed(conn):
        raise RecordingRefused("candidate schema unavailable")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        statements = (
            "CREATE TABLE recorded_lifetime(id INTEGER PRIMARY KEY, nonce TEXT NOT NULL UNIQUE)",
            """CREATE TABLE recorded_owner(
              enrollment TEXT PRIMARY KEY, source TEXT NOT NULL, material_locator TEXT NOT NULL,
              cursor_locator TEXT NOT NULL, material_id INTEGER NOT NULL, cursor_id INTEGER NOT NULL,
              material_life TEXT NOT NULL, cursor_life TEXT NOT NULL, descriptor TEXT NOT NULL,
              manifest TEXT NOT NULL, partition TEXT NOT NULL, policy TEXT NOT NULL,
              epoch TEXT NOT NULL, active INTEGER NOT NULL, head INTEGER NOT NULL DEFAULT 0,
              UNIQUE(source,material_locator), UNIQUE(source,cursor_locator))""",
            "CREATE INDEX recorded_owner_cursor_id ON recorded_owner(cursor_id)",
            """CREATE TABLE recorded_receipt(enrollment TEXT NOT NULL, seq INTEGER NOT NULL,
              prior TEXT, receipt_id TEXT NOT NULL UNIQUE, snapshot TEXT NOT NULL,
              PRIMARY KEY(enrollment,seq))""",
            """CREATE TABLE recorded_node(enrollment TEXT NOT NULL, node TEXT NOT NULL,
              entity TEXT NOT NULL, revision TEXT NOT NULL, projection TEXT, first_seq INTEGER NOT NULL,
              PRIMARY KEY(enrollment,node))""",
            """CREATE TABLE recorded_edge(enrollment TEXT NOT NULL, child TEXT NOT NULL,
              parent TEXT NOT NULL, kind TEXT NOT NULL, first_seq INTEGER NOT NULL,
              PRIMARY KEY(enrollment,child,parent,kind))""",
            "CREATE INDEX recorded_edge_parent ON recorded_edge(enrollment,parent,child,kind)",
            """CREATE TABLE recorded_binding(enrollment TEXT NOT NULL, node TEXT NOT NULL,
              event_id INTEGER NOT NULL, evidence_id INTEGER NOT NULL, bucket TEXT NOT NULL,
              proof TEXT NOT NULL, ordinal INTEGER NOT NULL, first_seq INTEGER NOT NULL,
              PRIMARY KEY(enrollment,node), UNIQUE(evidence_id), UNIQUE(event_id))""",
            "INSERT INTO recorded_lifetime SELECT id,lower(hex(randomblob(16))) FROM sources",
        )
        for statement in statements:
            conn.execute(statement)
        # Registration churn invalidates authority, but does not silently
        # release the stable ordinary-writer refusal namespace.
        def retire(ref: str) -> str:
            return f"UPDATE recorded_owner SET active=0 WHERE material_id={ref}.id OR cursor_id={ref}.id;"
        conn.execute(f"""CREATE TRIGGER recorded_source_delete BEFORE DELETE ON sources BEGIN
          {retire('OLD')} DELETE FROM recorded_lifetime WHERE id=OLD.id; END""")
        conn.execute(f"""CREATE TRIGGER recorded_source_insert AFTER INSERT ON sources BEGIN
          {retire('NEW')} INSERT OR REPLACE INTO recorded_lifetime VALUES(NEW.id,lower(hex(randomblob(16)))); END""")
        fields = ("id", "type", "locator", "created_at", "enabled")
        changed = " OR ".join(f"NEW.{f} IS NOT OLD.{f}" for f in fields)
        conn.execute(f"""CREATE TRIGGER recorded_source_change AFTER UPDATE OF {','.join(fields)} ON sources
            WHEN {changed} BEGIN {retire('OLD')} {retire('NEW')}
            DELETE FROM recorded_lifetime WHERE id=OLD.id;
            INSERT OR REPLACE INTO recorded_lifetime VALUES(NEW.id,lower(hex(randomblob(16)))); END""")
        # Scope-affecting changes withdraw captured graph eligibility. Original
        # availability and derived named-entity metadata are not authority.
        for table, key, fields in (
            ("raw_events", "event_id", ("id","source","source_id","bucket","external_id","content_hash",
                                        "content_text","provenance_observation_json","event_type","ts_start","kind")),
            ("evidence", "evidence_id", ("id","event_id","locator","content_hash","offset_or_line")),
        ):
            for op, ref in (("DELETE","OLD"), ("INSERT","NEW"), ("UPDATE","OLD")):
                when = ""
                update = ""
                if op == "UPDATE":
                    update = " OF " + ",".join(fields)
                    when = " WHEN " + " OR ".join(f"NEW.{f} IS NOT OLD.{f}" for f in fields)
                conn.execute(f"""CREATE TRIGGER recorded_{key}_{op.lower()} AFTER {op}{update} ON {table}{when}
                    BEGIN UPDATE recorded_owner SET active=0 WHERE enrollment IN
                    (SELECT enrollment FROM recorded_binding WHERE {key}={ref}.id); END""")
        for op in ("INSERT","UPDATE","DELETE"):
            conn.execute(f"""CREATE TRIGGER recorded_policy_{op.lower()} AFTER {op} ON policies
                BEGIN UPDATE recorded_owner SET active=0; END""")
            condition = {"INSERT":"NEW.key='disabled_sources'", "DELETE":"OLD.key='disabled_sources'",
                         "UPDATE":"OLD.key='disabled_sources' OR NEW.key='disabled_sources'"}[op]
            conn.execute(f"""CREATE TRIGGER recorded_switch_{op.lower()} AFTER {op} ON app_state
                WHEN {condition} BEGIN UPDATE recorded_owner SET active=0; END""")


def guard_material(conn: sqlite3.Connection, source: str, locator: str,
                   ticket: RecordingTicket | None = None) -> None:
    """Called inside the actual owning material transaction before canonical writes."""
    if not conn.in_transaction:
        raise RecordingRefused("owner fence requires writer transaction")
    if not installed(conn):
        if ticket is not None:
            raise RecordingRefused("candidate schema unavailable")
        return
    row = conn.execute("""SELECT enrollment,material_id,cursor_id,active FROM recorded_owner
                          WHERE source=? AND material_locator=?""", (source,locator)).fetchone()
    if row is None:
        if ticket is not None:
            raise RecordingRefused("recording not admitted")
        return
    if ticket is None or tuple(row) != (ticket.enrollment,ticket.material_id,ticket.cursor_id,1):
        raise RecordingRefused("ordinary material owner unavailable")


def guard_cursor(conn: sqlite3.Connection, source_id: int) -> None:
    """No ordinary cursor advancement after admission or retired ownership."""
    if not conn.in_transaction:
        raise RecordingRefused("cursor fence requires writer transaction")
    if installed(conn):
        row = conn.execute("""SELECT 1 FROM sources s JOIN recorded_owner o
          ON o.source=s.type AND o.cursor_locator=s.locator WHERE s.id=? LIMIT 1""",(source_id,)).fetchone()
        if row is not None or conn.execute("SELECT 1 FROM recorded_owner WHERE cursor_id=? LIMIT 1",(source_id,)).fetchone():
            raise RecordingRefused("ordinary cursor owner unavailable")
