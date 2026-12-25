"""Actual two fixture source shapes; invented typed claims, no evaluator labels."""
from dataclasses import replace
import json
from pathlib import Path
import shutil
import sqlite3

import pytest

from penpal.mcp.auth import check_access, create_grant, revoke_token
from penpal.mcp.native_graph_reader_fixture import read_fixture_event
from penpal.mcp.cross_source_navigation_fixture import (
    FixturePairRegistry, IdentityClaim, declare_fixture_pair,
    read_fixture_navigation, seal_fixture_witness,
)
from penpal.sources.recipes import catalog
from penpal.sources.recipes.native_sql_graph_read_fixture import FixtureSourceReadOracle
from penpal.sources.recipes.native_jsonl_graph_fixture import JsonlFixtureRequest, open_jsonl_fixture
from penpal.store.sync_repo import ensure_source, save_cursor
from test_native_graph_reader_fixture import explicit_visibility, eid
from test_native_graph_source_recovery import setup, state
from test_native_observation_envelope import sql_session, anchor, read_oracle
from test_native_relation_store import bundle, make, msg  # noqa: F401
from test_native_sql_fixture_host import database  # noqa: F401

pytestmark = pytest.mark.usefixtures("own_db")


def claims(kind="artifact"):
    if kind=="artifact":
        left=IdentityClaim("artifact","fixture.issuer","fixture.repo","invented-document","r16")
        return left,left
    left=IdentityClaim("handoff","fixture.issuer","fixture.transfer","H17",direction="out")
    return left,replace(left,direction="in")


def arrange(sql_fixture,jsonl_fixture,left,right,*,extra="",prefix=""):
    home,db,_=sql_fixture;tool,root=jsonl_fixture
    # One explicit reviewed fixture catalog supports BOTH actual format
    # acquisition paths. The SQL schema recipe is copied byte-identically.
    shipped=Path(catalog.__file__).resolve().parent.parent/"catalog"/"opencode.toml"
    shutil.copyfile(shipped,catalog.get_default_catalog_dir()/shipped.name)
    with sqlite3.connect(db) as w:
        w.execute("UPDATE part SET data=json_set(data,'$.text',?) WHERE id='p1'",(prefix+left.span_text()+extra,))
    record=msg("a",None);record["message"]["content"]=prefix+right.span_text()+extra
    path=make(root,[record,msg("b","a")])
    c=setup()
    source=ensure_source("ai_tools",str(root.resolve()))
    cursor=ensure_source("ai_tools","fixture-jsonl@"+str(root.resolve()))
    l=sql_session(home,"ses");assert l and l.capture().status=="committed"
    r=open_jsonl_fixture(tool,tool.history[0],JsonlFixtureRequest(root,path,"s1",source,cursor,lambda:"fixture-gen"));assert r and r.capture().status=="committed"
    save_cursor(cursor,{"offset":17})
    assert l.authority.source_id!=r.authority.source_id
    lo=FixtureSourceReadOracle(l,explicit_visibility("m1","m2","p1","p2","p3"));ro=read_oracle(r)
    li=eid(c,"p1");ri=anchor(c,path)
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    c.execute("BEGIN")
    try:
        grant=check_access(token,"reader","read",conn=c).grant
        lw=seal_fixture_witness(c,grant,int(li[4:]),left,len(prefix),len(prefix)+len(left.span_text()),lo)
        rw=seal_fixture_witness(c,grant,int(ri[4:]),right,len(prefix),len(prefix)+len(right.span_text()),ro)
        assert lw and rw
    finally:c.rollback()
    assertion=declare_fixture_pair("fixture-authority-v1","A17",lw,rw)
    return c,db,path,token,li,ri,FixturePairRegistry(assertion,lo,ro)


def navigation(token,anchor_id,registry=None,client="reader"):
    return read_fixture_navigation(token,anchor_id,client=client,registry=registry)


def baseline(token,anchor_id,client="reader"):
    return read_fixture_event(token,anchor_id,client=client)


def all_state(c):
    # This includes graph, material, source lifetimes and cursor; ensure
    # existing grant, health and FTS state also do not change while reading.
    return (state(c),tuple(tuple(r) for r in c.execute("SELECT * FROM sources ORDER BY id")),
        tuple(tuple(r) for r in c.execute("SELECT * FROM native_graph_fixture_instance_pin ORDER BY 1")),
        tuple(tuple(r) for r in c.execute("SELECT * FROM access_grants ORDER BY id")),
        tuple(tuple(r) for r in c.execute("SELECT * FROM raw_events_fts ORDER BY rowid")))


