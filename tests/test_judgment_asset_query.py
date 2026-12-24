"""Frozen typed query/paging regression; no source capture or schema change."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

from penpal.mcp import auth, tools, judgment_assets as assets
from penpal.store.db import close, get_conn, init_db
from test_judgment_assets import create, listing
from test_judgment_draft import add, args_for, read

@pytest.fixture
def token(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    close()
    init_db(home / ".penpal" / "penpal.db")
    yield auth.create_grant("host", buckets=["Work"], sources=["claude_code"], operations=["read", "write"])
    close()

def compiled(token, i, text, kind="metric", source_instance=None, session=None, bucket="Work"):
    ident, event = add(i, text=text, bucket=bucket)
    if source_instance is not None:
        c = get_conn()
        c.execute("INSERT OR IGNORE INTO sources(id,type,locator,created_at) VALUES(?,?,?,?)",
                  (source_instance, "claude_code", f"synthetic://instance-{source_instance}", "2026-12-01"))
        c.execute("UPDATE raw_events SET source_id=?,metadata_json=? WHERE id=?",
                  (source_instance, json.dumps({"session_id": session}), event))
        c.commit()
    ev = read(token, ident)["evidence"]
    args = args_for(ev, quote=ev["text"], kind=kind)
    args["declared_payload"] = text
    result = create(token, args)
    assert result["status"] == "ok", result
    return result["id"], ident, event


def query(token, **kwargs):
    return assets.list_judgment_assets(token, client="host", **kwargs)


def test_frozen_saturation_and_duplicate_project_phrase(token):
    a, ea, _ = compiled(token, 1, "Atlas 覆盖率 初版：分母为所有任务")
    b, eb, _ = compiled(token, 2, "Atlas 覆盖率 修订：分母为可判定任务")
    compiled(token, 3, "Boreal 覆盖率 修订：分母为线上请求")
    for i in range(12):
        compiled(token, i+4, f"Fresh{i} 覆盖率：新项目的无关指标")
    legacy = listing(token, kind="metric")
    assert legacy["has_more"] and not {a,b} & {x["id"] for x in legacy["assets"]}
    found = query(token, kind="metric", keywords=["Atlas","覆盖率"])
    assert found["status"] == "ok" and found["scan_complete"] and not found["has_more"]
    assert {x["anchor"]["evidence_id"] for x in found["assets"]} == {ea,eb}
    assert all(x["match_basis"] == "host_declared_payload_literal" for x in found["assets"])
    aa, _, _ = compiled(token, 20, "Atlas 门禁：先核实证据再执行", "judgment")
    compiled(token, 21, "Boreal 门禁：先核实证据再执行", "judgment")
    assert [x["id"] for x in query(token, kind="judgment", keywords=["Atlas","门禁"])["assets"]] == [aa]


def test_uncompiled_atomic_fallback(token):
    ident, _ = add(1, text="Atlas 回归阈值：确保90%覆盖")
    got = query(token, kind="metric", keywords=["Atlas","回归阈值"])
    assert got["assets"] == [] and got["scan_complete"]
    assert "raw history" in got["scope_notice"]
    raw = tools.search_context(token, ["Atlas","回归阈值"], limit=10, client="host")
    assert ident in [r.get("evidence_id") for r in raw["results"]]
    assert "90%" in read(token,ident)["evidence"]["text"]


def test_cursor_pages_filter_mismatch_and_mutation(token):
    entries=[compiled(token,i,f"Atlas metric {i}") for i in range(1,6)]
    first=query(token,kind="metric",keywords=[],limit=2)
    assert len(first["assets"])==2 and first["has_more"] and not first["scan_complete"]
    cur=first["next_cursor"]
    assert cur.startswith("cur_") and len(cur)==68
    assert query(token,kind="metric",keywords=["Atlas"],limit=2,cursor=cur)=={"status":"invalid_cursor"}
    second=query(token,kind="metric",keywords=[],limit=2,cursor=cur)
    third=query(token,kind="metric",keywords=[],limit=2,cursor=second["next_cursor"])
    ids=[x["id"] for page in (first,second,third) for x in page["assets"]]
    assert len(ids)==len(set(ids))==5 and set(ids)=={x[0] for x in entries}
    assert third["scan_complete"] and not third["has_more"] and "next_cursor" not in third
    last_id=first["assets"][-1]["id"]
    event=next(e[2] for e in entries if e[0]==last_id)
    c=get_conn()
    c.execute("UPDATE raw_events SET content_text=content_text||' changed' WHERE id=?",(event,))
    c.commit()
    assert query(token,kind="metric",keywords=[],limit=2,cursor=cur)=={"status":"invalid_cursor"}
    assert query(token,cursor="cur_"+"0"*64)=={"status":"invalid_cursor"}


def test_budget_empty_incomplete_then_resume(token, monkeypatch):
    old, _, _ = compiled(token,1,"Atlas target metric")
    for i in range(2,7):
        compiled(token,i,f"Fresh{i} distractor metric")
    monkeypatch.setattr(assets,"MAX_SCAN",3)
    page=query(token,kind="metric",keywords=["target"],limit=2)
    assert page["assets"]==[] and page["has_more"] and not page["scan_complete"]
    assert page["incomplete_reason"]=="authorized_scan_budget"
    nxt=query(token,kind="metric",keywords=["target"],limit=2,cursor=page["next_cursor"])
    assert [a["id"] for a in nxt["assets"]]==[old] and nxt["scan_complete"]


def test_hidden_twins_cursor_grant_rebucket_revoke(token):
    first, _, _ = compiled(token,1,"Atlas metric earlier")
    second, _, event = compiled(token,2,"Atlas metric later")
    now=datetime.now(timezone.utc)
    opts={"kind":"metric","keywords":[],"limit":1,"start":(now-timedelta(days=1)).isoformat(),"end":(now+timedelta(days=1)).isoformat()}
    base=query(token,**opts)
    private=auth.create_grant("host",buckets=["Private"],sources=["claude_code"],operations=["read","write"])
    compiled(private,3,"Private canary metric",bucket="Private")
    assert query(token,**opts)==base
    assert "Private canary" not in json.dumps(base)
    same_scope=auth.create_grant("host",buckets=["Work"],sources=["claude_code"],operations=["read","write"])
    assert query(same_scope,**opts,cursor=base["next_cursor"])=={"status":"invalid_cursor"}
    c=get_conn()
    c.execute("UPDATE raw_events SET bucket='Private' WHERE id=?",(event,));c.commit()
    assert query(token,**opts,cursor=base["next_cursor"])=={"status":"invalid_cursor"}
    assert [x["id"] for x in query(token,**opts)["assets"]]==[first]
    auth.revoke_token(token)
    assert query(token,**opts,cursor=base["next_cursor"])==tools.permission_denied()


def test_exact_stored_context_filter(token):
    a,_,_=compiled(token,1,"Atlas target metric",source_instance=1,session="same")
    compiled(token,2,"Atlas other instance metric",source_instance=2,session="same")
    compiled(token,3,"Atlas unknown context metric")
    r=query(token,kind="metric",keywords=["Atlas"],anchor_source="claude_code",
            anchor_session={"source_instance_id":1,"session_id":"same"})
    assert [x["id"] for x in r["assets"]]==[a]
    assert r["assets"][0]["anchor"]["source_context"]=={"source_instance_id":1,"session_id":"same"}
    assert query(token,anchor_source="codex_cli",keywords=[])["assets"]==[]
    assert query(token,anchor_session={"source_instance_id":1,"session_id":"same"})=={"status":"invalid_argument"}


def test_actual_stdio_query_cursor(token):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    a,_,_=compiled(token,1,"Atlas target metric one")
    b,_,_=compiled(token,2,"Atlas target metric two")
    compiled(token,3,"Boreal unrelated metric")
    async def exercise():
        params=StdioServerParameters(command=sys.executable,args=[
            "-c","from penpal.cli import main; main(args=['mcp','serve','--experimental-judgment-assets'])"
        ],env={**os.environ,"PENPAL_TOKEN":token,"PENPAL_CLIENT":"host"})
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as client:
                await client.initialize()
                args={"kind":"metric","keywords":["Atlas","target"],"limit":1}
                async def call(args):
                    return json.loads((await client.call_tool("list_judgment_assets",args)).content[0].text)
                p=await call(args)
                assert p["assets"][0]["id"]==b and p["has_more"]
                q=await call({**args,"cursor":p["next_cursor"]})
                assert q["assets"][0]["id"]==a and q["scan_complete"]
    asyncio.run(asyncio.wait_for(exercise(),10))


def test_cursor_expiry_eviction_and_late_revoke(token, monkeypatch):
    for i in range(1,4):
        compiled(token,i,f"Atlas metric {i}")
    ticks=[100.0]
    monkeypatch.setattr(assets,"monotonic",lambda:ticks[0])
    monkeypatch.setattr(assets,"MAX_CURSORS",1)
    one=query(token,kind="metric",keywords=[],limit=1)
    two=query(token,kind="metric",keywords=["Atlas"],limit=1)
    assert query(token,kind="metric",keywords=[],limit=1,cursor=one["next_cursor"])=={"status":"invalid_cursor"}
    ticks[0]+=assets.CURSOR_TTL_SECONDS+1
    assert query(token,kind="metric",keywords=["Atlas"],limit=1,cursor=two["next_cursor"])=={"status":"invalid_cursor"}
    original=assets.audit.record
    def late(**kwargs):
        original(**kwargs)
        if kwargs["tool"]==assets.LIST and kwargs["allowed"]:
            auth.revoke_token(token)
    monkeypatch.setattr(assets.audit,"record",late)
    assert query(token,kind="metric",keywords=[],limit=1)==tools.permission_denied()


def test_source_registry_mismatch_is_unknown_context(token):
    a,_,_=compiled(token,1,"Atlas metric",source_instance=1,session="same")
    conn=get_conn()
    conn.execute("UPDATE sources SET type='other' WHERE id=1")
    conn.commit()
    r=query(token,kind="metric",keywords=["Atlas"])
    assert r["assets"][0]["id"]==a
    assert r["assets"][0]["anchor"]["source_context"]=={"status":"unknown"}
    assert query(token,kind="metric",keywords=["Atlas"],anchor_source="claude_code",
                 anchor_session={"source_instance_id":1,"session_id":"same"})["assets"]==[]
