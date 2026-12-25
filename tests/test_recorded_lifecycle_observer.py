"""M8.2b frozen controls on real ordinary importer and isolated lifecycle."""
# ruff: noqa: F811 -- imported pytest fixtures intentionally shadowed by arguments
from dataclasses import replace
import json
import sqlite3

import pytest

from penpal.mcp.auth import revoke_token,create_grant
from penpal.services import recorded_lifecycle as life,purge
from penpal.sources import importer,recorded_observer as observer,sink
from penpal.store.db import get_conn,close,init_db
from penpal.store.purge_contract import PurgeSelector
from penpal.store.recorded_relation_owner import RecordingRefused
from penpal.store.sync_repo import get_cursor
from test_recorded_lifecycle import profile,activate  # noqa: F401
from test_recorded_eligibility import corpus,SINCE,UNTIL  # noqa: F401
from test_recorded_corroboration import add_message


def source(profile):
    return profile[0]/".local/share/opencode/opencode.db"


def add(profile,partition="chosen",label="new",stamp=1770000000010,text="Invented issue #123"):
    with sqlite3.connect(source(profile)) as conn:
        add_message(conn,partition,label,stamp,"user",text=text)


def enroll(profile):
    _,_,lineage,token,selection=profile
    activate(profile)
    return life.enroll_passive_observer(lineage,selection,token,"fixture-reader")


def capture(profile,token=None):
    _,_,lineage,original,selection=profile
    return life.passive_capture_scope(lineage,selection,token or original,"fixture-reader")


def run():
    result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
    sink.flush_named_entity_backfill()
    assert result.status=="done",result
    return result


def graph():
    conn=get_conn()
    return tuple(tuple(r) for r in conn.execute("""SELECT e.external_id,b.bucket FROM recorded_binding b
        JOIN raw_events e ON e.id=b.event_id ORDER BY e.external_id"""))


def row(label):
    return get_conn().execute("SELECT * FROM raw_events WHERE external_id=?",(label+":new-part",)).fetchone()


def test_new_only_selected_real_importer_no_public_scope(profile):
    add(profile,label="old",stamp=1770000000008)
    assert run().events==1 and not graph()
    enrollment=enroll(profile)
    _,_,lineage,token,selection=profile
    assert life.enroll_passive_observer(lineage,selection,token,"fixture-reader")==enrollment
    add(profile);add(profile,"other","unrelated",1770000000011)
    with capture(profile):assert run().events==2
    assert graph()==(("chosen:new-part","Work"),)
    conn=get_conn();assert conn.execute("SELECT mode FROM recorded_owner").fetchone()[0]=="observing"
    assert conn.execute("SELECT count(*) FROM recorded_named_entity").fetchone()[0]==0
    assert get_cursor(selection.cursor_id)["watermark"]==1770000000011
    with capture(profile):assert run().events==0
    assert graph()==(("chosen:new-part","Work"),)
    # Same-client fresh grant never inherits any graph scope.
    fresh=create_grant("fixture-reader",buckets=["Work"],sources=["ai_tools"])
    with pytest.raises(RecordingRefused):
        with capture(profile,fresh):pass
    # Ordinary no-context capture always continues, without new graph.
    add(profile,label="ordinary",stamp=1770000000012)
    assert run().events==1 and graph()==(("chosen:new-part","Work"),)


def test_canonical_named_entities_and_graph_failure_savepoint(profile,monkeypatch):
    enroll(profile);add(profile)
    monkeypatch.setattr(sink,"extract_named_entities",lambda event:["fixture_entity"])
    original=observer.record_observed
    def fault(*args,**kwargs):
        original(*args,**kwargs);raise RuntimeError("fixture graph fault")
    monkeypatch.setattr(observer,"record_observed",fault)
    with capture(profile):assert run().events==1
    assert not graph()
    conn=get_conn();row_=row("chosen")
    assert row_ and json.loads(row_["metadata_json"])["entities"]["named_entities"]==["fixture_entity"]
    assert conn.execute("SELECT count(*) FROM recorded_receipt").fetchone()[0]==0
    assert conn.execute("SELECT count(*) FROM recorded_node").fetchone()[0]==0
    assert get_cursor(profile[4].cursor_id)["watermark"]==1770000000010
    assert conn.execute("SELECT count(*) FROM evidence WHERE event_id=?",(row_["id"],)).fetchone()[0]==1


