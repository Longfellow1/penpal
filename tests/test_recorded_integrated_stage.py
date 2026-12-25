"""Integrated staged product proof with invented source and actual public handler."""
from contextlib import contextmanager
import json
import sqlite3

import pytest

from penpal.mcp.auth import create_grant, revoke_token
from penpal.mcp import tools
from penpal.sources.plugins.ai_tools import AiToolsSource
from penpal.sources.recorded_relation_recorder import Recorder
from penpal.store.db import get_conn, database_authority_stamp, init_db, close, DatabaseSchemaTooNewError
from penpal.store.recorded_stage import ManagedLineage, prepare, prepared_scope, restore
from penpal.store.recorded_relation_owner import RecordingRefused, installed
from penpal.store.sync_repo import ensure_source
from penpal.store.purge_contract import PurgeSelector
from penpal.services import purge
from test_native_sql_fixture_host import database  # noqa: F401
from test_recorded_relation_recorder import append, rows

pytestmark=pytest.mark.usefixtures("own_db")


@contextmanager
def staged(database,tmp_path):  # noqa: F811
    home,path,mid=database
    source=AiToolsSource(use_cursor=True,env={"HOME":str(home)})
    instance=next(i for i in source.discover() if i.metadata["tool_id"]=="opencode" and i.metadata["history_idx"]==0)
    cid=ensure_source("ai_tools",instance.locator)
    lineage=ManagedLineage(tmp_path/"external-epoch",create=True)
    stamp=database_authority_stamp()
    backup=prepare(lineage)
    with pytest.raises(DatabaseSchemaTooNewError):
        get_conn()
    with prepared_scope(stamp[0],lineage):
        close();init_db(stamp[0])
        rec=Recorder(lineage)
        enrollment=rec.adopt(mid,cid,"opencode-v1-message-part","ses")
        yield path,rec,enrollment,lineage,backup


def evidence(c,external):
    r=c.execute("SELECT v.id FROM evidence v JOIN raw_events e ON e.id=v.event_id WHERE e.external_id=?",(external,)).fetchone()
    return f"evd_{r[0]}"


def linked(token,eid,lineage,seq=None):
    return tools.get_event_evidence_preview(token,eid,client="reader",recorded_lineage=lineage,recorded_seq=seq)


def ids(payload):
    return [r["evidence_id"] for r in payload["context_candidates"]]


def test_staged_link_append_asof_absent_original_and_restore(database,tmp_path):  # noqa: F811
    with staged(database,tmp_path) as (path,rec,enrollment,lineage,backup):
        c=get_conn()
        first=rec.capture_append(enrollment)
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        anchor=evidence(c,"ses:p1");p2=evidence(c,"ses:p2")
        initial=linked(token,anchor,lineage)
        assert initial["status"]=="ok" and initial["proof_state"]=="recorded_source_declaration"
        assert ids(initial)==[p2]
        assert initial["context_candidates"][0]["relation"]=="declared_child_owner"
        append(path);second=rec.capture_append(enrollment,first)
        assert second!=first
        p4=evidence(c,"ses:p4")
        assert ids(linked(token,anchor,lineage))==[p2,p4]
        assert ids(linked(token,anchor,lineage,1))==[p2]
        # Historical navigation survives ordinary original availability refresh.
        path.unlink()
        tools.get_evidence(token,anchor,client="reader")
        assert ids(linked(token,anchor,lineage))==[p2,p4]
        epoch=lineage.read()
        assert ManagedLineage(lineage.path).read()==epoch
        payload=linked(token,anchor,lineage)
        assert len(json.dumps(payload,ensure_ascii=False).encode())<=6000
        restore(lineage,backup)
        assert lineage.read()!=epoch
    init_db(backup.database)
    assert get_conn().execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]==45
    assert not installed(get_conn())


def test_real_purge_derived_and_tombstone(database,tmp_path):  # noqa: F811
    with staged(database,tmp_path) as (path,rec,enrollment,lineage,backup):
        c=get_conn();first=rec.capture_append(enrollment)
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        anchor=evidence(c,"ses:p1")
        assert ids(linked(token,anchor,lineage))
        before=rows(c,"recorded_receipt")
        plan=purge.preview_purge(PurgeSelector(source="ai_tools"))
        assert dict(plan.counts)["recorded_receipt"]==1 and rows(c,"recorded_receipt")==before
        result=purge.commit_purge(plan)
        assert result.backup_cleanup_complete
        for table in ("recorded_receipt","recorded_node","recorded_edge","recorded_binding"):
            assert not rows(c,table)
        owner=c.execute("SELECT * FROM recorded_owner").fetchone()
        assert not owner["active"] and owner["head"]==0
        assert all(owner[k]=="" for k in ("material_locator","cursor_locator","descriptor","manifest","partition","policy","epoch"))
        with pytest.raises(RecordingRefused):
            rec.capture_append(enrollment,first)
        assert linked(token,anchor,lineage)==linked(token,"evd_99999",lineage)


