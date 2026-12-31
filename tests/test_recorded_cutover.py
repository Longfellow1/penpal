"""Explicit owner staged registration, actual host route and safe ordinary release."""
import json
import sqlite3

import pytest
from click.testing import CliRunner

from penpal.mcp.auth import create_grant
from penpal.mcp.tools import get_event_evidence_preview
from penpal.sources import importer,registry
from penpal.sources.plugins.ai_tools import AiToolsSource
from penpal.sources.recorded_cohort import CohortRecorder
from penpal.sources.recorded_control import owner_enroll,owner_activate,preview_release,commit_release
from penpal.sources.recorded_owner_cli import owner_cli
from penpal.sources.sink import persist_semantic_event,flush_named_entity_backfill
from penpal.store.db import get_conn,database_authority_stamp,init_db,DatabaseSchemaTooNewError
from penpal.store.recorded_stage import ManagedLineage,prepare,prepared_scope
from penpal.store.recorded_relation_owner import RecordingRefused
from penpal.store.sync_repo import ensure_source,get_cursor
from penpal.store.migrations import DEFAULT_SCHEMA_VERSION,SUPPORTED_SCHEMA_VERSION,SCHEMA_VERSION,OPTIONAL_MIGRATIONS
from test_native_sql_fixture_host import database  # noqa: F401
from test_recorded_cohort import add_partition,add_old,handle,state,SINCE,UNTIL
from test_recorded_relation_recorder import rows

pytestmark=pytest.mark.usefixtures("own_db")


def ordinary_baseline(database,monkeypatch):  # noqa: F811
    home,path,mid=database
    add_partition(path,"legacy",1770000000004)
    adapter=AiToolsSource(use_cursor=True,env={"HOME":str(home)})
    actual=next(i for i in adapter.discover() if i.metadata["tool_id"]=="opencode" and i.metadata["history_idx"]==0)
    inst=adapter.select_recorded_instance(actual.locator)
    monkeypatch.setattr(importer,"get_source",lambda name:adapter if name=="ai_tools" else None)
    result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
    assert result.status=="done" and result.events==4
    flush_named_entity_backfill()
    return adapter,inst,ensure_source("ai_tools",inst.locator)


def add_selected(path,label,stamp,partition="new"):
    with sqlite3.connect(path) as c:
        c.execute("INSERT INTO message VALUES(?,?,?,?,?)",(label,partition,stamp,1,
            json.dumps({"role":"assistant","parentID":f"{partition}m0","time":{"created":stamp}})))
        c.execute("INSERT INTO part VALUES(?,?,?,?,?,?)",(label,label,partition,stamp,1,
            json.dumps({"type":"text","text":"selected continuation "+label})))


def selected_active(database,tmp_path,monkeypatch):  # noqa: F811
    adapter,inst,cid=ordinary_baseline(database,monkeypatch)
    lineage=ManagedLineage(tmp_path/"owner-epoch",create=True)
    backup=prepare(lineage)
    return adapter,inst,cid,lineage,backup


def link(token,anchor,lineage):
    return get_event_evidence_preview(token,anchor,client="reader",recorded_lineage=lineage)


