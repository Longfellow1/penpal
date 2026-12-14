"""Read a live SQLite database (Safari, Chrome, knowledgeC, approved apps) without touching it.

Browsers keep their history in WAL mode, and recent visits stay in ``<db>-wal`` until a checkpoint.
Copying only the main file misses them for good: by the time they are checkpointed their timestamps
are behind the scan window (review H6). This copies the main file, ``-wal`` and ``-shm`` together into
a private temp directory and opens the copy, so SQLite replays the WAL on the copy.

The copy is not atomic. A copy taken mid-write can be torn; SQLite then reports an error, the read
raises, the scan round fails and the scheduler retries the same window later.
"""
from __future__ import annotations

import shutil
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

_SIDECARS = ("-wal", "-shm")


@contextmanager
def open_sqlite_snapshot(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Yield a query-only connection to a private copy of ``db_path`` and its WAL. Errors propagate."""
    source = Path(db_path)
    with tempfile.TemporaryDirectory(prefix="penpal-snapshot-") as tmp_dir:
        target = Path(tmp_dir) / source.name
        # copyfile, not copy2: the copy gets our own (writable) permissions so SQLite can replay the WAL.
        shutil.copyfile(source, target)
        for suffix in _SIDECARS:
            sidecar = source.with_name(source.name + suffix)
            try:
                shutil.copyfile(sidecar, Path(tmp_dir) / sidecar.name)
            except FileNotFoundError:
                continue
        conn = sqlite3.connect(str(target))
        try:
            conn.execute("PRAGMA query_only=ON")
            yield conn
        finally:
            conn.close()


__all__ = ["open_sqlite_snapshot"]
