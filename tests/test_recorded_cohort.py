"""Actual ordinary importer baseline and explicit post-census cohort handoff."""
import json
import sqlite3
from datetime import datetime,timezone

import pytest

from penpal.mcp.auth import create_grant
from penpal.mcp.tools import get_event_evidence_preview
from penpal.sources import importer
from penpal.sources.plugins.ai_tools import AiToolsSource
from penpal.sources.recorded_cohort import CohortRecorder
from penpal.sources.sink import persist_semantic_event
from penpal.store.db import get_conn
from penpal.store.recorded_relation_owner import RecordingRefused,install_candidate
from penpal.store.sync_repo import get_cursor,ensure_source,save_cursor
from test_native_sql_fixture_host import database  # noqa: F401
from test_recorded_relation_ledger_fixture import Epoch
from test_recorded_relation_recorder import rows

pytestmark=pytest.mark.usefixtures("own_db")
SINCE=datetime(2000,1,1,tzinfo=timezone.utc)
UNTIL=datetime(2100,1,1,tzinfo=timezone.utc)


def add_partition(path,part,stamp):
    with sqlite3.connect(path) as c:
        c.execute("INSERT INTO session VALUES(?,?)",(part,f"/invented/{part}"))
        for i,role in enumerate(("user","assistant")):
            mid=f"{part}m{i}";pid=f"{part}p{i}"
            ts=stamp+i
            data={"role":role,"time":{"created":ts}}
            if i:data["parentID"]=f"{part}m0"
            c.execute("INSERT INTO message VALUES(?,?,?,?,?)",(mid,part,ts,1,json.dumps(data)))
            c.execute("INSERT INTO part VALUES(?,?,?,?,?,?)",(pid,mid,part,ts,1,json.dumps({"type":"text","text":f"{part} ordinary text {i}"})))


def add_old(path,stamp=1770000000008):
    with sqlite3.connect(path) as c:
        c.execute("INSERT INTO message VALUES(?,?,?,?,?)",("oldtail","ses",stamp,1,
            json.dumps({"role":"assistant","parentID":"m1","time":{"created":stamp}})))
        c.execute("INSERT INTO part VALUES(?,?,?,?,?,?)",("oldtailpart","oldtail","ses",stamp,1,
            json.dumps({"type":"text","text":"ordinary old partition tail"})))


def setup(database,tmp_path,monkeypatch,*,incremental=False,empty=False):  # noqa: F811
    home,path,mid=database
    add_partition(path,"legacy",1770000000004)
    if empty:
        with sqlite3.connect(path) as c:c.execute("INSERT INTO session VALUES(?,?)",("empty-baseline","/invented/empty"))
    adapter=AiToolsSource(use_cursor=True,env={"HOME":str(home)})
    inst=next(i for i in adapter.discover() if i.metadata["tool_id"]=="opencode" and i.metadata["history_idx"]==0)
    monkeypatch.setattr(adapter,"discover",lambda:[inst])
    monkeypatch.setattr(importer,"get_source",lambda name:adapter if name=="ai_tools" else None)
    result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
    assert result.status=="done" and result.events==4
    from penpal.sources.sink import flush_named_entity_backfill
    flush_named_entity_backfill()
    cid=ensure_source("ai_tools",inst.locator)
    if incremental:
        add_old(path,1770000000006)
        second=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
        assert second.status=="done" and second.events==1
        flush_named_entity_backfill()
    c=get_conn()
    before=rows(c,"raw_events")
    install_candidate(c)
    lineage=Epoch(tmp_path/"epoch",create=True)
    rec=CohortRecorder(lineage)
    enrollment=rec.enroll(mid,cid,"opencode-v1-message-part")
    assert rows(c,"raw_events")==before and not rows(c,"recorded_binding")
    return path,adapter,inst,cid,rec,enrollment,lineage


def state(c):
    return {t:rows(c,t) for t in ("raw_events","evidence","sync_cursors","recorded_owner","recorded_cohort_state",
                                 "recorded_receipt","recorded_node","recorded_edge","recorded_binding")}