def test_canonical_named_entities_success_bound_final_metadata(profile,monkeypatch):
    enroll(profile);add(profile)
    monkeypatch.setattr(sink,"extract_named_entities",lambda event:["fixture_entity"])
    with capture(profile):assert run().events==1
    assert graph()==(("chosen:new-part","Work"),)
    assert json.loads(row("chosen")["metadata_json"])["entities"]["named_entities"]==["fixture_entity"]
    assert get_conn().execute("SELECT count(*) FROM recorded_named_entity").fetchone()[0]==0


@pytest.mark.parametrize("race",["retire","revoke","source_lifetime"])
def test_authority_changes_between_read_and_writer(profile,monkeypatch,race):
    enroll(profile);add(profile)
    original=importer._dedup_batch
    def changed(batch,config):
        result=original(batch,config)
        if race=="retire":life.retire(profile[2].path,expected_generation=1)
        elif race=="revoke":revoke_token(profile[3])
        else:
            conn=get_conn();sid=profile[4].cursor_id
            conn.execute("UPDATE sources SET enabled=0 WHERE id=?",(sid,))
            conn.execute("UPDATE sources SET enabled=1 WHERE id=?",(sid,));conn.commit()
        return result
    monkeypatch.setattr(importer,"_dedup_batch",changed)
    with capture(profile):assert run().events==1
    assert row("chosen") and not graph()
    assert get_cursor(profile[4].cursor_id)["watermark"]==1770000000010


def test_actual_persisted_bucket_must_match_selection(profile,monkeypatch):
    enroll(profile);add(profile)
    monkeypatch.setattr(sink,"resolve_for_event",lambda *a,**kw:"Private")
    with capture(profile):assert run().events==1
    assert row("chosen")["bucket"]=="Private" and not graph()


def test_optional_observation_failure_keeps_material(profile,monkeypatch):
    enroll(profile);add(profile)
    def fault(*_):raise RuntimeError("fixture probe failure")
    monkeypatch.setattr(observer.ObserverProbe,"acquire",fault)
    with capture(profile):assert run().events==1
    assert row("chosen") and not graph()


def test_stale_context_witness_after_exit_never_binds(profile):
    enroll(profile);add(profile)
    plugin=importer.get_source("ai_tools");inst=plugin.discover()[0]
    with capture(profile):
        events=list(plugin.read(inst,SINCE,UNTIL))
        event=next(e for e in events if e.external_id=="chosen:new-part")
        assert event.recorded_observation is not None
    with capture(profile):  # different capture nonce
        assert sink.persist_semantic_event(event)>0
    sink.flush_named_entity_backfill()
    assert row("chosen") and not graph()


def test_outer_material_rollback_after_graph_write(profile,monkeypatch):
    enroll(profile);add(profile)
    original=observer.record_observed
    def fault(*args,**kw):
        original(*args,**kw);raise KeyboardInterrupt("fixture outer rollback")
    monkeypatch.setattr(observer,"record_observed",fault)
    with capture(profile):
        with pytest.raises(KeyboardInterrupt):run()
    assert not row("chosen") and not graph()
    assert get_conn().execute("SELECT count(*) FROM recorded_receipt").fetchone()[0]==0
    assert get_cursor(profile[4].cursor_id)["watermark"]<1770000000010


