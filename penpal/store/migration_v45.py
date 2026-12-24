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
        CHECK((utc IS NOT NULL) = (quality IN ('explicit_offset','assumed_utc'))))""")
    conn.execute("""CREATE TABLE event_time_pending(
        id INTEGER PRIMARY KEY, source TEXT NOT NULL, bucket TEXT NOT NULL, generation TEXT NOT NULL)""")
    conn.execute("CREATE INDEX idx_event_time_scope_utc ON event_time_projection"
                 "(source,bucket,generation,event_type,utc,id)")
    conn.execute("CREATE INDEX idx_event_time_scope_quality ON event_time_projection"
                 "(source,bucket,generation,quality,id) WHERE utc IS NULL")
    conn.execute("CREATE INDEX idx_event_time_pending_scope ON event_time_pending(source,bucket,generation,id)")

    tracked = "EXISTS(SELECT 1 FROM event_time_scope LIMIT 1)"
    def remove(ref: str) -> str:
        return (f"DELETE FROM event_time_projection WHERE id={ref}.id;"
                f"DELETE FROM event_time_pending WHERE id={ref}.id;")
    queue = ("INSERT INTO event_time_pending(id,source,bucket,generation) "
             "SELECT NEW.id,NEW.source,NEW.bucket,s.generation FROM event_time_scope s "
             "WHERE s.source=NEW.source AND s.bucket=NEW.bucket "
             "ON CONFLICT(id) DO UPDATE SET source=excluded.source,bucket=excluded.bucket,generation=excluded.generation;")
    conn.execute(f"CREATE TRIGGER event_time_delete BEFORE DELETE ON raw_events WHEN {tracked} "
                 f"BEGIN {remove('OLD')} END")
    conn.execute(f"CREATE TRIGGER event_time_insert AFTER INSERT ON raw_events WHEN {tracked} "
                 f"BEGIN {remove('NEW')} {queue} END")
    changed = " OR ".join(f"NEW.{k} IS NOT OLD.{k}" for k in ("id", "source", "bucket", "event_type", "ts_start"))
    conn.execute("CREATE TRIGGER event_time_update AFTER UPDATE OF id,source,bucket,event_type,ts_start ON raw_events "
                 f"WHEN {tracked} AND ({changed}) BEGIN {remove('OLD')} {remove('NEW')} {queue} END")

    # REPLACE can delete a conflicting row without its DELETE trigger when
    # recursive_triggers is off. Conservatively dirty every possible victim
    # before a write on the three real uniqueness keys. A harmless ON CONFLICT
    # DO NOTHING retry may also dirty a tracked lane; rebuilding rechecks it.
    def possible_victims(exclude: str) -> str:
        prefix = ("INSERT INTO event_time_pending(id,source,bucket,generation) "
                  "SELECT r.id,r.source,r.bucket,s.generation FROM raw_events r "
                  "JOIN event_time_scope s ON s.source=r.source AND s.bucket=r.bucket WHERE ")
        suffix = (exclude + " ON CONFLICT(id) DO UPDATE SET source=excluded.source,"
                  "bucket=excluded.bucket,generation=excluded.generation;")
        return "".join(prefix + condition + suffix for condition in (
            "r.id=NEW.id",
            "r.source=NEW.source AND r.ts_start=NEW.ts_start AND IFNULL(r.content_hash,'')=IFNULL(NEW.content_hash,'')",
            "r.source_id=NEW.source_id AND r.external_id=NEW.external_id AND NEW.external_id IS NOT NULL",
        ))
    conn.execute(f"CREATE TRIGGER event_time_conflict_insert BEFORE INSERT ON raw_events WHEN {tracked} "
                 f"BEGIN {possible_victims('')} END")
    key_changed = " OR ".join(f"NEW.{k} IS NOT OLD.{k}" for k in
                              ("id", "source", "ts_start", "content_hash", "source_id", "external_id"))
    conn.execute("CREATE TRIGGER event_time_conflict_update BEFORE UPDATE OF id,source,ts_start,content_hash,source_id,external_id "
                 f"ON raw_events WHEN {tracked} AND ({key_changed}) "
                 f"BEGIN {possible_victims(' AND r.id<>OLD.id')} END")