def handoff(rec,enrollment,partition,prior,inst):
    return importer.import_source("ai_tools",since=SINCE,until=UNTIL,
        recorded_cohort=(rec,enrollment,partition,prior,inst.locator))


def handle(c,external):
    return "evd_"+str(c.execute("SELECT v.id FROM evidence v JOIN raw_events e ON e.id=v.event_id WHERE e.external_id=?",(external,)).fetchone()[0])


def link(token,eid,lineage):
    return get_event_evidence_preview(token,eid,client="reader",recorded_lineage=lineage)


def test_real_ordinary_union_new_partition_cursor_and_anchor_only_legacy(database,tmp_path,monkeypatch):  # noqa: F811
    path,adapter,inst,cid,rec,enrollment,lineage=setup(database,tmp_path,monkeypatch)
    c=get_conn();before=state(c)
    add_old(path)
    add_partition(path,"new",1770000000010)
    stale=AiToolsSource(use_cursor=True,env={"HOME":str(database[0])})
    old_packet=list(stale.read(inst,SINCE,UNTIL))
    from penpal.sources.cleaning.config import load_cleaning_config
    old_packet=importer._dedup_batch(old_packet,load_cleaning_config())
    expected_cursor=stale._pending_cursors[cid]
    assert len(old_packet)==3
    result=handoff(rec,enrollment,"new",None,inst)
    assert result.status=="done" and result.events==3
    after=state(c)
    assert after["raw_events"][:4]==before["raw_events"] and len(after["raw_events"])==7
    assert after["evidence"][:4]==before["evidence"]
    assert get_cursor(cid)==expected_cursor
    from penpal.sources.sink import verify_existing_semantic_material
    assert all(verify_existing_semantic_material(event,c) for event in old_packet)
    assert len(after["recorded_binding"])==2
    assert {r[0] for r in c.execute("SELECT e.external_id FROM raw_events e JOIN recorded_binding b ON b.event_id=e.id")}=={"new:newp0","new:newp1"}
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    old=link(token,handle(c,"ses:p1"),lineage)
    assert old["status"]=="ok" and old["context_candidates"]==[]
    new=link(token,handle(c,"new:newp0"),lineage)
    assert new["proof_state"]=="recorded_source_declaration" and len(new["context_candidates"])==1
    before=state(c)
    assert persist_semantic_event(old_packet[0],async_named_entities=False,raise_when_blocked=True)>0
    with pytest.raises(RecordingRefused):
        persist_semantic_event(old_packet[1],raise_when_blocked=True)
    with pytest.raises(RecordingRefused):
        stale.commit_cursors()
    assert state(c)==before
    prior=c.execute("SELECT receipt_id FROM recorded_receipt").fetchone()[0]
    replay=handoff(rec,enrollment,"new",prior,inst)
    assert replay.status=="done" and replay.events==0 and state(c)==before


@pytest.mark.parametrize("change",["legacy","late","tie","edit","delete","filtered","stale_cursor"])
def test_invalid_cohort_coverage_keeps_ordinary_and_cursor_unchanged(database,tmp_path,monkeypatch,change):  # noqa: F811
    path,adapter,inst,cid,rec,enrollment,lineage=setup(database,tmp_path,monkeypatch)
    c=get_conn()
    if change=="legacy":
        add_partition(path,"new",1770000000010)
    elif change=="late":
        add_partition(path,"new",1770000000001)
    elif change=="tie":
        add_partition(path,"new",1770000000010)
        add_old(path,1770000000010)
    elif change=="edit":
        add_partition(path,"new",1770000000010)
        with sqlite3.connect(path) as w:w.execute("UPDATE part SET data=json_set(data,'$.text','edited') WHERE id='p2'")
    elif change=="delete":
        add_partition(path,"new",1770000000010)
        with sqlite3.connect(path) as w:w.execute("DELETE FROM part WHERE id='p2'")
    elif change=="filtered":
        add_partition(path,"new",1770000000010)
        from penpal.sources import recorded_cohort
        actual=recorded_cohort.accept_event
        monkeypatch.setattr(recorded_cohort,"accept_event",lambda name,event,*args:False if event.external_id=="new:newp1" else actual(name,event,*args))
    else:
        add_partition(path,"new",1770000000010)
        save_cursor(cid,{**get_cursor(cid),"watermark":1770000000009})
    before=state(c)
    result=handoff(rec,enrollment,"legacy" if change=="legacy" else "new",None,inst)
    assert result.status=="failed" and result.reason.startswith("recorded_cohort_incomplete")
    assert state(c)==before