def test_forget_removes_derived_graph_and_keeps_ordinary(profile):
    enroll(profile);add(profile)
    with capture(profile):assert run().events==1
    assert graph()
    victim=row("chosen")
    plan=purge.preview_purge(PurgeSelector(source="ai_tools",since=victim["ts_start"],until=victim["ts_start"]))
    actual=purge.commit_purge(plan)
    assert actual.backup_cleanup_complete and not graph() and not row("chosen")
    with pytest.raises(RecordingRefused):
        with capture(profile):pass
    add(profile,label="ordinary",stamp=1770000000011)
    assert run().events==1 and not graph()


def test_corrupt_owner_mode_cannot_fence_ordinary_writer(profile):
    enroll(profile);add(profile)
    conn=get_conn();conn.execute("UPDATE recorded_owner SET mode='cohort'");conn.commit()
    with pytest.raises(RecordingRefused):
        with capture(profile):pass
    assert run().events==1
    assert row("chosen") and not graph()
    assert get_cursor(profile[4].cursor_id)["watermark"]==1770000000010


def test_retirement_clears_exact_observer_receipts_only(profile):
    enrollment=enroll(profile);add(profile)
    with capture(profile):assert run().events==1
    assert graph()
    result=life.retire(profile[2].path,expected_generation=1)
    assert result.generation==2 and not graph() and row("chosen")
    owner=get_conn().execute("SELECT active,mode FROM recorded_owner WHERE enrollment=?",(enrollment,)).fetchone()
    assert tuple(owner)==(0,"observer_released")
    add(profile,label="ordinary",stamp=1770000000011)
    assert run().events==1 and not graph()


def test_cursor_fault_replay_no_duplicate_graph(profile,monkeypatch):
    enroll(profile);add(profile)
    from penpal.store import sync_repo
    prior=get_cursor(profile[4].cursor_id)
    def fail(*a,**kw):raise RuntimeError("fixture cursor storage fails")
    with monkeypatch.context() as m:
        m.setattr(sync_repo,"save_cursor",fail)
        with capture(profile):run()  # Legacy importer reports done; check actual cursor.
    assert get_cursor(profile[4].cursor_id)==prior
    assert row("chosen") and graph()==(("chosen:new-part","Work"),)
    with capture(profile):assert run().events==1
    assert graph()==(("chosen:new-part","Work"),)
    assert get_cursor(profile[4].cursor_id)["watermark"]==1770000000010
    conn=get_conn()
    assert conn.execute("SELECT count(*) FROM evidence WHERE event_id=?",(row("chosen")["id"],)).fetchone()[0]==1
    assert conn.execute("SELECT count(*) FROM recorded_receipt").fetchone()[0]==1


def test_failed_pre_graph_metadata_returns_to_ordinary_backfill(profile,monkeypatch):
    enroll(profile);add(profile)
    calls=[]
    def extract(event):
        calls.append(event.external_id)
        if len(calls)==1:raise RuntimeError("fixture transient metadata failure")
        return ["fixture_entity"]
    monkeypatch.setattr(sink,"extract_named_entities",extract)
    with capture(profile):assert run().events==1
    assert not graph() and calls==["chosen:new-part","chosen:new-part"]
    assert json.loads(row("chosen")["metadata_json"])["entities"]["named_entities"]==["fixture_entity"]


def test_canonical_redaction_change_denies_native_binding(profile,monkeypatch):
    enroll(profile);add(profile)
    real=sink.redact_event
    def redacted(event,*args,**kwargs):
        result=real(event,*args,**kwargs)
        return replace(result,intent="Invented redacted") if event.external_id=="chosen:new-part" else result
    monkeypatch.setattr(sink,"redact_event",redacted)
    with capture(profile):assert run().events==1
    assert row("chosen")["content_text"]=="Invented redacted" and not graph()