def test_derived_only_admission_forget(database,tmp_path):  # noqa: F811
    with staged(database,tmp_path) as (path,rec,enrollment,lineage,backup):
        c=get_conn()
        assert "ai_tools" in purge.derived_purge_sources()
        plan=purge.preview_purge(PurgeSelector(source="ai_tools"))
        assert dict(plan.counts)["raw_events"]==0
        assert dict(plan.counts)["recorded_owner_retired"]==1
        assert plan.has_effect
        purge.commit_purge(plan)
        assert c.execute("SELECT active FROM recorded_owner").fetchone()[0]==0
        assert "ai_tools" not in purge.derived_purge_sources()
        with pytest.raises(RecordingRefused):
            rec.capture_append(enrollment)


def test_hidden_endpoint_and_unrelated_hidden_twin(database,tmp_path,monkeypatch):  # noqa: F811
    # Actual bucket writer with test-controlled scope assignment; bundled SQL
    # source uses one workspace, so this intentionally exercises reader ACL
    # with mixed synthetic bucket fixture, not a new production bucket policy.
    from penpal.sources import sink as buckets
    orig=buckets.resolve_for_event
    def scoped(conn,source,app_name,process_name=None,**kw):
        if source=="ai_tools" and json.loads(kw["metadata_json"]).get("actor")=="assistant":
            return "Private"
        return orig(conn,source,app_name,process_name,**kw)
    monkeypatch.setattr(buckets,"resolve_for_event",scoped)
    with staged(database,tmp_path) as (path,rec,enrollment,lineage,backup):
        c=get_conn();rec.capture_append(enrollment)
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        anchor=evidence(c,"ses:p1");hidden=evidence(c,"ses:p2")
        payload=linked(token,anchor,lineage)
        assert payload["status"]=="ok" and ids(payload)==[]
        assert linked(token,hidden,lineage)==linked(token,"evd_999999",lineage)
        from penpal.store.models import RawEvent
        from penpal.store.repository import insert_raw_event
        for n in range(20):
            insert_raw_event(RawEvent(source="manual",event_type="semantic_event",
                ts_start="2026-01-01T00:00:00+00:00",content_text=f"hidden fixture {n}",bucket="Private"))
        assert linked(token,anchor,lineage)==payload
        revoke_token(token)
        assert linked(token,anchor,lineage)["status"]=="permission_denied"


def test_grant_revoked_between_render_and_publication(database,tmp_path,monkeypatch):  # noqa: F811
    with staged(database,tmp_path) as (path,rec,enrollment,lineage,backup):
        c=get_conn();rec.capture_append(enrollment)
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        anchor=evidence(c,"ses:p1")
        original=tools._redact_payload
        def changed(payload):
            result=original(payload)
            revoke_token(token)
            return result
        monkeypatch.setattr(tools,"_redact_payload",changed)
        result=linked(token,anchor,lineage)
        assert result["status"]=="permission_denied" and "anchor" not in result


def test_stale_purge_plan_and_rollback_then_rebucket(database,tmp_path,monkeypatch):  # noqa: F811
    from penpal.store.purge_contract import PurgeStale
    from penpal.store import recorded_relation_forget
    with staged(database,tmp_path) as (path,rec,enrollment,lineage,backup):
        c=get_conn();first=rec.capture_append(enrollment)
        old=purge.preview_purge(PurgeSelector(source="ai_tools"))
        append(path);rec.capture_append(enrollment,first)
        with pytest.raises(PurgeStale):
            purge.commit_purge(old)
        plan=purge.preview_purge(PurgeSelector(source="ai_tools"))
        material_before=rows(c,"raw_events")
        derived_before=rows(c,"recorded_binding")
        actual=recorded_relation_forget.apply_forget
        def fail(conn,plan):
            actual(conn,plan)
            raise RuntimeError("invented post-derived purge failure")
        with monkeypatch.context() as patch:
            patch.setattr(recorded_relation_forget,"apply_forget",fail)
            with pytest.raises(RuntimeError):
                purge.commit_purge(plan)
        assert rows(c,"raw_events")==material_before and rows(c,"recorded_binding")==derived_before
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        anchor=evidence(c,"ses:p1")
        assert ids(linked(token,anchor,lineage))
        c.execute("UPDATE raw_events SET bucket='Private' WHERE external_id='ses:p2'");c.commit()
        assert ids(linked(token,anchor,lineage))==[]
        assert not rows(c,"recorded_binding") and not rows(c,"recorded_receipt")