def test_optional_registry_default_target_and_owner_cli_activation(database,tmp_path,monkeypatch):  # noqa: F811
    assert DEFAULT_SCHEMA_VERSION==SCHEMA_VERSION==45 and SUPPORTED_SCHEMA_VERSION==46
    assert 46 in OPTIONAL_MIGRATIONS
    c=get_conn();assert c.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]==45
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='recorded_owner'").fetchone()
    adapter,inst,cid=ordinary_baseline(database,monkeypatch)
    db=database_authority_stamp()[0];lineage_path=tmp_path/"cli-owner-epoch"
    runner=CliRunner()
    args=["--workspace",str(tmp_path),"--db",str(db),"--lineage",str(lineage_path)]
    def call(*argv):
        result=runner.invoke(owner_cli,[*args,*argv])
        assert result.exit_code==0,result.output
        return json.loads(result.output)
    wrong=runner.invoke(owner_cli,[*args,"prepare","--confirm","wrong"])
    assert wrong.exit_code!=0 and not lineage_path.exists()
    prepared=call("prepare","--confirm",str(db))
    assert prepared["database"]==str(db)
    with pytest.raises(DatabaseSchemaTooNewError):get_conn()
    pending=call("enroll","--material-id",str(database[2]),"--cursor-id",str(cid),"--schema","opencode-v1-message-part",
                 "--instance",inst.locator,"--source-home",str(database[0]),"--confirm",inst.locator)
    enrollment=pending["pending_enrollment"]
    path=database[1]
    add_old(path);add_partition(path,"new",1770000000010)
    activated=call("activate","--enrollment",enrollment,"--partition","new","--instance",inst.locator,
                   "--source-home",str(database[0]),"--confirm",enrollment+"|new")
    assert activated["captured"]==3
    lineage=ManagedLineage(lineage_path)
    with prepared_scope(db,lineage):
        init_db(db);c=get_conn()
        assert c.execute("SELECT mode FROM recorded_owner").fetchone()[0]=="cohort"
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        assert link(token,handle(c,"new:newp0"),lineage)["proof_state"]=="recorded_source_declaration"
    release=call("release","--enrollment",enrollment)
    stale=runner.invoke(owner_cli,[*args,"release","--enrollment",enrollment,"--confirmation","wrong"])
    assert stale.exit_code!=0
    assert call("release","--enrollment",enrollment,"--confirmation",release["confirmation"])["released"] is True
    with prepared_scope(db,lineage):
        init_db(db);c=get_conn()
        assert c.execute("SELECT mode FROM recorded_owner").fetchone()[0]=="released"
        assert link(token,handle(c,"new:newp0"),lineage)["proof_state"]=="recorded_source_declaration"


def test_actual_automatic_registry_and_importer_owner_route_no_double_write(database,tmp_path,monkeypatch):  # noqa: F811
    adapter,inst,cid,lineage,backup=selected_active(database,tmp_path,monkeypatch)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database)
        rec=CohortRecorder(lineage)
        enrollment=owner_enroll(rec,adapter,inst.locator,database[2],cid,"opencode-v1-message-part")
        add_partition(database[1],"new",1770000000010)
        first=owner_activate(rec,adapter,inst.locator,enrollment,"new")
        add_old(database[1],1770000000015)
        add_selected(database[1],"more",1770000000016)
        monkeypatch.setattr(registry,"discover_all",lambda source:{"ai_tools":[inst]})
        monkeypatch.setattr(registry,"_select_sources",lambda source:[adapter])
        # The actual coordinator writes both records + cursor once; normal
        # registry sink and cursor commit must NOT be called again.
        with monkeypatch.context() as p:
            def forbidden(*args,**kwargs):raise AssertionError("unexpected duplicate ordinary writer")
            p.setattr(registry,"persist_semantic_event",forbidden)
            p.setattr(adapter,"commit_cursors",forbidden)
            failures=set();out=list(registry.read_all(SINCE,UNTIL,source="ai_tools",failures=failures))
            assert not failures and {e.external_id for e in out}=={"ses:oldtailpart","new:more"}
        c=get_conn();assert len(rows(c,"recorded_receipt"))==2 and get_cursor(cid)["watermark"]==1770000000016
        add_selected(database[1],"next",1770000000018)
        before=state(c)
        wrong=importer.import_source("ai_tools",since=SINCE,until=UNTIL,batch_size=1)
        assert wrong.status=="failed" and state(c)==before
        with monkeypatch.context() as p:
            p.setattr(importer,"persist_semantic_event",forbidden)
            p.setattr(adapter,"commit_cursors",forbidden)
            result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
        assert result.status=="done" and result.events==1
        assert len(rows(c,"recorded_receipt"))==3 and get_cursor(cid)["watermark"]==1770000000018
        assert importer.read_progress("ai_tools")["state"]=="done"
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        assert len(link(token,handle(c,"new:newp0"),lineage)["context_candidates"])==3
        assert first.receipt is not None


