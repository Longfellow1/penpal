"""Migration v38: stored text is redacted again with the pre-release privacy rules.

The live capture path used to redact only the BEGIN line of a private key and keep its body (B1),
read passwords that password managers put on the clipboard (B2), and miss common credential shapes:
quoted JSON keys, env-var secrets, URL user:password, mysql -p, vendor token prefixes including tvly- / as_sk_ keys pasted into AI chats (H1), and card
numbers written with spaces (M1). Rows written before this version keep those values, so:

  1. text      content_text / window_title of every raw_events row and title / body of the clipboard
               copies in search_docs go through redact_secrets + redact_documents again. Both are
               idempotent and need no user config. FTS follows through the update triggers.
  2. memories  agent memories (content / detail) get the same secret-class pass.
     sessions  primary_window_title / summary get the same pass as raw text (they were built from it).
  3. managers  rows captured from a password manager app keep app + time and lose their text.
"""
from __future__ import annotations

import sqlite3

from penpal.foundation.capture_hygiene import is_password_manager
from penpal.foundation.desensitizer import redact_documents, redact_secrets

_BATCH = 2000


def _clean(text):
    if not text:
        return text
    return redact_documents(redact_secrets(text))


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _reredact_raw_events(conn: sqlite3.Connection) -> int:
    changed = 0
    last = 0
    while True:
        rows = conn.execute(
            "SELECT id, content_text, window_title FROM raw_events "
            "WHERE id > ? AND (content_text IS NOT NULL OR window_title IS NOT NULL) ORDER BY id LIMIT ?",
            (last, _BATCH),
        ).fetchall()
        if not rows:
            return changed
        updates = []
        for rid, text, title in rows:
            new_text, new_title = _clean(text), _clean(title)
            if new_text != text or new_title != title:
                updates.append((new_text, new_title, rid))
        if updates:
            conn.executemany("UPDATE raw_events SET content_text = ?, window_title = ? WHERE id = ?", updates)
            changed += len(updates)
        last = rows[-1][0]


def _reredact_search_docs(conn: sqlite3.Connection) -> None:
    if not _table_exists(conn, "search_docs"):
        return
    updates = []
    for doc_id, title, body in conn.execute("SELECT id, title, body FROM search_docs").fetchall():
        new_title, new_body = _clean(title), _clean(body)
        if new_title != title or new_body != body:
            updates.append((new_title, new_body, doc_id))
    if updates:
        conn.executemany("UPDATE search_docs SET title = ?, body = ? WHERE id = ?", updates)


def _reredact_memories(conn: sqlite3.Connection) -> None:
    if not _table_exists(conn, "memories"):
        return
    has_detail = "detail" in _columns(conn, "memories")
    select = "SELECT id, content, detail FROM memories" if has_detail else "SELECT id, content, NULL FROM memories"
    updates = []
    for mid, content, detail in conn.execute(select).fetchall():
        new_content, new_detail = redact_secrets(content), redact_secrets(detail)
        if new_content != content or new_detail != detail:
            updates.append((new_content, new_detail, mid))
    if not updates:
        return
    if has_detail:
        conn.executemany("UPDATE memories SET content = ?, detail = ? WHERE id = ?", updates)
    else:
        conn.executemany("UPDATE memories SET content = ? WHERE id = ?", [(c, i) for c, _d, i in updates])


def _reredact_sessions(conn: sqlite3.Connection) -> None:
    """Session titles and summaries were built from raw text before redaction caught every format."""
    if not _table_exists(conn, "sessions"):
        return
    updates = []
    for sid, title, summary in conn.execute("SELECT id, primary_window_title, summary FROM sessions").fetchall():
        new_title, new_summary = _clean(title), _clean(summary)
        if new_title != title or new_summary != summary:
            updates.append((new_title, new_summary, sid))
    if updates:
        conn.executemany("UPDATE sessions SET primary_window_title = ?, summary = ? WHERE id = ?", updates)


def _empty_password_manager_rows(conn: sqlite3.Connection) -> None:
    pairs = conn.execute(
        "SELECT DISTINCT app_name, process_name FROM raw_events WHERE content_text IS NOT NULL"
    ).fetchall()
    for app, proc in pairs:
        if not is_password_manager(app, proc):
            continue
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM raw_events WHERE content_text IS NOT NULL AND app_name IS ? AND process_name IS ?",
            (app, proc),
        ).fetchall()]
        for rid in ids:
            try:
                conn.execute("UPDATE raw_events SET content_text = NULL, content_hash = NULL WHERE id = ?", (rid,))
            except sqlite3.IntegrityError:
                # (source, ts_start, '') is taken by another metadata-only row: keep a unique placeholder hash.
                conn.execute(
                    "UPDATE raw_events SET content_text = NULL, content_hash = ? WHERE id = ?", (f"v38-cleared-{rid}", rid)
                )
            if _table_exists(conn, "search_docs"):
                conn.execute(
                    "DELETE FROM search_docs WHERE ref_type IN ('clipboard','manual') AND ref_id = CAST(? AS TEXT)",
                    (rid,),
                )


def migrate_v38(conn: sqlite3.Connection) -> None:
    _empty_password_manager_rows(conn)
    _reredact_raw_events(conn)
    _reredact_search_docs(conn)
    _reredact_memories(conn)
    _reredact_sessions(conn)