@pytest.mark.parametrize("kind",["artifact","handoff"])
def test_exact_typed_pair_uses_actual_two_sources_and_no_writes(database,bundle,kind):  # noqa: F811
    c,_,_,token,li,ri,registry=arrange(database,bundle,*claims(kind))
    before=all_state(c)
    expected="references_same_artifact" if kind=="artifact" else "declared_handoff_candidate"
    for one,other in ((li,ri),(ri,li)):
        base=baseline(token,one);assert navigation(token,one)==base
        result=navigation(token,one,registry)
        assert result["navigation_state"]=="candidate" and result["relation_type"]==expected
        assert result["graph_state"]==result["completeness"]==result["author"]==result["outcome"]=="unknown"
        assert [e["evidence_id"] for e in result["evidence"]]==[one,other]
        assert all(e["membership"]=="unknown" for e in result["evidence"])
        assert result["evidence"][0]["snippet"]==base["evidence"][0]["snippet"]
        assert len(json.dumps(result,ensure_ascii=False).encode())<=6000
        assert navigation(token,one,registry)==result
    assert all_state(c)==before


@pytest.mark.parametrize("mismatch",["identity","issuer","namespace","revision","direction"])
def test_mismatched_independent_declared_claims_remain_anchor_only(database,bundle,mismatch):  # noqa: F811
    left,right=claims("handoff" if mismatch=="direction" else "artifact")
    fields={"identity":"other-document","issuer":"other-issuer","namespace":"other-repo","revision":"r17","direction":"out"}
    right=replace(right,**{mismatch:fields[mismatch]})
    c,_,_,token,li,ri,registry=arrange(database,bundle,left,right)
    before=all_state(c)
    assert navigation(token,li,registry)==baseline(token,li)
    assert navigation(token,ri,registry)==baseline(token,ri)
    assert all_state(c)==before


@pytest.mark.parametrize("change",["same_observation","wrong_revision","unrelated_identity_span","unknown_issuer"])
def test_ambiguous_or_unmatched_exact_binding_refuses_pair(database,bundle,change):  # noqa: F811
    c,_,_,token,li,ri,registry=arrange(database,bundle,*claims())
    a=registry.assertion
    if change=="same_observation":right=a.left
    elif change=="wrong_revision":right=replace(a.right,reference=replace(a.right.reference,node_revision="wrong"))
    elif change=="unrelated_identity_span":right=replace(a.right,reference=replace(a.right.reference,start=1))
    else:right=a.right
    issuer="unreviewed-issuer" if change=="unknown_issuer" else a.issuer
    registry=replace(registry,assertion=declare_fixture_pair(issuer,a.assertion_id,a.left,right))
    before=all_state(c)
    assert navigation(token,li,registry)==baseline(token,li)
    assert all_state(c)==before


def test_explicit_source_grant_and_independent_target_scope(database,bundle):  # noqa: F811
    c,_,_,token,li,ri,registry=arrange(database,bundle,*claims())
    other=create_grant("reader-other",buckets=["Work"],sources=["git_log"])
    assert navigation(other,li,registry,client="reader-other")==baseline(other,li,client="reader-other")=={"status":"not_found"}
    # Source type authorization cannot distinguish the two ai_tools fixtures.
    # Actual independent material scope still controls each endpoint.
    c.execute("UPDATE raw_events SET bucket='Private' WHERE id=(SELECT event_id FROM evidence WHERE id=?)",(int(ri[4:]),));c.commit()
    before=all_state(c)
    assert navigation(token,li,registry)==baseline(token,li)
    assert navigation(token,ri,registry)=={"status":"not_found"}
    assert all_state(c)==before


@pytest.mark.parametrize("changed",["sql_revision","jsonl_header","jsonl_missing"])
def test_independently_changed_source_observation_is_not_current_pair(database,bundle,changed):  # noqa: F811
    c,db,path,token,li,ri,registry=arrange(database,bundle,*claims())
    if changed=="sql_revision":
        with sqlite3.connect(db) as w:w.execute("UPDATE part SET time_updated=time_updated+1 WHERE id='p1'")
    elif changed=="jsonl_header":path.write_text(path.read_text().replace('"s1"','"different"',1))
    else:path.unlink()
    before=all_state(c)
    assert navigation(token,li,registry)==baseline(token,li)
    assert navigation(token,ri,registry)==baseline(token,ri)
    assert all_state(c)==before


