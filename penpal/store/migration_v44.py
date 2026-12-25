"""Empty relation store; canonical mutations invalidate the whole affected partition.

No source capture, publication or recovery-generation authority is activated.
"""
from __future__ import annotations

import sqlite3

from penpal.store.native_relations import create_native_relation_tables


def migrate_v44(conn: sqlite3.Connection) -> None:
    create_native_relation_tables(conn)
    # Different triggers chain even with recursive_triggers=OFF. Explicit
    # cleanup does not depend on connection-local foreign_keys settings.
    conn.execute("""CREATE TRIGGER native_relation_partition_cleanup BEFORE DELETE ON native_relation_partition
        BEGIN
            DELETE FROM native_relation_edge WHERE partition_id=OLD.partition_id;
            DELETE FROM native_relation_member WHERE partition_id=OLD.partition_id;
        END""")
    # Update tracked material/identity only; benign status/last_sync writes
    # do not invalidate source proof. Inserting a previously used canonical
    # ID is invalidation too, including REPLACE with explicit primary ID.
    specs = (
        ("raw_events", "event", "event_id", ("id", "source_id", "source", "external_id", "event_type", "bucket", "content_text", "content_hash", "ts_start", "session_id", "kind", "provenance_observation_json")),
        ("evidence", "evidence", "evidence_id", ("id", "event_id", "locator", "offset_or_line", "content_hash", "available")),
        ("sources", "source", "source_id", ("id", "type", "locator", "enabled")),
    )
    for table, name, member_col, fields in specs:
        def delete(ref: str, member_col=member_col, name=name) -> str:
            if name == "source":
                return f"DELETE FROM native_relation_partition WHERE source_id={ref}.id;"
            return ("DELETE FROM native_relation_partition WHERE partition_id IN "
                    f"(SELECT partition_id FROM native_relation_member WHERE {member_col}={ref}.id);")
        changed = " OR ".join(f"NEW.{field} IS NOT OLD.{field}" for field in fields)
        conn.execute(f"CREATE TRIGGER native_relation_{name}_delete BEFORE DELETE ON {table} BEGIN {delete('OLD')} END")
        conn.execute(f"CREATE TRIGGER native_relation_{name}_change AFTER UPDATE OF {','.join(fields)} ON {table} "
                     f"WHEN {changed} BEGIN {delete('OLD')} END")
        conn.execute(f"CREATE TRIGGER native_relation_{name}_insert AFTER INSERT ON {table} BEGIN {delete('NEW')} END")