def test_capture_subclass_and_reverse_scope_cannot_bypass(profile):
    from penpal.store.recorded_stage import current_passive_capture,passive_capture,prepared_scope
    from penpal.sources.recorded_lifecycle_access import CaptureAccess
    enroll(profile);add(profile)
    with capture(profile):
        good=current_passive_capture()
        with pytest.raises(RecordingRefused):
            with prepared_scope(profile[1],profile[2]):pass
    class Fake(CaptureAccess):
        def check(self,_):return True
    fake=Fake(good.lineage,good.selection,good.token,good.client,good.enrollment,good.nonce)
    revoke_token(profile[3])
    with passive_capture(fake):assert run().events==1
    assert row("chosen") and not graph()


def test_baseline_or_existing_graph_corruption_denies_capture(profile):
    enroll(profile)
    conn=get_conn()
    baseline=json.loads(conn.execute("SELECT census FROM recorded_cohort_state").fetchone()[0])
    baseline["excluded"]=[]
    conn.execute("UPDATE recorded_cohort_state SET census=?",(json.dumps(baseline),));conn.commit()
    with pytest.raises(RecordingRefused):
        with capture(profile):pass
    add(profile)
    assert run().events==1 and not graph()


@pytest.mark.parametrize("mock_entities",[True,False])
def test_exact_canonical_signature_off_vs_on_same_disposable_inputs(profile,monkeypatch,mock_entities):
    home,db,_,_,selection=profile
    base_store=home/"initial-store.sqlite";base_source=home/"initial-source.sqlite"
    with sqlite3.connect(base_store) as dest:get_conn().backup(dest)
    with sqlite3.connect(source(profile)) as src,sqlite3.connect(base_source) as dest:src.backup(dest)
    if mock_entities:monkeypatch.setattr(sink,"extract_named_entities",lambda event:["fixture_entity"])
    def populate():
        add(profile);add(profile,"other","mixed",1770000000011,"Invented other #456")
    def signature():
        conn=get_conn()
        def records(table):
            return [tuple((k,r[k]) for k in r.keys() if k!="created_at") for r in conn.execute(f"SELECT * FROM {table} ORDER BY id")]
        return (records("raw_events"),records("evidence"),
            tuple(tuple(r) for r in conn.execute("SELECT rowid FROM raw_events_fts WHERE raw_events_fts MATCH 'Invented' ORDER BY rowid")),
            {k:v for k,v in get_cursor(selection.cursor_id).items() if k not in ("db_mtime","wal_mtime")})
    enroll(profile);populate()
    with capture(profile):assert run().events==2
    assert graph()==(("chosen:new-part","Work"),)
    on=signature()
    values=json.loads(row("chosen")["metadata_json"])["entities"]["named_entities"]
    assert ("fixture_entity" if mock_entities else "#123") in values
    # Restoring intentionally synthetic pre-activation baseline to rerun the
    # same input; not a claim of supported arbitrary production rollback.
    close()
    with sqlite3.connect(base_store) as src,sqlite3.connect(db) as dest:src.backup(dest)
    with sqlite3.connect(base_source) as src,sqlite3.connect(source(profile)) as dest:src.backup(dest)
    init_db(db)
    populate();assert run().events==2 and not graph()
    assert signature()==on


def test_copied_context_after_owner_scope_exit_is_inert(profile):
    from contextvars import copy_context
    enroll(profile);add(profile)
    with capture(profile):
        inherited=copy_context()
    assert inherited.run(run).events==1
    assert row("chosen") and not graph()


def test_revoke_by_source_disable_does_not_advance_canonical_cursor(profile,monkeypatch):
    from penpal.capture.capture_control import set_source_enabled
    enroll(profile);add(profile)
    prior=get_cursor(profile[4].cursor_id)
    original=importer._dedup_batch
    def disabled(batch,config):
        result=original(batch,config);set_source_enabled("ai_tools",False);return result
    with monkeypatch.context() as m:
        m.setattr(importer,"_dedup_batch",disabled)
        with capture(profile):
            result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
    assert result.status=="failed" and not row("chosen") and not graph()
    assert get_cursor(profile[4].cursor_id)==prior
    set_source_enabled("ai_tools",True)
    assert run().events==1 and row("chosen") and not graph()


