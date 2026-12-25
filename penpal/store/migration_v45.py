"""Empty canonical time projection lifecycle; no backfill or serving enabled."""
from __future__ import annotations

import sqlite3


def migrate_v45(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE event_time_scope(
        source TEXT NOT NULL, bucket TEXT NOT NULL, generation TEXT NOT NULL,
        authority TEXT NOT NULL, normalizer_version INTEGER NOT NULL,
        watermark INTEGER, cursor INTEGER, scanned INTEGER NOT NULL CHECK(scanned IN (0,1)),
        PRIMARY KEY(source,bucket))""")
    conn.execute("""CREATE TABLE event_time_projection(
        id INTEGER PRIMARY KEY, source TEXT NOT NULL, bucket TEXT NOT NULL,
        generation TEXT NOT NULL, event_type TEXT, utc TEXT,
        quality TEXT NOT NULL CHECK(quality IN ('explicit_offset','assumed_utc','invalid','unknown')),
        raw_ts TEXT NOT NULL, raw_hash TEXT, raw_source_id INTEGER, raw_external_id TEXT,
        CHECK((utc IS NOT NULL) = (quality IN ('explicit_offset','assumed_utc'))))""")
    conn.execute("""CREATE TABLE event_time_pending(
        id INTEGER PRIMARY KEY, source TEXT NOT NULL, bucket TEXT NOT NULL, generation TEXT NOT NULL,
        raw_ts TEXT NOT NULL, raw_hash TEXT, raw_source_id INTEGER, raw_external_id TEXT)""")
    conn.execute("CREATE INDEX idx_event_time_scope_utc ON event_time_projection"
                 "(source,bucket,generation,event_type,utc,id)")
    conn.execute("CREATE INDEX idx_event_time_scope_quality ON event_time_projection"
                 "(source,bucket,generation,quality,id) WHERE utc IS NULL")
    conn.execute("CREATE INDEX idx_event_time_pending_scope ON event_time_pending(source,bucket,generation,id)")

    # Exact raw uniqueness keys, with the same affinity and binary collation.
    # Pending rows also need receipts: REPLACE can remove them before a batch.
    for table in ("event_time_projection", "event_time_pending"):
        conn.execute(f"CREATE INDEX idx_{table}_raw_hash ON {table}(source,raw_ts,IFNULL(raw_hash,''))")
        conn.execute(f"CREATE INDEX idx_{table}_raw_external ON {table}(raw_source_id,raw_external_id) "
                     "WHERE raw_external_id IS NOT NULL")

    tracked = "EXISTS(SELECT 1 FROM event_time_scope LIMIT 1)"

    def remove(ref: str) -> str:
        return (f"DELETE FROM event_time_projection WHERE id={ref}.id;"
                f"DELETE FROM event_time_pending WHERE id={ref}.id;")

    # SQL-level exact receipts avoid loading arbitrary key payloads into Python.
    # Only successful writes may retire a conflicting victim. A REPLACE victim's
    # DELETE trigger is not reliable when recursive_triggers is off, so seek the
    # former unique keys and remove only receipts whose raw ID no longer exists.
    def retire_orphans() -> str:
        conditions = (
            "source=NEW.source AND raw_ts=NEW.ts_start AND IFNULL(raw_hash,'')=IFNULL(NEW.content_hash,'')",
            "raw_source_id=NEW.source_id AND raw_external_id=NEW.external_id AND raw_external_id IS NOT NULL",
        )
        return "".join(
            f"DELETE FROM {table} WHERE {condition} AND NOT EXISTS "
            f"(SELECT 1 FROM raw_events r WHERE r.id={table}.id);"
            for table in ("event_time_projection", "event_time_pending")
            for condition in conditions
        )

    queue = ("INSERT INTO event_time_pending(id,source,bucket,generation,raw_ts,raw_hash,raw_source_id,raw_external_id) "
             "SELECT NEW.id,NEW.source,NEW.bucket,s.generation,NEW.ts_start,NEW.content_hash,"
             "NEW.source_id,NEW.external_id FROM event_time_scope s "
             "WHERE s.source=NEW.source AND s.bucket=NEW.bucket;")

    conn.execute(f"CREATE TRIGGER event_time_delete AFTER DELETE ON raw_events WHEN {tracked} "
                 f"BEGIN {remove('OLD')} END")
    conn.execute(f"CREATE TRIGGER event_time_insert AFTER INSERT ON raw_events WHEN {tracked} "
                 f"BEGIN {retire_orphans()} {remove('NEW')} {queue} END")
    changed = " OR ".join(f"NEW.{k} IS NOT OLD.{k}" for k in ("id", "source", "bucket", "event_type", "ts_start"))
    conn.execute("CREATE TRIGGER event_time_update AFTER UPDATE OF id,source,bucket,event_type,ts_start ON raw_events "
                 f"WHEN {tracked} AND ({changed}) BEGIN {retire_orphans()} {remove('OLD')} {remove('NEW')} {queue} END")

    # A non-time identity change need not mark the projection dirty, but its
    # receipt must remain fresh for future replacements. Also retire any victim
    # of a successful UPDATE OR REPLACE across either uniqueness key.
    key_changed = " OR ".join(f"NEW.{k} IS NOT OLD.{k}" for k in ("content_hash", "source_id", "external_id"))
    refresh = "".join(f"UPDATE {table} SET raw_hash=NEW.content_hash,raw_source_id=NEW.source_id,"
                      f"raw_external_id=NEW.external_id WHERE id=NEW.id;"
                      for table in ("event_time_projection", "event_time_pending"))
    conn.execute("CREATE TRIGGER event_time_key_update AFTER UPDATE OF content_hash,source_id,external_id ON raw_events "
                 f"WHEN {tracked} AND ({key_changed}) AND NOT ({changed}) "
                 f"BEGIN {retire_orphans()} {refresh} END")
