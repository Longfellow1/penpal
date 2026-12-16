"""Less noise at capture (caller requirement R09): IME pinyin and repeated page titles."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from penpal.capture.ime import strip_ime_pinyin, syllable_count
from penpal.capture.normalizer import normalize_keyboard_chunk_event, normalize_window_event
from penpal.search.engine import display_text
from penpal.store.db import close, get_conn, init_db
from penpal.store.repository import WINDOW_REVISIT_GAP, insert_raw_event


@pytest.mark.parametrize("raw, kept", [
    ("jiansuojiekou检索接口 baochizhidu保持只读", "检索接口 保持只读"),
    ("ni hao你好", "你好"),
    ("xi'an西安", "西安"),
    ("context engine上下文引擎", "context engine上下文引擎"),  # English words stay
    ("banana香蕉", "banana香蕉"),            # more syllables than characters: not IME output
    ("shi是的", "shi是的"),                  # one syllable is too little evidence
    ("run git push推送", "run git push推送"),
    ("plain english only", "plain english only"),
    ("", ""),
])
def test_strip_ime_pinyin(raw, kept):
    assert strip_ime_pinyin(raw) == kept


def test_syllable_count():
    assert syllable_count("jiansuojiekou") == 4 and syllable_count("context") == 0


def test_keyboard_chunk_drops_pinyin_before_storage():
    event = normalize_keyboard_chunk_event("jiansuojiekou检索接口", app_name="Notes")
    assert event.content_text == "检索接口"


@pytest.fixture
def db(tmp_path):
    close()
    init_db(tmp_path / "t.db")
    yield get_conn()
    close()


def _visit(app, title, start, seconds=10):
    end = start + timedelta(seconds=seconds)
    return insert_raw_event(normalize_window_event("window_focus_session", app, title, None,
                                                   ts_start=start.isoformat(), ts_end=end.isoformat()))


def test_revisits_of_one_page_fold_into_one_visit(db):
    base = datetime(2026, 11, 6, 9, 0, tzinfo=timezone.utc)
    ids = {_visit("Google Chrome", "Design review - Docs", base + timedelta(seconds=20 * i)) for i in range(20)}
    other = _visit("Slack", "general", base + timedelta(seconds=5))
    assert len(ids) == 1 and other not in ids
    row = db.execute("SELECT * FROM raw_events WHERE id = ?", (ids.pop(),)).fetchone()
    meta = json.loads(row["metadata_json"])
    assert meta == {"visits": 20, "focused_seconds": 200.0}
    assert display_text({**dict(row), "occurred_at": row["ts_start"]}).endswith("| 3m")


def test_a_late_return_or_another_title_is_a_new_visit(db):
    base = datetime(2026, 11, 6, 9, 0, tzinfo=timezone.utc)
    first = _visit("Google Chrome", "Design review - Docs", base)
    later = _visit("Google Chrome", "Design review - Docs", base + WINDOW_REVISIT_GAP + timedelta(minutes=1))
    renamed = _visit("Google Chrome", "Budget - Docs", base + timedelta(minutes=1))
    assert len({first, later, renamed}) == 3


def test_retried_emission_is_not_counted_twice(db):
    base = datetime(2026, 11, 6, 9, 0, tzinfo=timezone.utc)
    first = _visit("Google Chrome", "Design review - Docs", base, seconds=60)
    again = _visit("Google Chrome", "Design review - Docs", base + timedelta(seconds=30))
    assert again == first
    assert db.execute("SELECT metadata_json FROM raw_events WHERE id = ?", (first,)).fetchone()[0] is None