def test_normal_append_and_capture_requires_fresh_projection_then_exact_old_ref(database,bundle):  # noqa: F811
    c,_,path,token,li,ri,registry=arrange(database,bundle,*claims())
    with path.open("a") as f:f.write(json.dumps(msg("c","b"))+"\n")
    # The stored graph no longer matches the current snapshot, so fallback.
    assert navigation(token,li,registry)==baseline(token,li)
    assert registry.right_oracle.session.capture().status=="committed"
    result=navigation(token,li,registry)
    assert [e["evidence_id"] for e in result["evidence"]]==[li,ri]
    assert not any("synthetic c" in e["snippet"] for e in result["evidence"])


def test_revoked_read_grant_and_default_disabled(database,bundle,monkeypatch):  # noqa: F811
    _,_,_,token,li,_,registry=arrange(database,bundle,*claims())
    assert revoke_token(token)==1
    assert navigation(token,li,registry)==baseline(token,li)
    monkeypatch.delenv("PENPAL_ISOLATED")
    assert navigation(token,li,registry)["status"]=="permission_denied"


def test_target_scope_exclusion_checks_before_oracles(database,bundle):  # noqa: F811
    c,_,_,token,li,ri,registry=arrange(database,bundle,*claims())
    from penpal.store.native_graph_read_types import FixtureReadOracle
    calls=[]
    class Counted(FixtureReadOracle):
        def __init__(self,oracle):self.oracle=oracle
        def __call__(self,conn,grant):calls.append(1);return self.oracle(conn,grant)
    registry=replace(registry,left_oracle=Counted(registry.left_oracle),right_oracle=Counted(registry.right_oracle))
    c.execute("UPDATE raw_events SET bucket='Private' WHERE id=(SELECT event_id FROM evidence WHERE id=?)",(int(ri[4:]),));c.commit()
    before=all_state(c)
    assert navigation(token,li,registry)==baseline(token,li)
    assert calls==[] and all_state(c)==before
    assert navigation(token,ri,registry)=={"status":"not_found"} and calls==[]


@pytest.mark.parametrize("change",["source_revision","target_scope","anchor_scope"])
def test_change_during_render_keeps_only_current_anchor(database,bundle,monkeypatch,change):  # noqa: F811
    c,db,path,token,li,ri,registry=arrange(database,bundle,*claims())
    from penpal.mcp import cross_source_navigation_fixture as nav
    original=nav._wire;done=False
    def observe(view,kind=None):
        nonlocal done
        result=original(view,kind)
        if not done and kind is not None:
            done=True
            if change=="source_revision":
                with sqlite3.connect(db) as w:w.execute("UPDATE part SET time_updated=time_updated+1 WHERE id='p1'")
            else:
                target=ri if change=="target_scope" else li
                c.execute("UPDATE raw_events SET bucket='Private' WHERE id=(SELECT event_id FROM evidence WHERE id=?)",(int(target[4:]),));c.commit()
        return result
    monkeypatch.setattr(nav,"_wire",observe)
    result=navigation(token,li,registry);assert done
    assert result==baseline(token,li)
    assert "navigation_state" not in result


def test_total_wire_budget_and_only_direct_pair(database,bundle):  # noqa: F811
    c,_,_,token,li,ri,registry=arrange(database,bundle,*claims(),extra="丰富的合成材料"*300)
    before=all_state(c)
    result=navigation(token,li,registry)
    assert result["navigation_state"]=="candidate" and result["truncated"]
    assert len(json.dumps(result,ensure_ascii=False).encode())<=6000
    assert [e["evidence_id"] for e in result["evidence"]]==[li,ri]
    # Multiple competing assertions are outside the one-pair contract.
    assert navigation(token,li,(registry,registry))==navigation(token,li)
    assert all_state(c)==before


def test_budget_cannot_emit_navigation_without_both_visible_claim_spans(database,bundle):  # noqa: F811
    _,_,_,token,li,_,registry=arrange(database,bundle,*claims(),prefix="背景材料"*900)
    # Exact span exists, but it is outside bounded two-unit on-wire excerpts.
    # No relation label/candidate is returned without its decisive proof.
    assert navigation(token,li,registry)==navigation(token,li)