def test_union_cursor_failure_rolls_back_owned_and_ordinary(database,tmp_path,monkeypatch):  # noqa: F811
    path,adapter,inst,cid,rec,enrollment,lineage=setup(database,tmp_path,monkeypatch)
    c=get_conn();add_old(path);add_partition(path,"new",1770000000010)
    before=state(c)
    from penpal.sources import recorded_cohort
    actual=recorded_cohort._save_cursor_rows
    def broken(*args):
        actual(*args)
        raise RecordingRefused("invented post-cursor failure")
    monkeypatch.setattr(recorded_cohort,"_save_cursor_rows",broken)
    result=handoff(rec,enrollment,"new",None,inst)
    assert result.status=="failed" and state(c)==before


def test_pending_census_does_not_pause_ordinary_and_cannot_retro_adopt(database,tmp_path,monkeypatch):  # noqa: F811
    path,adapter,inst,cid,rec,enrollment,lineage=setup(database,tmp_path,monkeypatch)
    c=get_conn();add_partition(path,"new",1770000000010)
    ordinary=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
    assert ordinary.status=="done" and ordinary.events==2
    from penpal.sources.sink import flush_named_entity_backfill
    flush_named_entity_backfill()
    before=state(c)
    ret=handoff(rec,enrollment,"new",None,inst)
    assert ret.status=="failed" and state(c)==before and not rows(c,"recorded_binding")
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    assert link(token,handle(c,"new:newp0"),lineage)["context_candidates"]==[]


def test_legacy_incremental_ordinal_preserved_and_second_cohort_append(database,tmp_path,monkeypatch):  # noqa: F811
    path,adapter,inst,cid,rec,enrollment,lineage=setup(database,tmp_path,monkeypatch,incremental=True)
    c=get_conn()
    legacy_ev=c.execute("""SELECT v.offset_or_line FROM evidence v JOIN raw_events e ON e.id=v.event_id
                          WHERE e.external_id='ses:oldtailpart'""").fetchone()
    assert legacy_ev[0]==1    # full census ordinal would now be 5
    old=state(c)
    add_partition(path,"new",1770000000010)
    assert handoff(rec,enrollment,"new",None,inst).status=="done"
    first=c.execute("SELECT receipt_id FROM recorded_receipt WHERE seq=1").fetchone()[0]
    after=state(c)
    with sqlite3.connect(path) as w:
        w.execute("INSERT INTO message VALUES(?,?,?,?,?)",("newextra","new",1770000000013,1,
          json.dumps({"role":"assistant","parentID":"newm0","time":{"created":1770000000013}})))
        w.execute("INSERT INTO part VALUES(?,?,?,?,?,?)",("newextra","newextra","new",1770000000013,1,
          json.dumps({"type":"text","text":"new selected append"})))
    assert handoff(rec,enrollment,"new",first,inst).status=="done"
    final=state(c)
    assert final["raw_events"][:len(after["raw_events"])]==after["raw_events"]
    assert final["evidence"][:len(after["evidence"])]==after["evidence"]
    assert final["recorded_binding"][:2]==after["recorded_binding"]
    assert len(final["recorded_receipt"])==2 and len(final["recorded_binding"])==3
    assert final["raw_events"][:len(old["raw_events"])]==old["raw_events"]
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    anchor=handle(c,"new:newp0")
    live=link(token,anchor,lineage)
    assert len(live["context_candidates"])==2
    prior=get_event_evidence_preview(token,anchor,client="reader",recorded_lineage=lineage,recorded_seq=1)
    assert len(prior["context_candidates"])==1


