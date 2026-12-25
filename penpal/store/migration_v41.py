"""Add an independent nullable observation, without guessing provenance of old rows."""
from __future__ import annotations
import sqlite3


def migrate_v41(conn: sqlite3.Connection) -> None:
    # Applied atomically with version stamp by run_migrations. Do not silently accept
    # an unexpected pre-existing column: it may contain untrusted historical values.
    conn.execute("ALTER TABLE raw_events ADD COLUMN provenance_observation_json TEXT")
