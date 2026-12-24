"""R12: search_context returns compact results by default; verbose=true returns the full record.
Synthetic data only."""
from __future__ import annotations

import pytest

from mcp_helpers import client_of
from penpal.mcp import auth, tools
from penpal.store.db import close, init_db
from penpal.store.models import RawEvent
from penpal.store.repository import insert_raw_event


@pytest.fixture
def token(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    close()
    init_db(tmp_path / "c.db")
    insert_raw_event(RawEvent(source="claude_code", event_type="semantic_event", ts_start="2026-05-01T09:00:00+00:00",
                              content_text="visa checklist 签证材料", content_hash="h1", bucket="Work"))
    yield auth.create_grant("host", buckets=["Work"])
    close()


def _search(token, **kwargs):
    return tools.search_context(token, ["visa"], client=client_of(token), **kwargs)


def test_default_is_compact_and_verbose_restores_every_field(token) -> None:
    compact = _search(token)
    full = _search(token, verbose=True)
    hit, whole = compact["results"][0], full["results"][0]
    for key in ("id", "snippet", "occurred_at", "source", "bucket", "evidence_id", "match", "authority"):
        assert hit[key] == whole[key]
    for key in ("match_reason", "first_seen", "last_seen", "occurrences", "also_seen_in"):
        assert key not in hit and key in whole
    assert set(compact["coverage"]) <= {"partial", "unavailable_sources", "capture_completeness", "source_health_scope"}
    assert "by_source" in full["coverage"]


def test_compact_keeps_fields_that_carry_news() -> None:
    folded = {"id": "evt_1", "snippet": "x", "source": "window", "occurrences": 3, "first_seen": "a", "last_seen": "b",
              "also_seen_in": ["chrome_history"], "evidence_available": False, "match_reason": "m",
              "tool": "opencode"}
    out = tools._compact_result(folded)
    assert out["occurrences"] == 3 and out["first_seen"] == "a" and out["last_seen"] == "b"
    assert out["also_seen_in"] == ["chrome_history"] and out["evidence_available"] is False
    assert out["tool"] == "opencode" and "match_reason" not in out
    assert "tool" not in tools._compact_result({"id": "evt_2", "source": "claude_code", "tool": "claude_code"})


def test_compact_cuts_long_memory_detail_and_says_so() -> None:
    mem = {"id": "mem_1", "kind": "memory", "content": "c", "detail": "d" * 2000, "evidence_ids": []}
    out = tools._compact_result(mem)
    assert len(out["detail"]) == tools.COMPACT_DETAIL_CHARS and out["detail_truncated"] is True
    assert out["evidence_ids"] == []
    short = tools._compact_result({**mem, "detail": "short"})
    assert short["detail"] == "short" and "detail_truncated" not in short


def test_verbose_must_be_boolean(token) -> None:
    assert _search(token, verbose="yes")["status"] == "invalid_argument"
