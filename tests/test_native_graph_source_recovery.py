"""Fresh recovered-candidate synthetic adapter and transaction proof."""
import json
import os
import shutil
import sqlite3
from datetime import datetime,timezone

import pytest

from penpal.capture.capture_control import set_source_enabled
from penpal.sources.plugins.ai_tools import AiToolsSource
from penpal.sources.recipes.native_sql_graph_capture import GraphFixtureRequest
from penpal.sources.recipes import native_sql_graph_capture as host
from penpal.sources import native_graph_capture as atomic
from penpal.store.db import get_conn
from penpal.store.native_graph_v46 import create_graph_tables,authority_epoch,source_lifetime
from penpal.store.native_graph_forget_v46 import plan_forget,apply_forget
from penpal.store.sync_repo import save_cursor
from test_native_sql_fixture_host import PIN,database  # noqa: F401

pytestmark=pytest.mark.usefixtures("own_db")


def setup():
    c=get_conn();c.execute("BEGIN IMMEDIATE");create_graph_tables(c);c.commit()
    return c


def open_session(home,oracle=None,pin=PIN,bucket="Work"):
    adapter=AiToolsSource(use_cursor=True,env={"HOME":str(home)})
    inst=next(i for i in adapter.discover() if i.metadata["tool_id"]=="opencode" and i.metadata["history_idx"]==0)
    req=GraphFixtureRequest("opencode-v1-message-part",pin,"ses",oracle or (lambda:"external-fixture-gen"),bucket)
    return adapter,inst,adapter.open_native_graph_fixture(inst,req)


def state(c):
    tables=("raw_events","evidence","native_graph_partition","native_graph_node","native_graph_edge","native_graph_binding",
            "sync_cursors","native_graph_authority_clock","native_graph_source_lifetime")
    return {t:tuple(tuple(r) for r in c.execute(f"SELECT * FROM {t} ORDER BY 1,2")) for t in tables}


def coverage(c):
    return [r[0] for r in c.execute("SELECT coverage FROM native_graph_partition")]


def material_unchanged(c,pre):
    current=state(c)
    for t in ("raw_events","evidence","native_graph_node","native_graph_edge","native_graph_binding","sync_cursors"):
        assert current[t]==pre[t]


def test_parent_only_supersession_and_replay(database):  # noqa: F811
    home,path,_=database;c=setup()
    with sqlite3.connect(path) as w:
        w.execute("INSERT INTO message VALUES(?,?,?,?,?)",("u2","ses",1770000000000,1,
                  json.dumps({"role":"user","time":{"created":1770000000000}})))
    adapter,_,s=open_session(home)
    assert s and s.capture().status=="committed"
    first=state(c)
    assert len(first["raw_events"])==len(first["evidence"])==len(first["native_graph_binding"])==2
    assert len(first["native_graph_node"])==6 and len(first["native_graph_edge"])==4
    with sqlite3.connect(path) as w:
        w.execute("UPDATE message SET data=json_set(data,'$.parentID','u2') WHERE id='m2'")
    assert s.capture().status=="committed"
    second=state(c)
    for t in ("raw_events","evidence","native_graph_binding"):assert first[t]==second[t]
    assert first["native_graph_edge"]!=second["native_graph_edge"]
    assert s.capture().status=="committed"
    assert state(c)["raw_events"]==second["raw_events"] and not adapter._pending_cursors


@pytest.mark.parametrize("change",["root_missing","sibling","part_removed","part_changed","source_missing","replacement","generation",
                                    "drop_part","rename_partition","rename_message_data"])
def test_confirmed_stale_source_marks_prior_unknown(database,change):  # noqa: F811
    home,path,_=database;c=setup();gen=["external-a"]
    _,_,s=open_session(home,oracle=lambda:gen[0])
    assert s and s.capture().status=="committed"
    pre=state(c)
    if change=="source_missing":path.unlink()
    elif change=="replacement":
        tmp=path.with_name("replacement.tmp");shutil.copyfile(path,tmp);os.replace(tmp,path)
    elif change=="generation":
        tmp=path.with_name("backup.tmp")
        with sqlite3.connect(path) as src,sqlite3.connect(tmp) as dst:src.backup(dst)
        with sqlite3.connect(tmp) as src,sqlite3.connect(path) as dst:src.backup(dst)
        gen[0]="external-b"
    else:
        with sqlite3.connect(path) as w:
            if change=="root_missing":
                for t in ("part","message","session"):w.execute(f"DELETE FROM {t}")
            else:
                sql={
                    "sibling":"INSERT INTO session VALUES('sibling','/fixture')",
                    "part_removed":"DELETE FROM part WHERE id='p1'",
                    "part_changed":"UPDATE part SET data=json_set(data,'$.text','changed') WHERE id='p1'",
                    "drop_part":"DROP TABLE part",
                    "rename_partition":"ALTER TABLE part RENAME COLUMN session_id TO legacy_partition",
                    "rename_message_data":"ALTER TABLE message RENAME COLUMN data TO legacy_data",
                }[change]
                w.execute(sql)
    result=s.capture()
    assert result.status=="unknown" and result.reason=="invalidation_committed",result
    assert coverage(c)==["unknown"];material_unchanged(c,pre)


