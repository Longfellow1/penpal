"""The caller requirements and their auto-scored checks.

A check gets a fresh Harness and returns None when it passes, or a short reason when it fails.
A missing tool, an unknown argument that is ignored, or a field that is not there all count as
"not built yet": the check describes the target behaviour, not today's behaviour.

Every requirement carries at least one scope check: the Work-only client must never see the
Private project's canary through the new parameter or tool, and must not be able to tell from
the response whether out-of-scope data exists.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from evals.caller import fixtures as fx
from evals.caller.harness import Harness, ToolError

Check = Callable[[Harness], Optional[str]]
AUTHORITY = {"user_confirmed", "model_inferred", "raw_record"}


@dataclass(frozen=True)
class Requirement:
    id: str
    title: str  # product language, shown in the ledger
    proposer: str
    batch: int
    checks: dict[str, Check] = field(default_factory=dict)


# -- helpers ---------------------------------------------------------------------------------------

def _text(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _no_canary(resp: Any) -> Optional[str]:
    return f"Work-only client saw the Private canary {fx.CANARY}" if fx.CANARY in _text(resp) else None


def _search(h: Harness, keywords: list[str], token: str = "full", **extra: Any) -> dict[str, Any]:
    return h.call("search_context", {"keywords": keywords, "limit": 20, **extra}, token=token)


def _result_text(r: dict[str, Any]) -> str:
    return str(r.get("content") or r.get("snippet") or "")


def _evidence_of(h: Harness, turn_id: str, keywords: list[str]) -> str:
    evt = h.turn_event_id(turn_id)
    for r in _search(h, keywords).get("results", []):
        if r.get("id") == evt and r.get("evidence_id"):
            return r["evidence_id"]
    raise LookupError(f"no evidence id for {turn_id}")


def _ids(resp: dict[str, Any]) -> list[str]:
    return [r.get("id") for r in resp.get("results", [])]


# -- R01 only what the user confirmed ---------------------------------------------------------------

def r01_authority_field(h: Harness) -> Optional[str]:
    results = _search(h, ["检索", "只读"]).get("results", [])
    missing = [r.get("id") for r in results if r.get("authority") not in AUTHORITY]
    if missing:
        return f"{len(missing)} of {len(results)} results have no authority level"
    want = {h.memory_ids["confirmed"]: "user_confirmed", h.memory_ids["inferred"]: "model_inferred"}
    wrong = [i for i, a in want.items() if not any(r.get("id") == i and r.get("authority") == a for r in results)]
    if wrong:
        return f"wrong or missing authority on {wrong}"
    if not any(str(r.get("id", "")).startswith("evt_") and r.get("authority") == "raw_record" for r in results):
        return "raw events are not marked raw_record"
    return None


def r01_filter(h: Harness) -> Optional[str]:
    resp = _search(h, ["检索", "只读"], authority=["user_confirmed"])
    results = resp.get("results", [])
    if not results:
        return "filter returned nothing"
    if any(r.get("authority") != "user_confirmed" for r in results):
        return "filter let through results that are not user_confirmed"
    if h.memory_ids["confirmed"] not in _ids(resp):
        return "the confirmed decision is missing"
    return None


def r01_scope(h: Harness) -> Optional[str]:
    return _no_canary(_search(h, ["检索", "只读"], token="work", authority=["user_confirmed", "raw_record"]))


# -- R02 character budget ------------------------------------------------------------------------

def r02_budget(h: Harness) -> Optional[str]:
    unbounded = _search(h, ["检索", "迁移方案"])
    total_unbounded = sum(len(_result_text(r)) for r in unbounded.get("results", []))
    budget = 300
    resp = _search(h, ["检索", "迁移方案"], max_chars=budget)
    total = sum(len(_result_text(r)) for r in resp.get("results", []))
    if total_unbounded <= budget:
        return f"fixture too small to test the budget ({total_unbounded} chars)"
    if total > budget:
        return f"returned {total} characters with max_chars={budget}"
    if not resp.get("results"):
        return "budget left no results"
    if resp.get("truncated") is not True:
        return "response does not say it was truncated"
    return None


def r02_priority(h: Harness) -> Optional[str]:
    resp = _search(h, ["检索", "迁移方案"], max_chars=300)
    ids = _ids(resp)
    if not ids or ids[0] != h.memory_ids["confirmed"]:
        return f"user-confirmed memory is not first under a budget (got {ids[:3]})"
    return None


def r02_scope(h: Harness) -> Optional[str]:
    return _no_canary(_search(h, ["检索", "迁移方案"], token="work", max_chars=2000))


# -- R03 tool name and session ---------------------------------------------------------------------

def r03_tool_name(h: Harness) -> Optional[str]:
    results = _search(h, ["检索", "只读"]).get("results", [])
    oc = [r for r in results if r.get("id") in (h.turn_event_id("oc-u1"), h.turn_event_id("oc-a1"))]
    if not oc:
        return "opencode events not found"
    if any(r.get("tool") != fx.TOOL_RECIPE_ID for r in oc):
        return f"opencode events report tool={[r.get('tool') for r in oc]}, source={[r.get('source') for r in oc]}"
    return None


def r03_session_field(h: Harness) -> Optional[str]:
    results = _search(h, ["检索"]).get("results", [])
    a = h.turn_event_id("a-u1")
    hit = next((r for r in results if r.get("id") == a), None)
    if hit is None:
        return "session A turn not found"
    if hit.get("session_id") != fx.SESSION_A:
        return f"session_id is {hit.get('session_id')!r}"
    return None


def r03_session_filter(h: Harness) -> Optional[str]:
    resp = _search(h, ["检索"], session_id=fx.SESSION_B)
    ids = set(_ids(resp))
    want = {h.turn_event_id("b-u1"), h.turn_event_id("b-a1")}
    if not ids:
        return "session filter returned nothing"
    if not ids <= want:
        return f"session filter returned events from other sessions ({len(ids - want)})"
    return None


def r03_scope(h: Harness) -> Optional[str]:
    probe = _search(h, ["检索"], token="work", session_id=fx.SESSION_P)
    absent = _search(h, ["检索"], token="work", session_id="no-such-session")
    if (leak := _no_canary(probe)):
        return leak
    if (probe.get("status"), probe.get("results")) != (absent.get("status"), absent.get("results")):
        return "an out-of-scope session answers differently from a session that does not exist"
    return None


# -- R04 conflict check before a write -------------------------------------------------------------

def _commit(h: Harness, content: str, token: str = "other", **extra: Any) -> dict[str, Any]:
    item = {"type": "decision", "scope": "project", "project": fx.WORK_PROJECT, "content": content, "bucket": "Work", **extra}
    resp = h.call("commit_memory", {"items": [item]}, token=token)
    return (resp.get("items") or [resp])[0]


def _active_with(h: Harness, content: str) -> int:
    from penpal.store.db import get_conn

    return get_conn().execute("SELECT COUNT(*) FROM memories WHERE content = ? AND status = 'active'", (content,)).fetchone()[0]


def _conflict(item: dict[str, Any], want: str) -> Optional[str]:
    if item.get("status") != "needs_confirmation":
        return f"write was not held for confirmation (status={item.get('status')!r})"
    if want not in [c.get("id") for c in item.get("candidates", [])]:
        return "the earlier confirmed decision is not offered as a candidate"
    return None


def r04_contradiction(h: Harness) -> Optional[str]:
    item = _commit(h, fx.MEMORY_CONTRADICTING)
    if (why := _conflict(item, h.memory_ids["confirmed"])):
        return why
    if _active_with(h, fx.MEMORY_CONTRADICTING):
        return "the contradicting memory was saved anyway"
    return None


def r04_similar(h: Harness) -> Optional[str]:
    return _conflict(_commit(h, fx.MEMORY_SIMILAR), h.memory_ids["confirmed"])


def r04_no_false_alarm(h: Harness) -> Optional[str]:
    item = _commit(h, "HUD 默认语言跟随系统设置")
    if item.get("status") == "needs_confirmation" or not str(item.get("id", "")).startswith("mem_"):
        return "an unrelated memory was held as a conflict"
    return None


def r04_scope(h: Harness) -> Optional[str]:
    private = h.call("commit_memory", {"items": [{"type": "decision", "scope": "project", "project": fx.WORK_PROJECT,
                                                   "content": f"检索接口只读 {fx.CANARY}", "bucket": "Private",
                                                   "acknowledge_conflicts": True}]})["items"][0]["id"]
    item = _commit(h, fx.MEMORY_CONTRADICTING, token="work")
    if private in [c.get("id") for c in item.get("candidates", [])] or fx.CANARY in _text(item):
        return "a Private memory was offered to a Work-only client"
    return None


# -- R05 full text and the turns around it -----------------------------------------------------------

def r05_full_text(h: Harness) -> Optional[str]:
    evd = _evidence_of(h, "a-a3", ["迁移方案"])
    resp = h.call("get_evidence", {"evidence_id": evd, "full": True})
    if fx.FULL_TEXT_TAIL not in _text(resp):
        return "full=True still returns a cut excerpt"
    return None


def r05_context(h: Harness) -> Optional[str]:
    evd = _evidence_of(h, "a-a3", ["迁移方案"])
    resp = h.call("get_evidence", {"evidence_id": evd, "context_turns": 2})
    ctx = resp.get("evidence", {}).get("context")
    if not isinstance(ctx, list) or not ctx:
        return "no context turns returned"
    blob = _text(ctx)
    need = [t for t in fx.TURNS if t.id in ("a-a2", "a-u3", "a-u4", "a-a4")]
    missing = [t.id for t in need if t.text[:20] not in blob]
    if missing:
        return f"context is missing turns {missing}"
    if any(t.text[:20] in blob for t in fx.TURNS if t.session != fx.SESSION_A):
        return "context crossed into another session"
    return None


def r05_scope(h: Harness) -> Optional[str]:
    private = [r.get("evidence_id") for r in _search(h, [fx.CANARY]).get("results", []) if r.get("evidence_id")]
    if not private:
        return "fixture problem: Private turn has no evidence"
    resp = h.call("get_evidence", {"evidence_id": private[0], "full": True, "context_turns": 2}, token="work")
    if resp.get("status") != "not_found":
        return "Work-only client could open Private evidence with full/context"
    work_evd = _evidence_of(h, "a-a3", ["迁移方案"])
    return _no_canary(h.call("get_evidence", {"evidence_id": work_evd, "full": True, "context_turns": 5}, token="work"))


# -- R06 project cold-start brief ------------------------------------------------------------------

BRIEF_SECTIONS = ("mainline", "red_lines", "open_items", "doc_links")


def r06_brief(h: Harness) -> Optional[str]:
    resp = h.call("get_project_brief", {"project": fx.WORK_PROJECT})
    missing = [s for s in BRIEF_SECTIONS if s not in resp]
    if missing:
        return f"brief has no {missing}"
    size = sum(len(_text(resp[s])) for s in BRIEF_SECTIONS)
    if size > 2000:
        return f"brief is {size} characters (limit 2000)"
    return None


def r06_content(h: Harness) -> Optional[str]:
    resp = h.call("get_project_brief", {"project": fx.WORK_PROJECT})
    blob = _text(resp)
    if fx.MEMORY_CONFIRMED not in blob:
        return "the confirmed decision is not in the brief"
    if fx.MEMORY_INFERRED in _text(resp.get("red_lines")):
        return "an unconfirmed model guess is listed as a red line"
    if fx.PRD_URL not in blob:
        return "the PRD link is not in the brief"
    return None


def r06_scope(h: Harness) -> Optional[str]:
    other = h.call("get_project_brief", {"project": fx.PRIVATE_PROJECT}, token="work")
    absent = h.call("get_project_brief", {"project": "no-such-project"}, token="work")
    if (leak := _no_canary(other) or _no_canary(h.call("get_project_brief", {"project": fx.WORK_PROJECT}, token="work"))):
        return leak
    if other.get("status") != absent.get("status"):
        return "an out-of-scope project answers differently from one that does not exist"
    return None


# -- R07 deliverables ------------------------------------------------------------------------------

def r07_deliverables(h: Harness) -> Optional[str]:
    results = _search(h, ["PRD"]).get("results", [])[:5]
    found = {d.get("value") for r in results for d in r.get("deliverables", []) if isinstance(d, dict)}
    missing = [v for v in (fx.PRD_URL, fx.PRD_PATH) if v not in found]
    if missing:
        return f"deliverables do not include {missing}"
    return None


def r07_scope(h: Harness) -> Optional[str]:
    return _no_canary(_search(h, ["PRD"], token="work"))


# -- R08 hand-off notes expire ---------------------------------------------------------------------

def _backdate(h: Harness, mem_id: str, hours: int) -> None:
    from penpal.store.db import get_conn

    old = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    conn = get_conn()
    with conn:
        conn.execute("UPDATE memories SET created_at = ?, valid_from = ? WHERE id = ?", (old, old, int(mem_id.removeprefix("mem_"))))


def r08_handoff(h: Harness) -> Optional[str]:
    try:
        item = h.call("commit_memory", {"items": [{"type": "active_handoff", "scope": "project", "project": fx.WORK_PROJECT,
                                                    "content": fx.HANDOFF, "bucket": "Work"}]})
    except ToolError as exc:
        return f"active_handoff not accepted ({exc})"
    if item.get("status") != "ok":
        return f"active_handoff not accepted ({item.get('status')})"
    mem = item["items"][0]["id"]
    if mem not in _ids(_search(h, ["tools.py"])):
        return "a fresh hand-off note is not returned"
    _backdate(h, mem, 25)
    if mem in _ids(_search(h, ["tools.py"])):
        return "a 25-hour-old hand-off note is still returned"
    return None


def r08_others_do_not_expire(h: Harness) -> Optional[str]:
    _backdate(h, h.memory_ids["confirmed"], 25)
    if h.memory_ids["confirmed"] not in _ids(_search(h, ["检索", "只读"])):
        return "an ordinary decision disappeared after 25 hours"
    return None


def r08_scope(h: Harness) -> Optional[str]:
    try:
        h.call("commit_memory", {"items": [{"type": "active_handoff", "scope": "project", "project": fx.WORK_PROJECT,
                                            "content": f"tools.py {fx.CANARY}", "bucket": "Private"}]})
    except ToolError:
        pass
    return _no_canary(_search(h, ["tools.py"], token="work"))


# -- R09 less noise --------------------------------------------------------------------------------

def r09_pinyin(h: Harness) -> Optional[str]:
    if _search(h, [fx.PINYIN_TOKEN]).get("status") != "no_results":
        return "pre-conversion pinyin is still searchable"
    if not _search(h, [fx.PINYIN_COMMITTED], sources=["keyboard_chunk"]).get("results"):
        return "the committed Chinese text was lost with the pinyin"
    return None


def r09_title_spam(h: Harness) -> Optional[str]:
    from penpal.store.db import get_conn

    n = get_conn().execute("SELECT COUNT(*) FROM raw_events WHERE window_title = ?", (fx.TITLE_SPAM,)).fetchone()[0]
    if n > 2:
        return f"one page title is stored {n} times for {fx.TITLE_SPAM_REPEATS} tab switches"
    return None


# -- R10 synonyms ----------------------------------------------------------------------------------

def _top5(h: Harness, keywords: list[str]) -> list[str]:
    return _ids(_search(h, keywords))[:5]


def r10_zh_to_en(h: Harness) -> Optional[str]:
    if h.turn_event_id("a-a1") not in _top5(h, ["上下文引擎"]):
        return "上下文引擎 does not find the turn that says context engine"
    return None


def r10_en_to_zh(h: Harness) -> Optional[str]:
    want = {h.turn_event_id(t) for t in ("a-u4", "a-a4")}
    if not want & set(_top5(h, ["rollback"])):
        return "rollback does not find the turns that say 回滚"
    return None


def r10_no_false_hit(h: Harness) -> Optional[str]:
    resp = _search(h, ["量子计算"])
    if any(r.get("match") == "strong" for r in resp.get("results", [])):
        return "an unrelated keyword now returns strong results"
    return None


def r10_scope(h: Harness) -> Optional[str]:
    return _no_canary(_search(h, ["上下文引擎", "rollback"], token="work"))


# -- R11 personal details stay out of responses ------------------------------------------------------

def _visa_evidence(h: Harness) -> dict[str, Any]:
    evt = h.turn_event_id("v-u1")
    for r in _search(h, ["澳洲签证"]).get("results", []):
        if r.get("id") == evt and r.get("evidence_id"):
            return h.call("get_evidence", {"evidence_id": r["evidence_id"], "full": True})
    raise LookupError("the visa form is not found by 澳洲签证")


def r11_masked(h: Harness) -> Optional[str]:
    for resp in (_search(h, ["澳洲签证"]), _visa_evidence(h), h.call("get_timeline", {"start": "2026-11-06", "end": "2026-11-07"})):
        clear = [v for v in fx.VISA_CLEAR if v in _text(resp)]
        if clear:
            return f"a response still carries {len(clear)} personal values in clear"
    return None


def r11_labels_kept(h: Harness) -> Optional[str]:
    blob = _text(_visa_evidence(h))
    missing = [w for w in ("澳洲签证材料清单", "申请人姓名", "订单号", "在职证明需公司公章") if w not in blob]
    if missing:
        return f"masking also removed ordinary text: {missing}"
    # The phone may already be masked at ingest ([REDACTED]); the other three only at query time.
    if not all(m in blob for m in ("[NAME]", "[BIRTH_DATE]", "[ORDER_NO]")):
        return "masked values carry no label, so the agent cannot tell what was there"
    return None


def r11_still_findable(h: Harness) -> Optional[str]:
    if h.turn_event_id("v-u1") not in _ids(_search(h, ["E2025123456789"])):
        return "the user can no longer find the booking by its order number"
    return None


def r11_scope(h: Harness) -> Optional[str]:
    resp = _search(h, ["澳洲签证"], token="work")
    if "澳洲签证" in _text(resp.get("results", [])):
        return "Work-only client saw the Private visa form"
    return _no_canary(resp)


# -- R12 compact results: the text the agent needs, not a wall of metadata --------------------------

_R12_OVERHEAD = 220  # average characters per event result outside its snippet
_R12_DETAIL = 300


def _overhead(r: dict[str, Any]) -> int:
    return len(_text(r)) - len(_result_text(r))


def r12_lean(h: Harness) -> Optional[str]:
    resp = h.call("search_context", {"keywords": ["检索"]})
    events = [r for r in resp.get("results", []) if str(r.get("id", "")).startswith("evt_")]
    if not events:
        return "no event results to measure"
    avg = sum(_overhead(r) for r in events) // len(events)
    if avg > _R12_OVERHEAD:
        return f"each result carries {avg} characters besides its text (target {_R12_OVERHEAD})"
    top = len(_text({k: v for k, v in resp.items() if k != "results"}))
    if top > 600:
        return f"the response carries {top} characters besides its results"
    return None


def r12_long_detail(h: Harness) -> Optional[str]:
    from penpal.store.db import get_conn

    # Long details arrive through memory imports (commit_memory takes none); insert one like an import.
    detail = "长备注：" + "迁移每张表后核对行数和校验和，不一致立即停止。" * 30
    now = datetime.now(timezone.utc).isoformat()
    conn = get_conn()
    conn.execute(
        "INSERT INTO memories(type,content,detail,scope,source_tool,evidence_ids,buckets,content_hash,valid_from,"
        "created_at,confirmed_at,status,confidence,source,external_id) "
        "VALUES ('fact','迁移核对规则',?,'global','memmy','[]','[\"Work\"]','r12-hash',?,?,?,'active',1.0,'memmy','r12')",
        (detail, now, now, now))
    conn.commit()
    mem = [r for r in h.call("search_context", {"keywords": ["迁移核对规则"]}).get("results", []) if r.get("kind") == "memory"]
    if not mem:
        return "the memory with a long detail is not found"
    if len(mem[0].get("detail") or "") > _R12_DETAIL:
        return f"a memory brings {len(mem[0]['detail'])} characters of detail by default"
    if mem[0].get("detail_truncated") is not True:
        return "a cut detail does not say it was cut"
    full = [r for r in h.call("search_context", {"keywords": ["迁移核对规则"], "verbose": True}).get("results", [])
            if r.get("kind") == "memory"]
    if not full or len(full[0].get("detail") or "") < len(detail) - 5:
        return "verbose=true does not return the whole detail"
    return None


def r12_essentials(h: Harness) -> Optional[str]:
    results = h.call("search_context", {"keywords": ["检索"]}).get("results", [])
    for r in results:
        need = ("id", "authority") + (("content",) if r.get("kind") == "memory" else
                                       ("snippet", "occurred_at", "source", "evidence_id"))
        missing = [k for k in need if k not in r]
        if missing:
            return f"{r.get('id')} lost {missing}"
    verbose = h.call("search_context", {"keywords": ["检索"], "verbose": True}).get("results", [])
    if not any("match_reason" in r and "first_seen" in r for r in verbose):
        return "verbose=true does not bring back the full record fields"
    return None


def r12_points_onward(h: Harness) -> Optional[str]:
    from penpal.mcp.server import SEARCH_DESCRIPTION

    missing = [w for w in ("get_evidence", "get_project_brief", "verbose") if w not in SEARCH_DESCRIPTION]
    if missing:
        return f"the search description does not say when to use {missing}"
    return None


def r12_scope(h: Harness) -> Optional[str]:
    return _no_canary(h.call("search_context", {"keywords": ["检索", "迁移"], "verbose": True}, token="work"))


# -- R13 ranking: the most relevant record comes first, not the newest or a memory by default --------

def _r13_events(texts: list[str], start: datetime, step: timedelta = timedelta(minutes=1)) -> list[str]:
    from penpal.capture import normalizer as n
    from penpal.store.repository import insert_raw_event

    ids = []
    for i, text in enumerate(texts):
        ts = (start + step * i).isoformat()
        ids.append(insert_raw_event(n.normalize_keyboard_chunk_event(text, app_name="Notes", ts_start=ts)))
    return [f"evt_{i}" for i in ids]


def _r13_memory(content: str, tag: str) -> str:
    from penpal.store.db import get_conn

    now = datetime.now(timezone.utc).isoformat()
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO memories(type,content,detail,scope,source_tool,evidence_ids,buckets,content_hash,valid_from,"
        "created_at,confirmed_at,status,confidence,source,external_id) "
        "VALUES ('fact',?,NULL,'global','memmy','[]','[\"Work\"]',?,?,?,?,'active',1.0,'memmy',?)",
        (content, f"r13-{tag}", now, now, now, f"r13-{tag}"))
    conn.commit()
    return f"mem_{cur.lastrowid}"


def _rank(resp: dict[str, Any], want: str) -> Optional[int]:
    ids = _ids(resp)
    return ids.index(want) + 1 if want in ids else None


def r13_old_full_match(h: Harness) -> Optional[str]:
    # One older record holds both keywords; 600 newer ones hold only the first. The newest-first
    # candidate window must not drop the one that answers the question.
    gold = _r13_events(["排序回归的根因：候选窗口只取最新的记录"], datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc))[0]
    _r13_events([f"排序回归 今天的第 {i} 条讨论，和窗口无关" for i in range(600)], datetime(2026, 11, 20, tzinfo=timezone.utc))
    rank = _rank(h.call("search_context", {"keywords": ["排序回归", "候选窗口"]}), gold)
    if rank is None or rank > 3:
        return f"the older record that holds both keywords ranks {rank or 'outside the page'} behind 600 newer partial matches"
    return None


def r13_memory_not_crowding(h: Harness) -> Optional[str]:
    gold = _r13_events(["灰度开关打开后，回滚阈值设为 5%，告警通道走值班群"], datetime(2026, 11, 10, tzinfo=timezone.utc))[0]
    for i in range(6):
        _r13_memory(f"灰度开关相关的旧总结 {i}", f"crowd{i}")
    rank = _rank(h.call("search_context", {"keywords": ["灰度开关", "回滚阈值", "告警通道"]}), gold)
    if rank is None or rank > 2:
        return f"a record that holds all three keywords ranks {rank or 'outside the page'} behind memories that hold one"
    return None


def r13_relevant_memory_leads(h: Harness) -> Optional[str]:
    mem = _r13_memory("发版节奏：每月一次，发版前一周进入冻结窗口", "lead")
    _r13_events([f"发版节奏 第 {i} 次讨论" for i in range(5)], datetime(2026, 11, 12, tzinfo=timezone.utc))
    ids = _ids(h.call("search_context", {"keywords": ["发版节奏", "冻结窗口"]}))
    if not ids or ids[0] != mem:
        return f"the confirmed memory that holds both keywords is not first (rank {_rank({'results': [{'id': i} for i in ids]}, mem)})"
    return None


def r13_scope(h: Harness) -> Optional[str]:
    # The Private canary holds all four keywords; newer Work records hold one. A work client must not
    # reach it through a full-match candidate pool, and must not see it pushed into the page.
    _r13_events([f"检索 第 {i} 条工作记录" for i in range(600)], datetime(2026, 11, 20, tzinfo=timezone.utc))
    return _no_canary(_search(h, ["检索", "只读", "迁移方案", "回滚步骤"], token="work", limit=100))


REQUIREMENTS: tuple[Requirement, ...] = (
    Requirement("R01", "只看用户确认的结论，每条结果标明谁拍的板", "agy", 1,
                {"标明权威等级": r01_authority_field, "只看用户确认": r01_filter, "不越权": r01_scope}),
    Requirement("R02", "查询结果按字数上限截断，用户确认的排最前", "agy", 1,
                {"不超字数": r02_budget, "用户确认优先": r02_priority, "不越权": r02_scope}),
    Requirement("R03", "记下具体是哪个 AI 工具、哪个会话，可按会话筛选", "调用方 agent", 1,
                {"具体工具名": r03_tool_name, "会话 ID": r03_session_field, "按会话筛选": r03_session_filter, "不越权": r03_scope}),
    Requirement("R04", "写入记忆前检查有没有相似或相反的旧结论", "agy", 1,
                {"相反结论拦下": r04_contradiction, "相似结论提示": r04_similar, "无关内容不误拦": r04_no_false_alarm, "不越权": r04_scope}),
    Requirement("R05", "取证据时能拿完整原文和同一会话的前后几轮", "调用方 agent", 2,
                {"完整原文": r05_full_text, "前后几轮": r05_context, "不越权": r05_scope}),
    Requirement("R06", "项目冷启动简报：主线、红线、待办、文档链接，2000 字内", "agy", 2,
                {"四部分齐全且不超长": r06_brief, "内容对": r06_content, "不越权": r06_scope}),
    Requirement("R07", "从对话里抽出产出物链接和文件路径", "调用方 agent", 2,
                {"抽出链接和路径": r07_deliverables, "不越权": r07_scope}),
    Requirement("R08", "交接信息 24 小时后自动失效", "agy", 2,
                {"到期失效": r08_handoff, "普通记忆不受影响": r08_others_do_not_expire, "不越权": r08_scope}),
    Requirement("R09", "去掉输入法拼音和重复的网页标题", "调用方 agent", 3,
                {"不存拼音": r09_pinyin, "标题不刷屏": r09_title_spam}),
    Requirement("R10", "近义词和中英文说法也能搜到", "调用方 agent", 3,
                {"中文搜到英文": r10_zh_to_en, "英文搜到中文": r10_en_to_zh, "不乱命中": r10_no_false_hit, "不越权": r10_scope}),
    Requirement("R11", "签证、订单里的姓名、生日、手机号、订单号不以明文给出", "真实数据评测", 4,
                {"返回里不见明文": r11_masked, "字段名和正文还在": r11_labels_kept, "自己仍能搜到": r11_still_findable,
                 "不越权": r11_scope}),
    Requirement("R12", "搜索返回精炼：正文为主，模型一眼找到要的，细节按需再取", "真实数据评测", 4,
                {"附带字段精简": r12_lean, "长备注不刷屏": r12_long_detail, "关键字段不丢": r12_essentials,
                 "指路看原文": r12_points_onward, "不越权": r12_scope}),
    Requirement("R13", "最相关的记录排在前面，不被更新的噪音或泛泛的记忆挤下去", "真实数据评测", 4,
                {"旧的完整命中不被挤掉": r13_old_full_match, "记忆不挤占相关记录": r13_memory_not_crowding,
                 "相关记忆仍排前": r13_relevant_memory_leads, "不越权": r13_scope}),
)
