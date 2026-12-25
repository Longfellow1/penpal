"""Index authorized context lanes before any rows are examined."""
from __future__ import annotations

import sqlite3


def migrate_v42(conn: sqlite3.Connection) -> None:
    # Prefix equality selects a single source/bucket/instance/session lane.
    # ts_start/id provide stable keyset seeks in either direction.
    # Only anchored semantic events are eligible context candidates. Consumers
    # must include these explicit predicates when forcing this partial index.
    # Unexpected same-name objects fail the migration.
    conn.execute(
        "CREATE INDEX idx_raw_events_context_scope ON raw_events"
        "(source,bucket,source_id,session_id,ts_start,id) "
        "WHERE event_type='semantic_event' AND source_id IS NOT NULL AND session_id IS NOT NULL"
    )
