"""Personal details in visa forms, bookings and tickets never reach a Host in clear: a name, birth date
or order / booking number next to its label, and mainland mobile numbers. Stored text keeps them, so
the user's own search still finds the row; every MCP response masks them at query time."""

from __future__ import annotations

import json

import pytest

from mcp_helpers import client_of
from penpal.foundation.desensitizer import redact_personal
from penpal.mcp import auth, tools
from penpal.store.db import close, get_conn, init_db
from penpal.store.models import RawEvent
from penpal.store.repository import insert_raw_event
from penpal.store.sync_repo import add_evidence


@pytest.mark.parametrize("text, expected", [
    ("姓名：张三\n性别：男", "姓名：[NAME]\n性别：男"),
    ("申请人姓名: 李小明，护照", "申请人姓名: [NAME]，护照"),
    ("联系人：王芳 电话：13900001111", "联系人：[NAME] 电话：[PHONE]"),
    ("Surname: SMITH Given names: JOHN PAUL", "Surname: [NAME] Given names: [NAME]"),
    ("Passenger name: ZHANG/SAN MR", "Passenger name: [NAME]"),
    ("Full name: Mary Ann Lee, born", "Full name: [NAME], born"),
    ("出生日期：1990年1月2日", "出生日期：[BIRTH_DATE]"),
    ("DOB 02/03/1988", "DOB [BIRTH_DATE]"),
    ("Date of birth: 12 Mar 1985", "Date of birth: [BIRTH_DATE]"),
    ("订单号：E2025123456789", "订单号：[ORDER_NO]"),
    ("Booking reference: ABC1DE", "Booking reference: [ORDER_NO]"),
    ("PNR XKQ7TZ", "PNR [ORDER_NO]"),
    ("手机13812345678。", "手机[PHONE]。"),
    ("+86 138-1234-5678 call", "[PHONE] call"),
])
def test_labelled_personal_details_are_masked(text, expected):
    assert redact_personal(text) == expected


@pytest.mark.parametrize("text", [
    "order status: pending",       # a status word is no order number
    "full name: required field",   # lowercase value: a form hint, not a name
    "姓名是什么意思",                 # a question about the word, no field separator
    "生日快乐",
    "名字叫张三",                    # no form label: prose stays readable
    "file name: report.pdf",
    "Order #12",                   # too short to be an order number
    "commit 13812345678abc",       # digits inside a longer token are no phone
    "ts 1738123456789",            # 13-digit millisecond timestamp
])
def test_ordinary_text_is_left_alone(text):
    assert redact_personal(text) == text


def test_phone_mask_can_follow_the_privacy_flag():
    assert redact_personal("手机13812345678", phones=False) == "手机13812345678"
    assert redact_personal("姓名：张三 手机13812345678", phones=False) == "姓名：[NAME] 手机13812345678"


# ── MCP responses ────────────────────────────────────────────────────────────────────────────
VISA = ("澳洲签证材料 申请人姓名：张三 出生日期：1990-01-02 手机：13812345678 "
        "机票订单号：E2025123456789 Booking reference: ABC1DE")
CLEAR = ("张三", "1990-01-02", "13812345678", "E2025123456789", "ABC1DE")


@pytest.fixture
def db(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    init_db(tmp_path / "t.db")
    yield tmp_path
    close()
    tools.configure(mask_emails=True)


def _row(db, text):
    f = db / "agy.jsonl"
    f.write_text(text + "\n")
    rid = insert_raw_event(RawEvent(source="codex_cli", event_type="semantic_event",
                                    ts_start="2026-03-01T09:00:00+00:00", content_text=text,
                                    content_hash="visa1", bucket="Personal"))
    add_evidence(rid, str(f), 1, text)
    return rid


def test_mcp_responses_mask_personal_details_but_the_row_stays_findable(db):
    rid = _row(db, VISA)
    token = auth.create_grant("host", buckets=["Personal"])
    client = client_of(token)

    found = tools.search_context(token, ["澳洲签证"], client=client)
    assert found["status"] == "ok" and found["results"]
    evd = found["results"][0]["evidence_id"]
    line = tools.get_timeline(token, "2026-03-01", "2026-03-02", client=client)
    ev = tools.get_evidence(token, evd, client=client)
    full = tools.get_evidence(token, evd, client=client, full=True)
    assert ev["status"] == "ok" and full["status"] == "ok"

    for payload in (found, line, ev, full):
        blob = json.dumps(payload, ensure_ascii=False)
        assert not [v for v in CLEAR if v in blob], blob
    blob = json.dumps(full, ensure_ascii=False)
    assert all(m in blob for m in ("[NAME]", "[BIRTH_DATE]", "[PHONE]", "[ORDER_NO]"))

    stored = get_conn().execute("SELECT content_text FROM raw_events WHERE id = ?", (rid,)).fetchone()[0]
    assert "E2025123456789" in stored  # kept on disk: the user's own search still finds the booking


def test_phone_at_query_time_follows_config(db):
    _row(db, VISA)
    token = auth.create_grant("host", buckets=["Personal"])
    tools.configure(mask_emails=True, mask_phones=False)
    blob = json.dumps(tools.search_context(token, ["澳洲签证"], client=client_of(token)), ensure_ascii=False)
    assert "13812345678" in blob and "张三" not in blob
