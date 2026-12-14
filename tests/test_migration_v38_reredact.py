"""Migration v38: rows stored before the pre-release privacy fixes are redacted again (B1, B2, H1, M1).
Rows are written with plain SQL, the way old versions left them (insert_raw_event would redact them)."""
from __future__ import annotations

import pytest

from penpal.store.db import close, get_conn, init_db
from penpal.store.migration_v38 import migrate_v38
from penpal.store.migrations import MIGRATIONS, SCHEMA_VERSION

PEM_BODY = "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW"
OLD_PEM_ROW = f"my key\n[REDACTED]\n{PEM_BODY}\n-----END OPENSSH PRIVATE KEY-----\nthanks"


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    init_db(tmp_path / "t.db")
    yield get_conn()
    close()


def _old_row(conn, source, text, *, app=None, process=None, title=None, content_hash=None):
    cur = conn.execute(
        "INSERT INTO raw_events(source, event_type, ts_start, app_name, process_name, window_title, "
        "content_text, content_hash, created_at) VALUES (?, 'x', ?, ?, ?, ?, ?, ?, '2026-12-01T00:00:00Z')",
        (source, f"2026-12-01T00:00:{conn.execute('SELECT COUNT(*) FROM raw_events').fetchone()[0]:02d}Z",
         app, process, title, text, content_hash),
    )
    conn.commit()
    return cur.lastrowid


def _row(conn, rid):
    return conn.execute(
        "SELECT content_text, window_title, content_hash FROM raw_events WHERE id = ?", (rid,)
    ).fetchone()


def _fts_hits(conn, term):
    return conn.execute(
        "SELECT COUNT(*) FROM raw_events_fts WHERE raw_events_fts MATCH ?", (f'"{term}"',)
    ).fetchone()[0]


def test_v38_is_registered_as_version_38():
    assert SCHEMA_VERSION >= 38
    assert MIGRATIONS[37] is migrate_v38


def test_v38_redacts_pem_tails_and_new_secret_formats_in_text_and_fts(conn):
    pem = _old_row(conn, "keyboard_chunk", OLD_PEM_ROW)
    db = _old_row(conn, "zsh_history", "mysql -u root -pS3cr3tDbPass prod")
    url = _old_row(conn, "codex_cli", "connect postgres://admin:S3cretPw@db.internal/app")
    title = _old_row(conn, "window", None, title="export AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMIK7MDENG")
    card = _old_row(conn, "clipboard", "card 4111 1111 1111 1111")
    assert _fts_hits(conn, "S3cr3tDbPass") == 1

    migrate_v38(conn)
    conn.commit()

    assert PEM_BODY not in _row(conn, pem)[0]
    assert _row(conn, pem)[0].startswith("my key") and _row(conn, pem)[0].endswith("thanks")
    assert "S3cr3tDbPass" not in _row(conn, db)[0]
    assert "S3cretPw" not in _row(conn, url)[0]
    assert "wJalrXUtnFEMIK7MDENG" not in _row(conn, title)[1]
    assert "4111 1111 1111 1111" not in _row(conn, card)[0]
    assert _fts_hits(conn, "S3cr3tDbPass") == 0
    assert _fts_hits(conn, "S3cretPw") == 0


def test_v38_empties_text_captured_from_password_managers(conn):
    rid = _old_row(conn, "clipboard", "Correct-Horse-9", app="Passwords", process="com.apple.Passwords",
                   content_hash="abc")
    kept = _old_row(conn, "clipboard", "lunch at noon", app="Notes", process="com.apple.Notes")

    migrate_v38(conn)
    conn.commit()

    text, _title, content_hash = _row(conn, rid)
    assert text is None and content_hash is None
    assert _row(conn, kept)[0] == "lunch at noon"
    assert _fts_hits(conn, "Correct-Horse-9") == 0


def test_v38_is_idempotent_and_leaves_clean_rows_alone(conn):
    clean = _old_row(conn, "keyboard_chunk", "plain notes about tokens and passwords policy")
    dirty = _old_row(conn, "zsh_history", "DB_PASSWORD=Sup3rS3cret!")
    migrate_v38(conn)
    conn.commit()
    after = _row(conn, dirty)[0]
    migrate_v38(conn)
    conn.commit()
    assert _row(conn, dirty)[0] == after
    assert _row(conn, clean)[0] == "plain notes about tokens and passwords policy"


def test_v38_redacts_bare_api_keys_already_stored_everywhere_they_landed(conn):
    """Keys pasted into AI chats (tvly-, as_sk_, sk-) were stored raw before; v38 cleans every copy."""
    tavily, as_sk, openai = "tvly-EXAMPLEexample00000", "as_sk_EXAMPLEexample00000", "sk-EXAMPLEexample0000example"
    turn = _old_row(conn, "ai_tools", f"用 {tavily} 搜一下，备用 {as_sk}，还有 {openai}")
    conn.execute(
        "INSERT INTO search_docs(ref_type, ref_id, title, body, created_at) VALUES ('raw_event', ?, ?, ?, '2026-12-01')",
        (turn, f"key {tavily}", f"body {as_sk}"),
    )
    conn.execute(
        "INSERT INTO memories(type, content, scope, source_tool, evidence_ids, buckets, content_hash, valid_from,"
        " status, created_at, confidence, source) VALUES ('fact', ?, 'global', 'agy', '[]', '[\"Work\"]', 'h1',"
        " '2026-12-01', 'active', '2026-12-01', 1.0, 'mcp')",
        (f"the tavily key is {tavily}",),
    )
    conn.execute(
        "INSERT INTO sessions(id, started_at, ended_at, app_name, primary_window_title, summary, created_at,"
        " updated_at) VALUES ('s1', '2026-12-01', '2026-12-01', 'agy', ?, ?, '2026-12-01', '2026-12-01')",
        (f"chat {as_sk}", f"pasted {tavily}"),
    )
    conn.commit()

    migrate_v38(conn)
    conn.commit()

    dump = "\n".join(
        str(v)
        for table in ("raw_events", "search_docs", "memories", "sessions")
        for row in conn.execute(f"SELECT * FROM {table}").fetchall()
        for v in tuple(row)
    )
    for secret in ("EXAMPLEexample00000", "EXAMPLEexample0000example"):
        assert secret not in dump
    assert _fts_hits(conn, "EXAMPLEexample00000") == 0
    assert "搜一下" in _row(conn, turn)[0]