@pytest.mark.parametrize("fault",["exclusive_lock","root_deadline"])
def test_transient_acquisition_does_not_claim_invalidation(database,monkeypatch,fault):  # noqa: F811
    home,path,_=database;c=setup();_,_,s=open_session(home)
    assert s and s.capture().status=="committed"
    pre=state(c)
    if fault=="exclusive_lock":
        with sqlite3.connect(path) as blocker:
            blocker.execute("BEGIN EXCLUSIVE")
            result=s.capture()
            blocker.rollback()
    else:
        calls=[0]
        def elapsed():
            calls[0]+=1
            return 0 if calls[0]==1 else 1
        monkeypatch.setattr(host,"monotonic",elapsed)
        result=s.capture()
    assert result.status=="unknown" and result.reason=="acquisition_unavailable"
    assert coverage(c)==["complete"] and state(c)==pre


@pytest.mark.parametrize("fault",["source_disappears","transient_io","late_destination_failure"])
def test_final_revalidation_or_rollback_distinguished(database,monkeypatch,fault):  # noqa: F811
    home,path,_=database;c=setup();_,_,s=open_session(home)
    assert s and s.capture().status=="committed"
    pre=state(c);orig=atomic.publish
    def change(*args,**kwargs):
        result=orig(*args,**kwargs)
        if fault=="source_disappears":path.unlink()
        elif fault=="transient_io":
            def unavailable(_):
                raise PermissionError("synthetic transient")
            monkeypatch.setattr(host,"_file_stamp",unavailable)
        else:
            raise ValueError("synthetic destination failure")
        return result
    monkeypatch.setattr(atomic,"publish",change)
    result=s.capture()
    assert result.status=="unknown"
    if fault=="source_disappears":
        assert result.reason=="invalidation_committed" and coverage(c)==["unknown"]
        material_unchanged(c,pre)
    else:
        assert result.reason==("source_unavailable_rolled_back" if fault=="transient_io" else "rolled_back")
        assert state(c)==pre


@pytest.mark.parametrize("race",["cursor","source_write","policy","forget_fence"])
def test_between_snapshot_and_commit_race(database,monkeypatch,race):  # noqa: F811
    home,path,_=database;c=setup();_,_,s=open_session(home)
    assert s and s.capture().status=="committed"
    before=state(c);original=host.commit_graph
    def race_commit(packet,validate,*,invalidate):
        if race=="cursor":
            save_cursor(packet.ticket.authority.cursor_source_id,{"external":1})
        elif race=="source_write":
            with sqlite3.connect(path) as w:w.execute("UPDATE message SET time_updated=time_updated+1 WHERE id='m2'")
        elif race=="policy":
            set_source_enabled("ai_tools",False)
        else:
            # Explicit unregistered effect helper, not the common repository/UI.
            c.execute("CREATE TEMP TABLE purge_event_ids(id INTEGER PRIMARY KEY)")
            c.execute("CREATE TEMP TABLE purge_evidence_ids(id INTEGER PRIMARY KEY)")
            c.execute("BEGIN IMMEDIATE");plan=plan_forget(c,source="ai_tools")
            assert plan.counts()["native_graph_forget_fence"]==1
            apply_forget(c,plan);c.commit()
        return original(packet,validate,invalidate=invalidate)
    monkeypatch.setattr(host,"commit_graph",race_commit)
    result=s.capture()
    assert result.status in ("unknown","stale")
    assert state(c)["raw_events"]==before["raw_events"]
    if race=="source_write":assert coverage(c)==["unknown"]
    elif race in ("forget_fence","policy"):assert not coverage(c)


