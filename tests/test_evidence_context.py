"""get_evidence full text and same-conversation context (caller requirement R05)."""
import json

import pytest

from penpal.mcp import auth, tools
from penpal.store.db import close, get_conn, init_db
from penpal.store.models import RawEvent
from penpal.store.repository import insert_raw_event
from penpal.store.sync_repo import add_evidence


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    close()
    init_db(tmp_path / "t.db")
    yield get_conn()
    close()


def _turn(n, session, bucket, text, source="claude_code"):
    eid = insert_raw_event(RawEvent(
        source=source, event_type="semantic_event", ts_start=f"2026-11-02T09:{n:02d}:00+00:00", content_text=text,
        content_hash=f"h{n}-{session}", bucket=bucket, metadata_json=json.dumps({"session_id": session})))
    add_evidence(eid, f"/nowhere/{session}.jsonl", n, None)
    return get_conn().execute("SELECT id FROM evidence WHERE event_id = ?", (eid,)).fetchone()[0]


def test_context_stays_inside_session_and_scope(db):
    _turn(1, "s1", "Work", "first turn")
    _turn(2, "s1", "Private", "PRIVATE-TURN in the same session")
    middle = _turn(3, "s1", "Work", "middle turn " + "x" * 600 + " TAIL")
    _turn(4, "s2", "Work", "other session turn")
    _turn(5, "s1", "Work", "last turn")
    token = auth.create_grant("host", buckets=["Work"])
    resp = tools.get_evidence(token, f"evd_{middle}", True, 3, client="host")
    blob = json.dumps(resp, ensure_ascii=False)
    assert resp["evidence"]["text"].endswith("TAIL") and "TAIL" not in resp["evidence"]["excerpt"]
    assert [c["text"] for c in resp["evidence"]["context"]] == ["first turn", "last turn"]
    assert [c["offset"] for c in resp["evidence"]["context"]] == [-1, 1]
    assert "PRIVATE-TURN" not in blob and "other session" not in blob


def test_no_session_means_empty_context(db):
    eid = insert_raw_event(RawEvent(source="zsh_history", event_type="semantic_event", ts_start="2026-11-02T09:00:00+00:00",
                                    content_text="git status", content_hash="z1", bucket="Work"))
    add_evidence(eid, "/nowhere/zsh", 1, None)
    ev = get_conn().execute("SELECT id FROM evidence WHERE event_id = ?", (eid,)).fetchone()[0]
    token = auth.create_grant("host", buckets=["Work"])
    assert tools.get_evidence(token, f"evd_{ev}", False, 5, client="host")["evidence"]["context"] == []


@pytest.mark.parametrize("full, turns", [("yes", 0), (False, -1), (False, 11), (False, True), (False, 1.5)])
def test_bad_arguments(db, full, turns):
    token = auth.create_grant("host", buckets=["Work"])
    assert tools.get_evidence(token, "evd_1", full, turns, client="host")["status"] == "invalid_argument"
