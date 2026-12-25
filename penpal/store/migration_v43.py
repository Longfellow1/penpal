"""Empty, host-declared judgment asset store; scope lanes follow anchor rows."""
from __future__ import annotations

import sqlite3


def migrate_v43(conn: sqlite3.Connection) -> None:
    # Callable migrations and their version stamp share one transaction.
    # No backfill: existing decision memories are not typed judgment assets.
    conn.execute("""CREATE TABLE judgment_assets (
        id TEXT PRIMARY KEY,
        owner_host TEXT NOT NULL,
        grant_id INTEGER NOT NULL,
        grant_binding TEXT NOT NULL,
        scope_invalidated INTEGER NOT NULL DEFAULT 0 CHECK(scope_invalidated IN (0,1)),
        declared_kind TEXT NOT NULL CHECK(declared_kind IN ('judgment','decision','metric','counterexample')),
        declared_payload TEXT NOT NULL CHECK(length(declared_payload) BETWEEN 1 AND 1000),
        evidence_id INTEGER NOT NULL,
        event_id INTEGER NOT NULL,
        anchor_bucket TEXT NOT NULL,
        anchor_source TEXT NOT NULL,
        projection_version TEXT NOT NULL,
        projection_sha256 TEXT NOT NULL CHECK(length(projection_sha256)=64),
        span_start INTEGER NOT NULL CHECK(span_start>=0),
        span_end INTEGER NOT NULL CHECK(span_end>span_start AND span_end-span_start<=512),
        created_at TEXT NOT NULL,
        material_digest TEXT NOT NULL
    )""")
    conn.execute("CREATE INDEX idx_judgment_assets_scope ON judgment_assets"
                 "(owner_host,grant_binding,scope_invalidated,anchor_bucket,anchor_source,declared_kind,created_at DESC,id DESC)")
    conn.execute("CREATE INDEX idx_judgment_assets_bucket ON judgment_assets"
                 "(owner_host,grant_binding,scope_invalidated,anchor_bucket,declared_kind,created_at DESC,id DESC)")
    conn.execute("CREATE UNIQUE INDEX idx_judgment_assets_material ON judgment_assets(owner_host,material_digest) WHERE scope_invalidated=0")
    conn.execute("CREATE INDEX idx_judgment_assets_grant ON judgment_assets(grant_id)")
    conn.execute("CREATE INDEX idx_judgment_assets_evidence ON judgment_assets(evidence_id)")
    conn.execute("CREATE INDEX idx_judgment_assets_event ON judgment_assets(event_id)")
    # Explicit cleanup works even when foreign_keys is disabled on a serving connection.
    conn.execute("""CREATE TRIGGER judgment_assets_delete_evidence BEFORE DELETE ON evidence
        BEGIN DELETE FROM judgment_assets WHERE evidence_id=OLD.id; END""")
    conn.execute("""CREATE TRIGGER judgment_assets_relink_evidence BEFORE UPDATE OF id,event_id ON evidence
        WHEN NEW.id IS NOT OLD.id OR NEW.event_id IS NOT OLD.event_id
        BEGIN DELETE FROM judgment_assets WHERE evidence_id=OLD.id; END""")
    conn.execute("""CREATE TRIGGER judgment_assets_delete_event BEFORE DELETE ON raw_events
        BEGIN DELETE FROM judgment_assets WHERE event_id=OLD.id; END""")
    # No asset ever follows an expanded/reissued grant or rebucketed anchor.
    conn.execute("""CREATE TRIGGER judgment_assets_scope_event AFTER UPDATE OF bucket,source,event_type,id ON raw_events
        WHEN NEW.bucket IS NOT OLD.bucket OR NEW.source IS NOT OLD.source OR
             NEW.event_type IS NOT OLD.event_type OR NEW.id IS NOT OLD.id
        BEGIN
            UPDATE judgment_assets SET scope_invalidated=1 WHERE event_id=OLD.id;
        END""")
    conn.execute("""CREATE TRIGGER judgment_assets_scope_grant AFTER UPDATE OF
        id,client_id,token_hash,buckets,sources,operations,purpose,expires_at,revoked_at,rotated_at,created_at ON access_grants
        WHEN NEW.id IS NOT OLD.id OR NEW.client_id IS NOT OLD.client_id OR NEW.token_hash IS NOT OLD.token_hash OR
             NEW.buckets IS NOT OLD.buckets OR NEW.sources IS NOT OLD.sources OR NEW.operations IS NOT OLD.operations OR
             NEW.purpose IS NOT OLD.purpose OR NEW.expires_at IS NOT OLD.expires_at OR
             NEW.revoked_at IS NOT OLD.revoked_at OR NEW.rotated_at IS NOT OLD.rotated_at OR NEW.created_at IS NOT OLD.created_at
        BEGIN UPDATE judgment_assets SET scope_invalidated=1 WHERE grant_id=OLD.id; END""")
    conn.execute("""CREATE TRIGGER judgment_assets_delete_grant BEFORE DELETE ON access_grants
        BEGIN UPDATE judgment_assets SET scope_invalidated=1 WHERE grant_id=OLD.id; END""")
    conn.execute("""CREATE TRIGGER judgment_assets_delete_whitelist BEFORE DELETE ON client_whitelist
        BEGIN UPDATE judgment_assets SET scope_invalidated=1 WHERE owner_host=OLD.client_id; END""")
    conn.execute("""CREATE TRIGGER judgment_assets_update_whitelist AFTER UPDATE OF client_id,approved_at ON client_whitelist
        WHEN NEW.client_id IS NOT OLD.client_id OR NEW.approved_at IS NOT OLD.approved_at
        BEGIN UPDATE judgment_assets SET scope_invalidated=1
              WHERE owner_host=OLD.client_id OR owner_host=NEW.client_id; END""")