def test_pending_cohort_census_purged_with_real_confirmation(database,tmp_path,monkeypatch):  # noqa: F811
    path,adapter,inst,cid,rec,enrollment,lineage=setup(database,tmp_path,monkeypatch)
    c=get_conn()
    from penpal.services.purge import preview_purge,commit_purge
    from penpal.store.purge_contract import PurgeSelector
    plan=preview_purge(PurgeSelector(source="ai_tools"))
    assert dict(plan.counts)["recorded_cohort_state"]==1
    commit_purge(plan)
    assert not rows(c,"recorded_cohort_state") and not rows(c,"recorded_binding")
    assert c.execute("SELECT active FROM recorded_owner").fetchone()[0]==0


@pytest.mark.parametrize("change",["cross_parent","merge","overbound"])
def test_other_unqualified_coverage_refuses_before_selection(database,tmp_path,monkeypatch,change):  # noqa: F811
    path,adapter,inst,cid,rec,enrollment,lineage=setup(database,tmp_path,monkeypatch)
    c=get_conn();add_partition(path,"new",1770000000010)
    if change=="cross_parent":
        with sqlite3.connect(path) as w:w.execute("UPDATE message SET data=json_set(data,'$.parentID','m1') WHERE id='newm1'")
    elif change=="merge":
        from penpal.sources import recorded_cohort
        monkeypatch.setattr(recorded_cohort,"dedup_events",lambda events,**kw:events[:-1])
    else:
        for i in range(7):
            add_partition(path,f"extra{i}",1770000000020+2*i)
    before=state(c)
    assert handoff(rec,enrollment,"new",None,inst).status=="failed"
    assert state(c)==before


def test_ordinary_unowned_only_delta_not_false_done_and_coordinator_recovers(database,tmp_path,monkeypatch):  # noqa: F811
    path,adapter,inst,cid,rec,enrollment,lineage=setup(database,tmp_path,monkeypatch)
    c=get_conn();add_partition(path,"new",1770000000010)
    assert handoff(rec,enrollment,"new",None,inst).status=="done"
    first=c.execute("SELECT receipt_id FROM recorded_receipt").fetchone()[0]
    cursor=get_cursor(cid)
    add_old(path,1770000000015)
    default=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
    assert default.status=="failed" and default.reason=="recorded_cohort_incomplete:ordinary_cursor_owner"
    assert get_cursor(cid)==cursor
    from penpal.sources.sink import flush_named_entity_backfill
    flush_named_entity_backfill()
    before=rows(c,"raw_events")
    assert c.execute("SELECT COUNT(*) FROM raw_events WHERE external_id='ses:oldtailpart'").fetchone()[0]==1
    recovered=handoff(rec,enrollment,"new",first,inst)
    assert recovered.status=="done" and recovered.events==1
    assert rows(c,"raw_events")==before and get_cursor(cid)["watermark"]==1770000000015
    assert c.execute("SELECT receipt_id FROM recorded_receipt").fetchone()[0]==first