def test_empty_root_and_lifecycle_stale_ticket(database,monkeypatch):  # noqa: F811
    home,path,_=database;c=setup()
    with sqlite3.connect(path) as w:
        w.execute("DELETE FROM part");w.execute("DELETE FROM message")
    _,_,s=open_session(home)
    assert s
    original=host.commit_graph
    before=authority_epoch(c)
    def revoke_reenable(packet,validate,*,invalidate):
        sid=packet.ticket.authority.source_id
        c.execute("UPDATE sources SET enabled=0 WHERE id=?",(sid,))
        c.execute("UPDATE sources SET enabled=1 WHERE id=?",(sid,));c.commit()
        return original(packet,validate,invalidate=invalidate)
    with monkeypatch.context() as m:
        m.setattr(host,"commit_graph",revoke_reenable)
        assert s.capture().status=="stale"
    assert authority_epoch(c)>before and not coverage(c)
    assert s.capture().status=="committed" and coverage(c)==["complete"]
    assert not state(c)["native_graph_node"] and not state(c)["raw_events"]


def test_source_registration_recreation_and_new_session_replacement(database):  # noqa: F811
    home,path,_=database;c=setup();_,_,s=open_session(home)
    assert s and s.capture().status=="committed"
    tmp=path.with_name("replacement.tmp");shutil.copyfile(path,tmp);os.replace(tmp,path)
    _,_,replacement=open_session(home)
    assert replacement is None
    assert s.capture().reason=="invalidation_committed"
    sid=s.authority.source_id
    old=source_lifetime(c,sid)
    source=c.execute("SELECT id,type,locator,created_at,enabled FROM sources WHERE id=?",(sid,)).fetchone()
    c.execute("DELETE FROM sources WHERE id=?",(sid,))
    c.execute("INSERT INTO sources(id,type,locator,created_at,enabled) VALUES(?,?,?,?,?)",tuple(source));c.commit()
    assert source_lifetime(c,sid)!=old and not coverage(c)
    assert s.capture().status in ("stale","unknown") and not coverage(c)


def test_schema_seal_failure_and_default_off(database,monkeypatch):  # noqa: F811
    home,_,_=database;c=setup()
    adapter,inst,s=open_session(home,pin="wrong");assert s is None
    now=datetime.now(timezone.utc)
    assert len(list(adapter.read(inst,now,now)))==2 and not coverage(c)
    adapter.commit_cursors()
    _,_,s=open_session(home);assert s
    c.execute("DROP TRIGGER native_graph_source_delete");c.commit()
    pre=state(c)
    assert s.capture().status=="unknown" and state(c)==pre
    monkeypatch.delenv("PENPAL_ISOLATED")
    _,_,s=open_session(home);assert s is None


def test_new_projection_without_own_receipt_marks_unknown(database):  # noqa: F811
    from penpal.sources.sink import persist_semantic_event
    home,path,_=database;c=setup();_,_,s=open_session(home)
    assert s and s.capture().status=="committed"
    with sqlite3.connect(path) as w:
        w.execute("INSERT INTO part VALUES(?,?,?,?,?,?)",("p4","m2","ses",1770000000000,1,json.dumps({"type":"text","text":"extra"})))
    reader=AiToolsSource(use_cursor=False,env={"HOME":str(home)})
    inst=next(i for i in reader.discover() if i.metadata["tool_id"]=="opencode" and i.metadata["history_idx"]==0)
    e=next(e for e in reader.read(inst,datetime(2000,1,1,tzinfo=timezone.utc),datetime.now(timezone.utc)) if e.external_id=="ses:p4")
    assert persist_semantic_event(e,async_named_entities=False)>0
    pre=state(c)
    assert s.capture().reason=="invalidation_committed" and coverage(c)==["unknown"]
    material_unchanged(c,pre)


@pytest.mark.parametrize("source",["ai_tools","not_present",None])
def test_fence_plan_dry_run_and_owned_apply_zero_material(database,source):  # noqa: F811
    home,path,_=database;c=setup()
    with sqlite3.connect(path) as w:w.execute("DELETE FROM part")
    _,_,s=open_session(home);assert s and s.capture().status=="committed"
    c.execute("CREATE TEMP TABLE purge_event_ids(id INTEGER PRIMARY KEY)")
    c.execute("CREATE TEMP TABLE purge_evidence_ids(id INTEGER PRIMARY KEY)")
    before=state(c)
    c.execute("BEGIN IMMEDIATE");dry=plan_forget(c,source=source);c.rollback()
    assert state(c)==before and dry.counts()["native_graph_forget_fence"]==1
    c.execute("BEGIN IMMEDIATE");actual=plan_forget(c,source=source);assert actual==dry
    apply_forget(c,actual);c.rollback()
    assert state(c)==before
    c.execute("BEGIN IMMEDIATE");apply_forget(c,actual);c.commit()
    assert authority_epoch(c)>before["native_graph_authority_clock"][0][1]
    assert not state(c)["raw_events"]
    assert bool(coverage(c))==(source=="not_present")
