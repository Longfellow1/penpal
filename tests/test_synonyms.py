"""Chinese / English synonym groups in search (caller requirement R10)."""
import pytest

from penpal.search.engine import keyword_in_scope, search_events
from penpal.search.synonyms import _GROUPS, expand
from penpal.store.db import close, get_conn, init_db
from penpal.store.models import RawEvent
from penpal.store.repository import insert_raw_event


def test_expand_is_exact_and_symmetric():
    assert expand("回滚") == ["回滚", "rollback", "roll back"]
    assert expand("Rollback") == ["Rollback", "回滚", "roll back"]
    assert expand("rollbacks") == ["rollbacks"]  # whole keyword only
    assert expand("context") == ["context"]


def test_groups_hold_no_short_english_form():
    assert all(len(w) >= 4 for group in _GROUPS for w in group if w.isascii())


@pytest.fixture
def db(tmp_path):
    close()
    init_db(tmp_path / "t.db")
    yield get_conn()
    close()


def _row(n, text, bucket="Work"):
    return insert_raw_event(RawEvent(source="claude_code", event_type="semantic_event",
                                     ts_start=f"2026-11-02T09:{n:02d}:00+00:00", content_text=text,
                                     content_hash=f"h{n}", bucket=bucket))


def test_search_finds_the_other_language(db):
    zh = _row(1, "回滚步骤确认：先停服务，再用备份覆盖")
    en = _row(2, "the context engine design review is on Thursday")
    _row(3, "回滚 secret note", bucket="Private")
    hits = search_events(["rollback"], buckets=["Work"])
    assert [h["id"] for h in hits] == [zh] and hits[0]["matched_terms"] == ["rollback"]
    assert "回滚" in hits[0]["snippet"]
    assert [h["id"] for h in search_events(["上下文引擎"], buckets=["Work"])] == [en]
    assert keyword_in_scope("rollback", buckets=["Work"]) and not keyword_in_scope("rollback", buckets=["Personal"])


def test_exact_keyword_still_counts_once(db):
    both = _row(1, "rollback plan: 回滚 first")
    hits = search_events(["rollback", "plan"], buckets=["Work"])
    assert hits[0]["id"] == both and hits[0]["matched"] == 2 and hits[0]["keyword_count"] == 2