def test_versioned_stage_actual_preexisting_corpus_and_old_stock_rollback(database,tmp_path,monkeypatch):  # noqa: F811
    import os
    import subprocess
    from penpal.store.db import close,init_db,database_authority_stamp
    from penpal.store.recorded_stage import ManagedLineage,prepare,prepared_scope,restore
    from test_recorded_turn_receipt_fixture import ordinary_payload
    old=os.environ.get("M511_OLD_PYTHON")
    if not old:
        pytest.skip("verified public old wheel interpreter required")
    home,path,_=database
    add_partition(path,"legacy",1770000000004)
    db=tmp_path/"actual-stock-corpus.db"
    script="""import sys,json,penpal
from datetime import datetime,timezone
from pathlib import Path
from penpal.store.db import init_db,get_conn,DatabaseSchemaTooNewError
from penpal.store.repository import set_state
from penpal.sources import importer
from penpal.sources.plugins.ai_tools import AiToolsSource
from penpal.sources.sink import flush_named_entity_backfill
assert 'site-packages' in penpal.__file__
try:
 init_db(Path(sys.argv[1]))
except DatabaseSchemaTooNewError:
 print('OLD_REFUSES')
else:
 if sys.argv[3]=='init':
  set_state('status','running');set_state('sources_onboarded','{"via":"fixture"}')
  a=AiToolsSource(use_cursor=True,env={'HOME':sys.argv[2]})
  i=next(i for i in a.discover() if i.metadata['tool_id']=='opencode' and i.metadata['history_idx']==0)
  a.discover=lambda:[i];importer.get_source=lambda n:a if n=='ai_tools' else None
  result=importer.import_source('ai_tools',since=datetime(2000,1,1,tzinfo=timezone.utc),until=datetime(2100,1,1,tzinfo=timezone.utc))
  assert result.status=='done' and result.events==4
  flush_named_entity_backfill()
 c=get_conn()
 print(json.dumps([c.execute('SELECT MAX(version) FROM _schema_version').fetchone()[0],
   [tuple(r) for r in c.execute('SELECT external_id,content_text,content_hash FROM raw_events ORDER BY id')],
   [tuple(r) for r in c.execute('SELECT * FROM sync_cursors ORDER BY source_id')]]))
"""
    env={k:v for k,v in os.environ.items() if k!="PYTHONPATH"}
    def launch(mode):
        return subprocess.check_output([old,"-c",script,str(db),str(home),mode],env=env,cwd=tmp_path,text=True).strip()
    before=launch("init")
    assert len(json.loads(before)[1])==4
    close();init_db(db);c=get_conn()
    old_payload=ordinary_payload(c)
    a=AiToolsSource(use_cursor=True,env={"HOME":str(home)})
    instance=next(i for i in a.discover() if i.metadata["tool_id"]=="opencode" and i.metadata["history_idx"]==0)
    monkeypatch.setattr(a,"discover",lambda:[instance])
    monkeypatch.setattr(importer,"get_source",lambda name:a if name=="ai_tools" else None)
    mid=ensure_source("ai_tools",str(path.parent));cid=ensure_source("ai_tools",instance.locator)
    lineage=ManagedLineage(tmp_path/"actual-external-lineage",create=True)
    backup=prepare(lineage)
    assert launch("check")=="OLD_REFUSES"
    with prepared_scope(database_authority_stamp()[0],lineage):
        rec=CohortRecorder(lineage)
        enrollment=rec.enroll(mid,cid,"opencode-v1-message-part")
        add_old(path);add_partition(path,"new",1770000000010)
        ret=handoff(rec,enrollment,"new",None,instance)
        assert ret.status=="done" and ret.events==3
        c=get_conn()
        material=ordinary_payload(c)
        by_id={r[0]:r for r in material}
        assert all(by_id[r[0]]==r for r in old_payload)
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        assert link(token,handle(c,"legacy:legacyp0"),lineage)["context_candidates"]==[]
        assert link(token,handle(c,"new:newp0"),lineage)["proof_state"]=="recorded_source_declaration"
        restore(lineage,backup)
    assert launch("check")==before