def test_release_fences_stale_material_and_cursor_preserves_history_and_resumes(database,tmp_path,monkeypatch):  # noqa: F811
    adapter,inst,cid,lineage,backup=selected_active(database,tmp_path,monkeypatch)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);c=get_conn()
        rec=CohortRecorder(lineage)
        enrollment=owner_enroll(rec,adapter,inst.locator,database[2],cid,"opencode-v1-message-part")
        add_partition(database[1],"new",1770000000010)
        first=owner_activate(rec,adapter,inst.locator,enrollment,"new")
        old_receipts=rows(c,"recorded_receipt")
        add_selected(database[1],"released-tail",1770000000016)
        stale=AiToolsSource(use_cursor=True,env={"HOME":str(database[0])})
        stale.select_recorded_instance(inst.locator)
        packet=importer._dedup_batch(list(stale.read(inst,SINCE,UNTIL)),__import__("penpal.sources.cleaning.config",fromlist=["load_cleaning_config"]).load_cleaning_config())
        assert len(packet)==1
        cursor=rows(c,"sync_cursors")
        plan=preview_release(rec,enrollment)
        assert "unknown" in commit_release(rec,plan)
        assert rows(c,"sync_cursors")==cursor and rows(c,"recorded_receipt")==old_receipts
        with pytest.raises(RecordingRefused):persist_semantic_event(packet[0],raise_when_blocked=True)
        with pytest.raises(RecordingRefused):stale.commit_cursors()
        with pytest.raises(RecordingRefused):rec.capture_selected(enrollment,"new",first.receipt,instance_locator=inst.locator)
        assert rows(c,"sync_cursors")==cursor
        assert importer.import_source("ai_tools",since=SINCE,until=UNTIL).status=="done"
        assert get_cursor(cid)["watermark"]==1770000000016
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        assert link(token,handle(c,"new:newp0"),lineage)["proof_state"]=="recorded_source_declaration"
        assert link(token,handle(c,"new:released-tail"),lineage)["context_candidates"]==[]
        assert rows(c,"recorded_receipt")==old_receipts


def test_pending_cancel_leaves_ordinary_capture_unchanged(database,tmp_path,monkeypatch):  # noqa: F811
    adapter,inst,cid,lineage,backup=selected_active(database,tmp_path,monkeypatch)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);c=get_conn()
        rec=CohortRecorder(lineage)
        enrollment=owner_enroll(rec,adapter,inst.locator,database[2],cid,"opencode-v1-message-part")
        cursor=rows(c,"sync_cursors")
        assert "unknown" in commit_release(rec,preview_release(rec,enrollment))
        assert rows(c,"sync_cursors")==cursor and not rows(c,"recorded_cohort_state")
        add_partition(database[1],"new",1770000000010)
        assert importer.import_source("ai_tools",since=SINCE,until=UNTIL).status=="done"
        assert not rows(c,"recorded_receipt")
        assert c.execute("SELECT mode FROM recorded_owner").fetchone()[0]=="cancelled"


def test_overbound_refuses_before_owner_and_default_ordinary_continues(database,tmp_path,monkeypatch):  # noqa: F811
    adapter,inst,cid=ordinary_baseline(database,monkeypatch)
    path=database[1]
    # 9 native root partitions, beyond explicit owner census bound.
    for i in range(7):
        add_partition(path,f"pre{i}",1770000000020+2*i)
    assert importer.import_source("ai_tools",since=SINCE,until=UNTIL).status=="done"
    flush_named_entity_backfill()
    lineage=ManagedLineage(tmp_path/"oversized-epoch",create=True)
    backup=prepare(lineage)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);c=get_conn()
        before=state(c)
        with pytest.raises(RecordingRefused):
            owner_enroll(CohortRecorder(lineage),adapter,inst.locator,database[2],cid,"opencode-v1-message-part")
        assert state(c)==before and not rows(c,"recorded_owner")
        # Refusal did not install any owner fence or pause actual ordinary source.
        add_old(path,1770000000040)
        assert importer.import_source("ai_tools",since=SINCE,until=UNTIL).status=="done"
        assert c.execute("SELECT COUNT(*) FROM raw_events WHERE external_id='ses:oldtailpart'").fetchone()[0]==1


