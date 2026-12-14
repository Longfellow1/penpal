"""Migration v39: rows from user-approved app stores get the bucket of their app.

approved_sqlite and leveldb_reader read a database or LevelDB folder the user approved for one app.
Up to v38 they had no default bucket, so every such row was stored with bucket NULL and no grant could
read it. They are now bucketed like that app's capture rows, by the app in metadata_json["app_hint"]
(store.buckets.APP_HINT_SOURCES). This pass gives the stored NULL rows the same bucket:

  * Only rows of those two sources whose bucket is still NULL are considered; a bucket the user set
    with `penpal rules` is never touched.
  * Like v27 this reads built-in defaults and stored user rules only, never user config
    (`penpal rules rebucket` applies config.toml later).
  * One keyset-paginated pass; run_migrations wraps it in a transaction with the version stamp, and a
    rerun is a no-op (rows that got a bucket are not selected again).
"""
from __future__ import annotations

import sqlite3

from penpal.store.buckets import APP_HINT_SOURCES, effective_app_name, load_bucket_rules, resolve_bucket

_BATCH = 2000


def migrate_v39(conn: sqlite3.Connection) -> None:
    try:
        rules = load_bucket_rules(conn)
    except sqlite3.OperationalError:  # legacy DB without a policies table: preset only
        rules = []
    sources = sorted(APP_HINT_SOURCES)
    marks = ",".join("?" * len(sources))
    last = 0
    while True:
        rows = conn.execute(
            "SELECT id, source, app_name, process_name, metadata_json FROM raw_events "
            f"WHERE source IN ({marks}) AND bucket IS NULL AND id > ? ORDER BY id LIMIT ?",
            (*sources, last, _BATCH),
        ).fetchall()
        if not rows:
            return
        updates = []
        for rid, source, app, proc, meta in rows:
            new = resolve_bucket(
                source, effective_app_name(source, app, meta), proc, rules=rules, overrides={},
                app_overrides={}, site_overrides={},
            )
            if new is not None:
                updates.append((new, rid))
        if updates:
            conn.executemany("UPDATE raw_events SET bucket = ? WHERE id = ?", updates)
        last = rows[-1][0]