def test_concurrent_retire_waits_for_writer_then_revokes_graph(profile,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    enroll(profile);add(profile)
    started=Event();future=[]
    original=observer.record_observed
    def retire():
        started.set()
        return life.retire(profile[2].path,expected_generation=1)
    with ThreadPoolExecutor(max_workers=1) as pool:
        def racing(*args,**kwargs):
            future.append(pool.submit(retire))
            assert started.wait(2)
            return original(*args,**kwargs)
        monkeypatch.setattr(observer,"record_observed",racing)
        with capture(profile):assert run().events==1
        assert future and future[0].result(timeout=5).generation==2
    assert row("chosen") and not graph()
    assert get_cursor(profile[4].cursor_id)["watermark"]==1770000000010


def test_lifecycle_graph_not_public_or_private_stage_served(profile):
    import asyncio
    from mcp.shared.memory import create_connected_server_and_client_session
    from penpal.mcp.server import build_server
    from penpal.store.recorded_stage import prepared_scope
    enroll(profile);add(profile)
    with capture(profile):assert run().events==1
    assert graph()
    default=build_server(token_provider=lambda:profile[3],client_provider=lambda:"fixture-reader")
    async def inspect():
        async with create_connected_server_and_client_session(default._mcp_server) as session:
            assert "get_event_evidence_preview" not in {t.name for t in (await session.list_tools()).tools}
    asyncio.run(inspect())
    with prepared_scope(profile[1],profile[2]):
        with pytest.raises(RecordingRefused):
            build_server(token_provider=lambda:profile[3],client_provider=lambda:"fixture-reader",
                         experimental_event_preview=True,recorded_lineage=profile[2])


@pytest.mark.parametrize("backup_mode",["clone","retired_restore"])
def test_existing_graph_clone_or_retired_restore_is_inert(profile,backup_mode):
    home,db,lineage,token,_=profile
    enroll(profile);add(profile)
    with capture(profile):assert run().events==1
    assert graph()==(("chosen:new-part","Work"),)
    saved=home/"old-on.sqlite"
    with sqlite3.connect(saved) as dest:get_conn().backup(dest)
    if backup_mode=="clone":
        close();init_db(saved)
    else:
        life.retire(lineage.path,expected_generation=1)
        close()
        with sqlite3.connect(saved) as src,sqlite3.connect(db) as dest:src.backup(dest)
        init_db(db)
    with pytest.raises(RecordingRefused):
        with capture(profile):pass
    add(profile,label="later",stamp=1770000000011)
    assert run().events==1
    # Old graph may be retained in copied bytes; no new graph or route/serve.
    assert graph()==(("chosen:new-part","Work"),)
    assert get_conn().execute("SELECT 1 FROM raw_events WHERE external_id='chosen:later-part'").fetchone()


def test_rebucket_withdraws_graph_but_preserves_ordinary_capture(profile,monkeypatch):
    from penpal.config import Config
    from penpal.store import buckets
    enroll(profile);add(profile)
    with capture(profile):assert run().events==1
    assert graph()
    cfg=Config.model_validate({"buckets":{"source_defaults":{"ai_tools":"Private"}}})
    monkeypatch.setattr(Config,"load",classmethod(lambda cls,**kw:cfg))
    buckets.reset_cache()
    try:
        assert buckets.reapply_buckets(get_conn())==5
        assert not graph() and row("chosen")["bucket"]=="Private"
        with pytest.raises(RecordingRefused):
            with capture(profile):pass
        add(profile,label="later",stamp=1770000000011)
        assert run().events==1 and not graph()
        assert get_conn().execute("SELECT bucket FROM raw_events WHERE external_id='chosen:later-part'").fetchone()[0]=="Private"
    finally:buckets.reset_cache()


def test_unversioned_private_fixture_is_not_compatible_lifecycle():
    from penpal.store.recorded_relation_owner import _compatible_lifecycle
    with sqlite3.connect(":memory:") as conn:
        assert not _compatible_lifecycle(conn)