def test_blocked_route_explicit_release_reports_gap_and_ordinary_resumes(database,tmp_path,monkeypatch):  # noqa: F811
    adapter,inst,cid,lineage,backup=selected_active(database,tmp_path,monkeypatch)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);c=get_conn()
        rec=CohortRecorder(lineage)
        enrollment=owner_enroll(rec,adapter,inst.locator,database[2],cid,"opencode-v1-message-part")
        add_partition(database[1],"new",1770000000010)
        first=owner_activate(rec,adapter,inst.locator,enrollment,"new")
        # Ordinary cursor cannot see this late partition's first record. The
        # bounded complete census refuses; release must not fake repair.
        add_partition(database[1],"late",1770000000001)
        add_old(database[1],1770000000020)
        before=state(c)
        result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
        assert result.status=="failed" and state(c)==before
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        assert link(token,handle(c,"new:newp0"),lineage)["proof_state"]=="recorded_source_declaration"
        plan=preview_release(rec,enrollment)
        coverage=commit_release(rec,plan)
        assert "unknown" in coverage and rows(c,"sync_cursors")==before["sync_cursors"]
        result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
        assert result.status=="done" and result.events==1
        assert c.execute("SELECT COUNT(*) FROM raw_events WHERE external_id='late:latep0'").fetchone()[0]==0
        assert get_cursor(cid)["watermark"]==1770000000020
        assert c.execute("SELECT receipt_id FROM recorded_receipt").fetchone()[0]==first.receipt
        assert link(token,handle(c,"new:newp0"),lineage)["proof_state"]=="recorded_source_declaration"


def test_release_confirmation_stale_after_route_and_retired_release_no_resurrection(database,tmp_path,monkeypatch):  # noqa: F811
    from penpal.services.purge import preview_purge,commit_purge
    from penpal.store.purge_contract import PurgeSelector
    adapter,inst,cid,lineage,backup=selected_active(database,tmp_path,monkeypatch)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);c=get_conn()
        rec=CohortRecorder(lineage)
        enrollment=owner_enroll(rec,adapter,inst.locator,database[2],cid,"opencode-v1-message-part")
        add_partition(database[1],"new",1770000000010)
        owner_activate(rec,adapter,inst.locator,enrollment,"new")
        plan=preview_release(rec,enrollment)
        add_selected(database[1],"more",1770000000016)
        assert importer.import_source("ai_tools",since=SINCE,until=UNTIL).status=="done"
        before=state(c)
        with pytest.raises(RecordingRefused):
            commit_release(rec,plan)
        assert state(c)==before
        commit_purge(preview_purge(PurgeSelector(source="ai_tools")))
        assert not rows(c,"recorded_receipt") and not rows(c,"recorded_cohort_state")
        assert c.execute("SELECT active FROM recorded_owner").fetchone()[0]==0
        # Retired fence refuses before release, no ordinary cursor movement.
        add_selected(database[1],"afterforget",1770000000020)
        cursor=rows(c,"sync_cursors")
        assert importer.import_source("ai_tools",since=SINCE,until=UNTIL).status=="failed"
        retired=preview_release(rec,enrollment)
        commit_release(rec,retired)
        assert rows(c,"sync_cursors")==cursor
        assert importer.import_source("ai_tools",since=SINCE,until=UNTIL).status=="done"
        assert c.execute("SELECT active FROM recorded_owner").fetchone()[0]==0 and not rows(c,"recorded_receipt")
        assert c.execute("SELECT COUNT(*) FROM raw_events WHERE external_id='new:afterforget'").fetchone()[0]==1


def test_release_waits_for_actual_owned_commit_and_rejects_stale_confirmation(database,tmp_path,monkeypatch):  # noqa: F811
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from penpal.sources import recorded_cohort
    from penpal.store.db import close
    adapter,inst,cid,lineage,backup=selected_active(database,tmp_path,monkeypatch)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database)
        rec=CohortRecorder(lineage)
        enrollment=owner_enroll(rec,adapter,inst.locator,database[2],cid,"opencode-v1-message-part")
        add_partition(database[1],"new",1770000000010)
        owner_activate(rec,adapter,inst.locator,enrollment,"new")
        plan=preview_release(rec,enrollment)
        add_selected(database[1],"concurrent-more",1770000000017)
        reached=threading.Event();finish=threading.Event();started=threading.Event()
        original=recorded_cohort._save_cursor_rows
        def delayed(*args):
            original(*args);reached.set()
            if not finish.wait(5):raise RuntimeError("fixture release timeout")
        monkeypatch.setattr(recorded_cohort,"_save_cursor_rows",delayed)
        close()
        def run_import():
            with prepared_scope(backup.database,lineage):
                try:return importer.import_source("ai_tools",since=SINCE,until=UNTIL)
                finally:close()
        def release():
            with prepared_scope(backup.database,lineage):
                started.set()
                try:
                    with pytest.raises(RecordingRefused):commit_release(rec,plan)
                finally:close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            running=pool.submit(run_import)
            assert reached.wait(5)
            releasing=pool.submit(release)
            assert started.wait(5) and not releasing.done()
            finish.set()
            assert running.result(timeout=5).status=="done"
            releasing.result(timeout=5)
        init_db(backup.database);c=get_conn()
        assert c.execute("SELECT mode FROM recorded_owner").fetchone()[0]=="cohort"
        assert get_cursor(cid)["watermark"]==1770000000017
        fresh=preview_release(rec,enrollment)
        assert "unknown" in commit_release(rec,fresh)


