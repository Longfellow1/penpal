"""get_project_brief: cold-start pack for one project (caller requirement R06)."""
import json

import pytest

from penpal.mcp import auth, brief, memory_tools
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


def _row(n, text, project="atlas", bucket="Work"):
    eid = insert_raw_event(RawEvent(
        source="claude_code", event_type="semantic_event", ts_start=f"2026-11-02T09:{n:02d}:00+00:00",
        content_text=text, content_hash=f"h{n}", bucket=bucket, metadata_json=json.dumps({"project": project})))
    add_evidence(eid, f"/nowhere/{n}.jsonl", n, None)


def _memory(token, client, content, mtype="decision", bucket="Work", confirm=False):
    out = memory_tools.commit_memory(token, [{"type": mtype, "scope": "project", "project": "atlas", "bucket": bucket,
                                              "content": content, "acknowledge_conflicts": True}], client=client)
    mid = int(out["items"][0]["id"][4:])
    if confirm:
        get_conn().execute("UPDATE memories SET confirmed_at = '2026-11-02T10:00:00+00:00' WHERE id = ?", (mid,))
        get_conn().commit()


def test_four_sections_from_scope_only(db):
    writer = auth.create_grant("w", buckets=["Work", "Private"], operations=("read", "write"))
    _memory(writer, "w", "keep the search API read-only", confirm=True)
    _memory(writer, "w", "PRIVATE-RED-LINE never visible", bucket="Private", confirm=True)
    _memory(writer, "w", "parser rewrite is half done", mtype="fact")
    _row(1, "design notes in docs/atlas/design.md and https://example.com/atlas")
    _row(2, "TODO: wire the brief into the HUD")
    _row(3, "PRIVATE-ROW TODO https://private.example/secret", bucket="Private")
    _row(4, "unrelated project row", project="other")
    token = auth.create_grant("host", buckets=["Work"])
    resp = brief.get_project_brief(token, "atlas", client="host")
    blob = json.dumps(resp, ensure_ascii=False)
    assert resp["status"] == "ok" and resp["project"] == "atlas" and resp["truncated"] is False
    assert [r["text"] for r in resp["red_lines"]] == ["keep the search API read-only"]
    assert resp["red_lines"][0]["authority"] == "user_confirmed"
    assert resp["mainline"][0]["text"] == "parser rewrite is half done"
    assert [o["text"] for o in resp["open_items"]] == ["TODO: wire the brief into the HUD"]
    assert {d["value"] for d in resp["doc_links"]} == {"docs/atlas/design.md", "https://example.com/atlas"}
    assert all(o["evidence_id"].startswith("evd_") for o in resp["open_items"])
    assert "PRIVATE" not in blob and "private.example" not in blob and "unrelated" not in blob


def test_brief_stays_under_budget(db):
    for n in range(40):
        _row(n, f"TODO item {n} " + "y" * 180 + f" docs/part{n}/notes.md")
    resp = brief.get_project_brief(auth.create_grant("host", buckets=["Work"]), "atlas", client="host")
    sections = {s: resp[s] for s in brief.SECTIONS}
    assert len(json.dumps(sections, ensure_ascii=False)) <= brief.BRIEF_CHARS
    assert resp["truncated"] is True and resp["open_items"] and resp["doc_links"] and resp["mainline"]


def test_out_of_scope_project_reads_as_missing(db):
    _row(1, "only private rows here", project="secret", bucket="Private")
    token = auth.create_grant("host", buckets=["Work"])
    hidden = brief.get_project_brief(token, "secret", client="host")
    missing = brief.get_project_brief(token, "nothing-by-this-name", client="host")
    assert hidden == missing and hidden["status"] == "not_found"


@pytest.mark.parametrize("bad", ["", "   ", "x" * 201, 7, None, ["atlas"]])
def test_bad_project_argument(db, bad):
    token = auth.create_grant("host", buckets=["Work"])
    assert brief.get_project_brief(token, bad, client="host")["status"] in ("invalid_argument", "not_found")


def test_denied_without_grant(db):
    assert brief.get_project_brief("kp_nope", "atlas", client="host")["status"] == "permission_denied"


def test_live_handoff_leads_mainline_and_expired_one_is_gone(db):
    writer = auth.create_grant("w", buckets=["Work"], operations=("read", "write"))
    _memory(writer, "w", "parser rewrite is half done", mtype="fact")
    _memory(writer, "w", "handoff: next do the HUD wiring", mtype="active_handoff")
    token = auth.create_grant("host", buckets=["Work"])
    lead = brief.get_project_brief(token, "atlas", client="host")["mainline"][0]
    assert lead["type"] == "active_handoff" and "expires_at" in lead
    get_conn().execute("UPDATE memories SET valid_from = '2026-01-01T00:00:00+00:00' WHERE type = 'active_handoff'")
    get_conn().commit()
    texts = [m["text"] for m in brief.get_project_brief(token, "atlas", client="host")["mainline"]]
    assert "handoff: next do the HUD wiring" not in texts