def test_migration_ddl_failure_rolls_back_version_and_seal(database,tmp_path,monkeypatch):  # noqa: F811
    from penpal.store import recorded_stage
    lineage=ManagedLineage(tmp_path/"external-epoch",create=True)
    actual=recorded_stage.create_candidate_schema
    def fail(conn):
        actual(conn)
        raise RuntimeError("invented migration failure")
    monkeypatch.setattr(recorded_stage,"create_candidate_schema",fail)
    with pytest.raises(RuntimeError):
        prepare(lineage)
    c=get_conn()
    assert c.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]==45
    assert not installed(c)


def test_managed_restore_waits_for_actual_preview_publication(database,tmp_path,monkeypatch):  # noqa: F811
    import threading
    from concurrent.futures import ThreadPoolExecutor
    with staged(database,tmp_path) as (path,rec,enrollment,lineage,backup):
        c=get_conn();rec.capture_append(enrollment)
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        anchor=evidence(c,"ses:p1")
        first_epoch=lineage.read()
        render=threading.Event();release=threading.Event();started=threading.Event()
        original=tools._redact_payload
        def delayed(payload):
            render.set()
            if not release.wait(5):raise RuntimeError("fixture release timeout")
            return original(payload)
        monkeypatch.setattr(tools,"_redact_payload",delayed)
        close()
        def read():
            with prepared_scope(backup.database,lineage):
                try:return linked(token,anchor,lineage)
                finally:close()
        def rollback():
            started.set()
            restore(lineage,backup)
        with ThreadPoolExecutor(max_workers=2) as pool:
            reading=pool.submit(read)
            assert render.wait(5)
            restoring=pool.submit(rollback)
            assert started.wait(5)
            # Reader owns external lineage, so restore cannot rotate yet.
            assert lineage.read()==first_epoch and not restoring.done()
            release.set()
            assert reading.result(timeout=5)["status"]=="ok"
            restoring.result(timeout=5)
        assert lineage.read()!=first_epoch
    init_db(backup.database)


def test_missing_epoch_and_partial_seal_refuse(database,tmp_path):  # noqa: F811
    with staged(database,tmp_path) as (path,rec,enrollment,lineage,backup):
        c=get_conn();rec.capture_append(enrollment)
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        anchor=evidence(c,"ses:p1")
        assert ids(linked(token,anchor,lineage))
        # Model a broken migration/schema (ordinary malformed local state).
        c.execute("DROP INDEX recorded_edge_parent");c.commit()
        with pytest.raises(RecordingRefused):
            installed(c)
        result=linked(token,anchor,lineage)
        assert result["status"]=="not_found" or ids(result)==[]


def test_visible_wire_cap_and_retained_witness_integrity(database,tmp_path):  # noqa: F811
    with staged(database,tmp_path) as (path,rec,enrollment,lineage,backup):
        c=get_conn();first=rec.capture_append(enrollment)
        with sqlite3.connect(path) as source:
            for i in range(10):
                mid,pid=f"next{i}",f"part{i}"
                ts=1770000000010+i
                source.execute("INSERT INTO message VALUES(?,?,?,?,?)",(mid,"ses",ts,1,
                    json.dumps({"role":"assistant","parentID":"m1","time":{"created":ts}})))
                source.execute("INSERT INTO part VALUES(?,?,?,?,?,?)",(pid,mid,"ses",ts,1,
                    json.dumps({"type":"text","text":f"answer{i} "+("记录证据"*350)})))
        rec.capture_append(enrollment,first)
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        anchor=evidence(c,"ses:p1")
        payload=linked(token,anchor,lineage)
        assert 0<len(ids(payload))<=4 and payload["truncated"]
        small=tools.get_event_evidence_preview(token,anchor,context_turns=1,client="reader",recorded_lineage=lineage)
        large=tools.get_event_evidence_preview(token,anchor,context_turns=4,client="reader",recorded_lineage=lineage)
        assert len(ids(small))==2 and 2<len(ids(large))<=7
        assert len(json.dumps(payload,ensure_ascii=False).encode())<=6000
        # Simulate incomplete/corrupt retained proof row, not an attack.
        c.execute("UPDATE recorded_edge SET stamp='' WHERE kind='native_part_ownership'");c.commit()
        assert ids(linked(token,anchor,lineage))==[]