def test_released_current_cursor_same_id_recreation_fences_pre_churn_stamp(database,tmp_path,monkeypatch):  # noqa: F811
    adapter,inst,cid,lineage,backup=selected_active(database,tmp_path,monkeypatch)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);c=get_conn()
        rec=CohortRecorder(lineage)
        enrollment=owner_enroll(rec,adapter,inst.locator,database[2],cid,"opencode-v1-message-part")
        add_partition(database[1],"new",1770000000010)
        owner_activate(rec,adapter,inst.locator,enrollment,"new")
        commit_release(rec,preview_release(rec,enrollment))
        old=tuple(c.execute("SELECT cursor,last_success,last_error FROM sync_cursors WHERE source_id=?",(cid,)).fetchone())
        # First recreate the registration at a new id. Historical owner id
        # remains the original, no mutation of its retained identity.
        c.execute("DELETE FROM sync_cursors WHERE source_id=?",(cid,))
        c.execute("DELETE FROM sources WHERE id=?",(cid,));c.commit()
        fresh_id=ensure_source("ai_tools",inst.locator)
        assert fresh_id!=cid
        c.execute("INSERT INTO sync_cursors(source_id,cursor,last_success,last_error) VALUES(?,?,?,?)",(fresh_id,*old));c.commit()
        add_selected(database[1],"after-churn",1770000000020)
        stale=AiToolsSource(use_cursor=True,env={"HOME":str(database[0])})
        stale.select_recorded_instance(inst.locator)
        from penpal.sources.cleaning.config import load_cleaning_config
        packet=importer._dedup_batch(list(stale.read(inst,SINCE,UNTIL)),load_cleaning_config())
        assert len(packet)==1
        before_nonce=c.execute("SELECT nonce FROM recorded_lifetime WHERE id=?",(fresh_id,)).fetchone()[0]
        generation=c.execute("SELECT route_generation FROM recorded_owner").fetchone()[0]
        same_row=tuple(c.execute("SELECT * FROM sources WHERE id=?",(fresh_id,)).fetchone())
        # Ordinary delete/recreate with exactly same new ID, namespace and
        # cursor tuple. Owner originally bound the OLD id, so route generation
        # need not change; current registration nonce must still invalidate.
        c.execute("DELETE FROM sync_cursors WHERE source_id=?",(fresh_id,))
        c.execute("DELETE FROM sources WHERE id=?",(fresh_id,))
        c.execute("INSERT INTO sources VALUES(?,?,?,?,?,?,?)",same_row)
        c.execute("INSERT INTO sync_cursors(source_id,cursor,last_success,last_error) VALUES(?,?,?,?)",(fresh_id,*old));c.commit()
        assert c.execute("SELECT route_generation FROM recorded_owner").fetchone()[0]==generation
        assert c.execute("SELECT nonce FROM recorded_lifetime WHERE id=?",(fresh_id,)).fetchone()[0]!=before_nonce
        before=state(c)
        with pytest.raises(RecordingRefused):persist_semantic_event(packet[0],raise_when_blocked=True)
        with pytest.raises(RecordingRefused):stale.commit_cursors()
        assert state(c)==before
        actual=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
        assert actual.status=="done" and actual.events==1
        assert get_cursor(fresh_id)["watermark"]==1770000000020
        assert c.execute("SELECT COUNT(*) FROM raw_events WHERE external_id='new:after-churn'").fetchone()[0]==1