def test_stale_selected_normal_failure_cannot_poison_coordinator_cursor(database,tmp_path,monkeypatch):  # noqa: F811
    path,adapter,inst,cid,rec,enrollment,lineage=setup(database,tmp_path,monkeypatch)
    c=get_conn();add_partition(path,"new",1770000000010)
    assert handoff(rec,enrollment,"new",None,inst).status=="done"
    first=c.execute("SELECT receipt_id FROM recorded_receipt").fetchone()[0]
    cursor=rows(c,"sync_cursors")
    add_old(path,1770000000015)
    with sqlite3.connect(path) as w:
        w.execute("INSERT INTO message VALUES(?,?,?,?,?)",("appendnew","new",1770000000016,1,
            json.dumps({"role":"assistant","parentID":"newm0","time":{"created":1770000000016}})))
        w.execute("INSERT INTO part VALUES(?,?,?,?,?,?)",("appendnew","appendnew","new",1770000000016,1,
            json.dumps({"type":"text","text":"selected new reply"})))
    normal=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
    assert normal.status=="failed" and normal.reason=="recorded_cohort_incomplete:ordinary_cursor_owner"
    assert rows(c,"sync_cursors")==cursor
    assert c.execute("SELECT COUNT(*) FROM raw_events WHERE external_id='ses:oldtailpart'").fetchone()[0]==1
    assert c.execute("SELECT COUNT(*) FROM raw_events WHERE external_id='new:appendnew'").fetchone()[0]==0
    assert handoff(rec,enrollment,"new",first,inst).status=="done"
    assert get_cursor(cid)["watermark"]==1770000000016
    assert c.execute("SELECT COUNT(*) FROM raw_events WHERE external_id='ses:oldtailpart'").fetchone()[0]==1
    assert c.execute("SELECT COUNT(*) FROM recorded_receipt").fetchone()[0]==2


def test_deleted_empty_baseline_partition_blocks_complete_census(database,tmp_path,monkeypatch):  # noqa: F811
    path,adapter,inst,cid,rec,enrollment,lineage=setup(database,tmp_path,monkeypatch,empty=True)
    c=get_conn()
    with sqlite3.connect(path) as w:
        w.execute("DELETE FROM session WHERE id='empty-baseline'")
    add_partition(path,"new",1770000000010)
    before=state(c)
    result=handoff(rec,enrollment,"new",None,inst)
    assert result.status=="failed" and state(c)==before


def test_registry_cursor_refusal_is_explicit_incomplete_not_silent(database,tmp_path,monkeypatch):  # noqa: F811
    from penpal.sources import registry
    path,adapter,inst,cid,rec,enrollment,lineage=setup(database,tmp_path,monkeypatch)
    c=get_conn()
    add_partition(path,"new",1770000000010)
    assert handoff(rec,enrollment,"new",None,inst).status=="done"
    prior=c.execute("SELECT receipt_id FROM recorded_receipt").fetchone()[0]
    before=rows(c,"sync_cursors")
    add_old(path,1770000000015)
    monkeypatch.setattr(registry,"discover_all",lambda source:{"ai_tools":[inst]})
    monkeypatch.setattr(registry,"_select_sources",lambda source:[adapter])
    failures=set()
    out=list(registry.read_all(SINCE,UNTIL,source="ai_tools",failures=failures))
    assert len(out)==1 and failures=={"ai_tools"}
    assert rows(c,"sync_cursors")==before
    from penpal.sources.sink import flush_named_entity_backfill
    flush_named_entity_backfill()
    retained=rows(c,"raw_events")
    assert handoff(rec,enrollment,"new",prior,inst).status=="done"
    assert rows(c,"raw_events")==retained and get_cursor(cid)["watermark"]==1770000000015


def test_same_parent_different_file_ordinary_packet_refused_before_material(database,tmp_path,monkeypatch):  # noqa: F811
    from dataclasses import replace
    import shutil
    path,adapter,inst,cid,rec,enrollment,lineage=setup(database,tmp_path,monkeypatch)
    c=get_conn();add_partition(path,"new",1770000000010)
    assert handoff(rec,enrollment,"new",None,inst).status=="done"
    other=path.with_name("second-invented.db");shutil.copy2(path,other)
    with sqlite3.connect(other) as w:
        w.executescript("DELETE FROM part; DELETE FROM message; DELETE FROM session")
    add_partition(other,"foreign",1770000000020)
    alternate=replace(inst,locator=f"opencode#0@{other}",metadata={**inst.metadata,"root":str(other)})
    monkeypatch.setattr(adapter,"discover",lambda:[alternate])
    previous=rows(c,"raw_events");cursor=get_cursor(cid)
    result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
    assert result.status=="failed"
    assert rows(c,"raw_events")==previous and get_cursor(cid)==cursor
    other_id=ensure_source("ai_tools",alternate.locator)
    assert not get_cursor(other_id)