def test_exact_public_old_wheel_upgrade_refusal_and_rollback(database,tmp_path):  # noqa: F811
    import subprocess
    import os
    old=os.environ.get("M511_OLD_PYTHON")
    if not old:
        pytest.skip("explicit verified noneditable public-wheel interpreter required")
    old_db=tmp_path/"public-old.db"
    env={k:v for k,v in os.environ.items() if k!="PYTHONPATH"}
    script="""import json,sys,penpal,importlib.metadata as m
import sqlite3
from pathlib import Path
from penpal.store.db import init_db,get_conn,DatabaseSchemaTooNewError
from penpal.store.repository import set_state,insert_raw_event
from penpal.store.models import RawEvent
assert m.version('penpal-mcp')=='0.6.0' and 'site-packages' in penpal.__file__
try:
 init_db(Path(sys.argv[1]))
except DatabaseSchemaTooNewError:
 print('OLD_REFUSES')
else:
 c=get_conn()
 if sys.argv[2]=='init':
  set_state('status','running');set_state('sources_onboarded','{"via":"fixture"}')
  insert_raw_event(RawEvent(source='manual',event_type='semantic_event',ts_start='2026-01-01T00:00:00+00:00',content_text='old public retained',bucket='Work'))
 print(json.dumps([c.execute('SELECT MAX(version) FROM _schema_version').fetchone()[0],[tuple(r) for r in c.execute('SELECT source,content_text,bucket FROM raw_events ORDER BY id')]]))
"""
    def launch(mode):
        return subprocess.check_output([old,"-c",script,str(old_db),mode],env=env,cwd=tmp_path,text=True).strip()
    before=launch("init")
    assert json.loads(before)==[45,[["manual","old public retained","Work"]]]
    close();init_db(old_db)
    material_id=ensure_source("ai_tools",str(database[1].parent))
    with staged((database[0],database[1],material_id),tmp_path) as (path,rec,enrollment,lineage,backup):
        rec.capture_append(enrollment)
        assert launch("check")=="OLD_REFUSES"
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        anchor=evidence(get_conn(),"ses:p1")
        assert ids(linked(token,anchor,lineage))
        restore(lineage,backup)
    assert launch("check")==before


def test_composed_v46_and_recorded_effects(database,tmp_path):  # noqa: F811
    from penpal.store.native_graph_v46 import create_graph_tables,authority_epoch
    with staged(database,tmp_path) as (path,rec,enrollment,lineage,backup):
        c=get_conn();rec.capture_append(enrollment)
        c.execute("BEGIN IMMEDIATE");create_graph_tables(c);c.commit()
        epoch=authority_epoch(c)
        plan=purge.preview_purge(PurgeSelector(source="ai_tools"))
        counts=dict(plan.counts)
        assert counts["native_graph_forget_fence"]==1 and counts["recorded_receipt"]==1
        result=purge.commit_purge(plan)
        assert result.counts==plan.counts
        assert authority_epoch(c)==epoch+1 and not rows(c,"recorded_receipt")


def test_fresh_process_reopens_versioned_store_and_historical_link(database,tmp_path):  # noqa: F811
    import os
    import subprocess
    import sys
    from pathlib import Path
    import penpal
    with staged(database,tmp_path) as (path,rec,enrollment,lineage,backup):
        c=get_conn();rec.capture_append(enrollment)
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        anchor=evidence(c,"ses:p1")
        path.unlink()
        expected=linked(token,anchor,lineage)
        script="""import json,os,sys
from pathlib import Path
from penpal.store.recorded_stage import ManagedLineage,prepared_scope
from penpal.store.db import init_db
from penpal.mcp.tools import get_event_evidence_preview
p=Path(sys.argv[1]);lineage=ManagedLineage(Path(sys.argv[2]))
with prepared_scope(p,lineage):
 init_db(p)
 print(json.dumps(get_event_evidence_preview(os.environ['FIXTURE_GRANT'],sys.argv[3],client='reader',recorded_lineage=lineage),ensure_ascii=False))
"""
        env={**os.environ,"FIXTURE_GRANT":token}
        env.pop("PYTHONPATH",None)
        if "site-packages" not in penpal.__file__:
            env["PYTHONPATH"]=str(Path(penpal.__file__).resolve().parents[1])
        actual=subprocess.check_output([sys.executable,"-c",script,str(backup.database),str(lineage.path),anchor],
                                       env=env,cwd=tmp_path,text=True)
        assert json.loads(actual)==expected


def test_small_wire_has_no_positive_empty_link_and_stage_epoch_bound(database,tmp_path):  # noqa: F811
    with sqlite3.connect(database[1]) as source:
        for part in ("p1","p2"):
            source.execute("UPDATE part SET data=? WHERE id=?",(json.dumps({"type":"text","text":part+"记录证据"*250}),part))
    with staged(database,tmp_path) as (path,rec,enrollment,lineage,backup):
        c=get_conn();rec.capture_append(enrollment)
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        anchor=evidence(c,"ses:p1")
        result=tools.get_event_evidence_preview(token,anchor,max_chars=1024,client="reader",recorded_lineage=lineage)
        assert result["status"]=="ok" and ids(result)==[] and result["proof_state"]=="unknown"
        wrong=ManagedLineage(tmp_path/"different-epoch",create=True)
        with prepared_scope(backup.database,wrong):
            with pytest.raises(DatabaseSchemaTooNewError):
                get_conn()
        assert ids(linked(token,anchor,lineage))


def test_hidden_linked_fanout_filtered_before_visible_cap(database,tmp_path,monkeypatch):  # noqa: F811
    from penpal.sources import sink
    original=sink.resolve_for_event
    def fixture_scope(conn,source,app_name,process_name=None,**kw):
        artifact=(json.loads(kw["metadata_json"]).get("artifact") or "") if kw.get("metadata_json") else ""
        if source=="ai_tools" and ":msg:hidden" in artifact:
            return "Private"
        return original(conn,source,app_name,process_name,**kw)
    monkeypatch.setattr(sink,"resolve_for_event",fixture_scope)
    with staged(database,tmp_path) as (path,rec,enrollment,lineage,backup):
        c=get_conn();first=rec.capture_append(enrollment)
        with sqlite3.connect(path) as source:
            for i in range(12):
                pid=f"hidden{i}" if i<10 else f"visible{i}"
                mid=f"owner{i}"
                ts=1770000000010+i
                source.execute("INSERT INTO message VALUES(?,?,?,?,?)",(mid,"ses",ts,1,
                    json.dumps({"role":"assistant","parentID":"m1","time":{"created":ts}})))
                source.execute("INSERT INTO part VALUES(?,?,?,?,?,?)",(pid,mid,"ses",ts,1,
                    json.dumps({"type":"text","text":f"scope material {i}"})))
        rec.capture_append(enrollment,first)
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        anchor=evidence(c,"ses:p1")
        visible=[evidence(c,"ses:p2"),evidence(c,"ses:visible10"),evidence(c,"ses:visible11")]
        payload=linked(token,anchor,lineage)
        assert ids(payload)==visible and not payload["truncated"]
        assert all(item["relation"]=="declared_child_owner" for item in payload["context_candidates"])
        parent=linked(token,visible[0],lineage)
        assert ids(parent)==[anchor] and parent["context_candidates"][0]["relation"]=="declared_parent_owner"
        small=tools.get_event_evidence_preview(token,anchor,context_turns=1,client="reader",recorded_lineage=lineage)
        assert ids(small)==visible[:2] and small["truncated"]


def test_independent_staged_connections_refuse_wrong_valid_lineage(database,tmp_path):  # noqa: F811
    home,path,mid=database
    adapter=AiToolsSource(use_cursor=True,env={"HOME":str(home)})
    instance=next(i for i in adapter.discover() if i.metadata["tool_id"]=="opencode" and i.metadata["history_idx"]==0)
    cid=ensure_source("ai_tools",instance.locator)
    lineage=ManagedLineage(tmp_path/"source-epoch",create=True)
    wrong=ManagedLineage(tmp_path/"another-valid-epoch",create=True)
    backup=prepare(lineage)
    with prepared_scope(backup.database,lineage):
        c=get_conn()
        bad=Recorder(wrong)
        with pytest.raises(RecordingRefused):
            bad.adopt(mid,cid,"opencode-v1-message-part","ses")
        assert not rows(c,"recorded_owner") and not rows(c,"raw_events")
        recorder=Recorder(lineage)
        enrollment=recorder.adopt(mid,cid,"opencode-v1-message-part","ses")
        first=recorder.capture_append(enrollment)
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        anchor=evidence(c,"ses:p1")
        result=linked(token,anchor,wrong)
        assert result["status"]=="not_found" and "anchor" not in result
        append(path)
        before=rows(c,"recorded_receipt")
        with pytest.raises(RecordingRefused):
            bad.capture_append(enrollment,first)
        assert rows(c,"recorded_receipt")==before
        recorder.capture_append(enrollment,first)
        assert ids(linked(token,anchor,lineage))
