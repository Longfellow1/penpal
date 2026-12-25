"""Actual ordinary capture -> staged declaration -> MCP memory transport."""
import asyncio
import json
import sqlite3

import pytest

from mcp.shared.memory import create_connected_server_and_client_session
from penpal.mcp.auth import create_grant,revoke_token
from penpal.mcp.server import build_server
from penpal.sources import importer, recorded_observer as observer
from penpal.sources.recorded_control import preview_release,commit_release
from penpal.sources.recorded_relation_recorder import Recorder
from penpal.store.db import init_db,get_conn
from penpal.store.recorded_stage import ManagedLineage,prepare,prepared_scope,restore
from penpal.store.recorded_relation_owner import RecordingRefused
from penpal.store.sync_repo import get_cursor
from penpal.services import purge
from penpal.store.purge_contract import PurgeSelector
from test_recorded_eligibility import corpus, SCHEMA, SINCE, UNTIL  # noqa: F401
from test_recorded_corroboration import add_message
from test_recorded_relation_recorder import rows


def stage(corpus,tmp_path):  # noqa: F811
    home,path,mid,cid=corpus
    lineage=ManagedLineage(tmp_path/"passive-epoch",create=True)
    backup=prepare(lineage)
    return home,path,mid,cid,lineage,backup


def add_first(path):
    with sqlite3.connect(path) as c:
        add_message(c,"chosen","request",1770000000010,"user",text="Invented request #123")
        c.execute("INSERT INTO part VALUES('request-sibling','request','chosen',1770000000010,1,?)",
                  (json.dumps({"type":"text","text":"Invented constraint sibling"}),))
        add_message(c,"chosen","reply",1770000000011,"assistant","request","Invented assistant response")
        add_message(c,"chosen","hidden",1770000000012,"assistant","request","Invented hidden witness")
        add_message(c,"other","outside",1770000000013,"user",text="Invented unrelated ordinary material")


def handle(external):
    c=get_conn()
    return "evd_"+str(c.execute("SELECT v.id FROM evidence v JOIN raw_events e ON e.id=v.event_id WHERE e.external_id=?",(external,)).fetchone()[0])


def wire(token,lineage,anchor):
    async def run():
        default=build_server(token_provider=lambda:token,client_provider=lambda:"reader")
        async with create_connected_server_and_client_session(default._mcp_server) as client:
            assert "get_event_evidence_preview" not in {t.name for t in (await client.list_tools()).tools}
        server=build_server(token_provider=lambda:token,client_provider=lambda:"reader",
                            experimental_event_preview=True,recorded_lineage=lineage)
        async with create_connected_server_and_client_session(server._mcp_server) as client:
            listed={t.name:t for t in (await client.list_tools()).tools}
            assert "get_event_evidence_preview" in listed
            assert "Private staged recorded" in listed["get_event_evidence_preview"].description
            response=await client.call_tool("get_event_evidence_preview",{"evidence_id":anchor})
            assert json.loads(response.content[0].text)==response.structuredContent
            return response.structuredContent
    return asyncio.run(run())


def test_ordinary_capture_actual_mcp_wire_and_append_original_removed(corpus,tmp_path,monkeypatch):  # noqa: F811
    from penpal.sources import sink
    original=sink.resolve_for_event
    def fixture_scope(conn,source,app_name,process_name=None,**kw):
        artifact=(json.loads(kw["metadata_json"]).get("artifact") or "") if kw.get("metadata_json") else ""
        if source=="ai_tools" and ":msg:hidden" in artifact:
            return "Private"
        return original(conn,source,app_name,process_name,**kw)
    monkeypatch.setattr(sink,"resolve_for_event",fixture_scope)
    home,path,mid,cid,lineage,backup=stage(corpus,tmp_path)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);rec=Recorder(lineage);c=get_conn()
        prior=get_cursor(cid);old_rows=rows(c,"raw_events")
        enrollment=observer.enroll_observer(rec,home,mid,cid,SCHEMA,"chosen")
        assert get_cursor(cid)==prior and rows(c,"raw_events")==old_rows
        add_first(path)
        result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
        assert result.status=="done" and result.events==5
        assert get_cursor(cid)["watermark"]==1770000000013
        assert len(rows(c,"recorded_binding"))==4
        assert len(rows(c,"recorded_receipt"))==4
        assert len(rows(c,"recorded_named_entity"))==4
        assert rows(c,"raw_events")[:len(old_rows)]==old_rows
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        anchor=handle("chosen:request-part");sibling=handle("chosen:request-sibling");reply=handle("chosen:reply-part")
        hidden=handle("chosen:hidden-part");outside=handle("other:outside-part")
        payload=wire(token,lineage,anchor)
        assert payload["proof_state"]=="recorded_source_declaration" and payload["event_membership"]=="unknown"
        visible={r["evidence_id"] for r in payload["context_candidates"]}
        assert visible=={sibling,reply} and hidden not in json.dumps(payload) and outside not in visible
        assert "Hidden witness" not in json.dumps(payload) and not payload["truncated"]
        assert wire(token,lineage,handle("chosen:chosen-p0"))["context_candidates"]==[]
        # Later native material with strictly later ordinary timestamp.
        with sqlite3.connect(path) as source:
            add_message(source,"chosen","later",1770000000015,"assistant","request","Invented later response")
        result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
        assert result.status=="done" and result.events==1
        assert len(rows(c,"recorded_receipt"))==5 and get_cursor(cid)["watermark"]==1770000000015
        later=handle("chosen:later-part")
        # A same-owner part with old ordinary timestamp is NOT captured by
        # current >watermark importer; never fabricate its declaration.
        with sqlite3.connect(path) as source:
            source.execute("INSERT INTO part VALUES('late-old-owner','request','chosen',1770000000016,1,?)",
                           (json.dumps({"type":"text","text":"Invented late part"}),))
        result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
        assert result.status=="done" and result.events==0
        assert len(rows(c,"recorded_receipt"))==5
        assert not c.execute("SELECT 1 FROM raw_events WHERE external_id='chosen:late-old-owner'").fetchone()
        path.unlink()  # only invented fixture source; after successful commits
        after=wire(token,lineage,anchor)
        assert {r["evidence_id"] for r in after["context_candidates"]}=={sibling,reply,later}
        assert after["original_state"]=="unknown"
        assert wire(token,lineage,hidden)==wire(token,lineage,"evd_999999")
        plan=preview_release(rec,enrollment);commit_release(rec,plan)
        assert get_cursor(cid)["watermark"]==1770000000015
        assert wire(token,lineage,anchor)["proof_state"]=="recorded_source_declaration"
        assert revoke_token(token)==1
        assert wire(token,lineage,anchor)["status"]=="permission_denied"


def test_graph_savepoint_failure_ordinary_capture_and_cursor_unchanged(corpus,tmp_path,monkeypatch):  # noqa: F811
    home,path,mid,cid,lineage,backup=stage(corpus,tmp_path)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);rec=Recorder(lineage);c=get_conn()
        observer.enroll_observer(rec,home,mid,cid,SCHEMA,"chosen")
        add_first(path)
        # Fail after graph receipt was inserted, not just before graph write.
        from penpal.sources import recorded_entity_projection
        def fail(*args):raise RecordingRefused("invented graph failure")
        with monkeypatch.context() as m:
            m.setattr(recorded_entity_projection,"plan",fail)
            result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
        assert result.status=="done" and result.events==5
        assert get_cursor(cid)["watermark"]==1770000000013
        assert not rows(c,"recorded_receipt") and not rows(c,"recorded_binding")
        assert not rows(c,"recorded_node") and not rows(c,"recorded_edge") and not rows(c,"recorded_named_entity")
        assert len(rows(c,"raw_events"))==9  # initial four + five ordinary
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        payload=wire(token,lineage,handle("chosen:request-part"))
        assert payload["proof_state"]=="unknown" and payload["context_candidates"]==[]


def test_stale_witness_after_release_keeps_ordinary_capture(corpus,tmp_path):  # noqa: F811
    home,path,mid,cid,lineage,backup=stage(corpus,tmp_path)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);rec=Recorder(lineage);c=get_conn()
        enrollment=observer.enroll_observer(rec,home,mid,cid,SCHEMA,"chosen")
        add_first(path)
        plugin=importer.get_source("ai_tools");inst=plugin.discover()[0]
        events=list(plugin.read(inst,SINCE,UNTIL))
        assert any(e.recorded_observation is not None for e in events)
        commit_release(rec,preview_release(rec,enrollment))
        from penpal.sources.sink import persist_semantic_event
        for event in events:
            assert persist_semantic_event(event,raise_when_blocked=True)>0
        plugin.commit_cursors()
        assert not rows(c,"recorded_receipt") and not rows(c,"recorded_binding")
        assert len(rows(c,"raw_events"))==9 and get_cursor(cid)["watermark"]==1770000000013


def test_forget_remove_passive_derived_and_backup(corpus,tmp_path):  # noqa: F811
    home,path,mid,cid,lineage,backup=stage(corpus,tmp_path)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);c=get_conn();rec=Recorder(lineage)
        observer.enroll_observer(rec,home,mid,cid,SCHEMA,"chosen")
        add_first(path)
        assert importer.import_source("ai_tools",since=SINCE,until=UNTIL).status=="done"
        assert rows(c,"recorded_receipt")
        plan=purge.preview_purge(PurgeSelector(source="ai_tools"))
        assert dict(plan.counts)["recorded_receipt"]>0
        purge.commit_purge(plan)
        assert not rows(c,"recorded_receipt") and not rows(c,"recorded_cohort_state")
        # Retired observer no ordinary root guard. Fresh normal event accepted.
        with sqlite3.connect(path) as source:
            add_message(source,"chosen","fresh-after-forget",1770000000018,"user",text="Invented fresh ordinary")
        assert importer.import_source("ai_tools",since=SINCE,until=UNTIL).status=="done"
        assert handle("chosen:fresh-after-forget-part")
        assert not rows(c,"recorded_receipt")
        with pytest.raises(RecordingRefused):
            observer.enroll_observer(rec,home,mid,cid,SCHEMA,"chosen")
        assert not backup.path.exists()  # actual forget backup cleanup


def test_managed_restore_removes_observer_relation_and_stale_scope(corpus,tmp_path):  # noqa: F811
    home,path,mid,cid,lineage,backup=stage(corpus,tmp_path)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);c=get_conn();rec=Recorder(lineage)
        observer.enroll_observer(rec,home,mid,cid,SCHEMA,"chosen")
        add_first(path)
        assert importer.import_source("ai_tools",since=SINCE,until=UNTIL).status=="done"
        assert rows(c,"recorded_receipt")
        restore(lineage,backup)
    init_db(backup.database);c=get_conn()
    assert c.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]==45
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'recorded_*'").fetchone()
    with pytest.raises(RecordingRefused):
        build_server(experimental_event_preview=True,recorded_lineage=lineage)


def test_selected_native_overbound_ordinary_receipts_continue(corpus,tmp_path,monkeypatch):  # noqa: F811
    home,path,mid,cid,lineage,backup=stage(corpus,tmp_path)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);rec=Recorder(lineage);c=get_conn()
        observer.enroll_observer(rec,home,mid,cid,SCHEMA,"chosen")
        with sqlite3.connect(path) as source:
            for i in range(130):
                add_message(source,"chosen",f"extra-{i}",1770000000010+i,"user",text=f"Invented extra {i}")
        def forbidden(*args,**kwargs):pytest.fail("selected observer preflight overbound must not scan declaration")
        monkeypatch.setattr(observer,"scan",forbidden)
        result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
        assert result.status=="done" and result.events==130
        assert get_cursor(cid)["watermark"]==1770000000139
        assert not rows(c,"recorded_receipt") and len(rows(c,"raw_events"))==134


def test_source_stamp_race_keeps_ordinary_observation_graph_unknown(corpus,tmp_path,monkeypatch):  # noqa: F811
    home,path,mid,cid,lineage,backup=stage(corpus,tmp_path)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);c=get_conn();rec=Recorder(lineage)
        observer.enroll_observer(rec,home,mid,cid,SCHEMA,"chosen")
        add_first(path)
        original=observer.ObserverProbe.finish
        def mutate(self,acquisition,observation,unchanged):
            assert observation is not None
            # Source changed after the read transaction, prior observation
            # remains legitimate ordinary material, no recorded witness.
            with sqlite3.connect(path) as src:
                src.execute("UPDATE part SET data=json_set(data,'$.text','Invented later update') WHERE id='reply-part'")
            return original(self,acquisition,observation,unchanged)
        monkeypatch.setattr(observer.ObserverProbe,"finish",mutate)
        result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
        assert result.status=="done" and result.events==5
        assert len(rows(c,"raw_events"))==9 and not rows(c,"recorded_receipt")


def test_stale_policy_revoke_reenable_witness_does_not_fence_normal_cursor(corpus,tmp_path):  # noqa: F811
    from penpal.capture.capture_control import set_source_enabled
    from penpal.sources.sink import persist_semantic_event
    home,path,mid,cid,lineage,backup=stage(corpus,tmp_path)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);rec=Recorder(lineage);c=get_conn()
        observer.enroll_observer(rec,home,mid,cid,SCHEMA,"chosen")
        add_first(path)
        plugin=importer.get_source("ai_tools");events=list(plugin.read(plugin.discover()[0],SINCE,UNTIL))
        assert any(e.recorded_observation is not None for e in events)
        set_source_enabled("ai_tools",False);set_source_enabled("ai_tools",True)
        for event in events:
            assert persist_semantic_event(event,raise_when_blocked=True)>0
        plugin.commit_cursors()
        assert not rows(c,"recorded_receipt") and len(rows(c,"raw_events"))==9
        assert get_cursor(cid)["watermark"]==1770000000013


def test_merged_transient_witness_and_old_namespace_refusal(corpus,tmp_path):  # noqa: F811
    from penpal.sources.sink import persist_semantic_event
    home,path,mid,cid,lineage,backup=stage(corpus,tmp_path)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);rec=Recorder(lineage);c=get_conn()
        enrollment=observer.enroll_observer(rec,home,mid,cid,SCHEMA,"chosen")
        with pytest.raises(RecordingRefused):
            observer.enroll_observer(rec,home,mid,cid,SCHEMA,"chosen")
        add_first(path)
        plugin=importer.get_source("ai_tools");events=list(plugin.read(plugin.discover()[0],SINCE,UNTIL))
        for event in events:
            # Actual ordinary sink accepts legitimate normalized events after
            # cleaning; a merged event cannot produce one exact declaration.
            event.metadata["dedup_count"]=2
            assert persist_semantic_event(event,raise_when_blocked=True)>0
        plugin.commit_cursors()
        assert not rows(c,"recorded_receipt") and len(rows(c,"raw_events"))==9
        commit_release(rec,preview_release(rec,enrollment))
        with pytest.raises(RecordingRefused):
            observer.enroll_observer(rec,home,mid,cid,SCHEMA,"chosen")


def test_catalog_change_after_ordinary_snapshot_observer_abstains(corpus,tmp_path):  # noqa: F811
    from penpal.sources.sink import persist_semantic_event
    home,path,mid,cid,lineage,backup=stage(corpus,tmp_path)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);rec=Recorder(lineage);c=get_conn()
        observer.enroll_observer(rec,home,mid,cid,SCHEMA,"chosen")
        add_first(path)
        plugin=importer.get_source("ai_tools");events=list(plugin.read(plugin.discover()[0],SINCE,UNTIL))
        assert any(e.recorded_observation is not None for e in events)
        marker=home/".penpal/catalog/opencode.disabled"
        assert marker.is_relative_to(home)
        marker.parent.mkdir(parents=True,exist_ok=True);marker.write_text("")
        for event in events:
            assert persist_semantic_event(event,raise_when_blocked=True)>0
        plugin.commit_cursors()
        assert not rows(c,"recorded_receipt") and len(rows(c,"raw_events"))==9
        assert get_cursor(cid)["watermark"]==1770000000013


@pytest.mark.parametrize("hook",["begin","acquire","finish","annotate_event"])
def test_optional_source_probe_exception_keeps_actual_ordinary_capture(corpus,tmp_path,monkeypatch,hook):  # noqa: F811
    home,path,mid,cid,lineage,backup=stage(corpus,tmp_path)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);rec=Recorder(lineage);c=get_conn()
        observer.enroll_observer(rec,home,mid,cid,SCHEMA,"chosen")
        add_first(path)
        original=getattr(observer.ObserverProbe,hook)
        def fail(*args):
            # Fault after actual hook work, including witness attachment.
            original(*args)
            raise RuntimeError("invented optional observer hook fault")
        monkeypatch.setattr(observer.ObserverProbe,hook,fail)
        result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
        assert result.status=="done" and result.events==5
        assert get_cursor(cid)["watermark"]==1770000000013
        assert len(rows(c,"raw_events"))==9 and not rows(c,"recorded_receipt")


def test_staged_optional_postcommit_enrichment_fault_keeps_ordinary_cursor(corpus,tmp_path,monkeypatch):  # noqa: F811
    from penpal.sources import sink
    home,path,mid,cid,lineage,backup=stage(corpus,tmp_path)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);rec=Recorder(lineage);c=get_conn()
        observer.enroll_observer(rec,home,mid,cid,SCHEMA,"chosen")
        add_first(path)
        # Optional observer qualification refused; canonical material commits.
        # Then ordinary stage enrichment writes within its own txn and fails.
        def graph_fail(*args):raise RecordingRefused("invented optional graph refusal")
        monkeypatch.setattr(observer,"record_observed",graph_fail)
        def enrichment_fail(row_id,event):
            c.execute("UPDATE raw_events SET metadata_json='{}' WHERE id=?",(row_id,))
            raise RuntimeError("invented optional postcommit enrichment fault")
        monkeypatch.setattr(sink,"_backfill_named_entities",enrichment_fail)
        result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
        assert result.status=="done" and result.events==5
        assert get_cursor(cid)["watermark"]==1770000000013
        assert len(rows(c,"raw_events"))==9 and not rows(c,"recorded_receipt")
        assert not c.in_transaction
        assert c.execute("SELECT metadata_json FROM raw_events WHERE external_id='chosen:request-part'").fetchone()[0]!="{}"


def test_enrollment_catalog_race_no_owner_row(corpus,tmp_path,monkeypatch):  # noqa: F811
    from penpal.sources.verify_evidence import Unsupported
    home,path,mid,cid,lineage,backup=stage(corpus,tmp_path)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);rec=Recorder(lineage);c=get_conn()
        original=observer._baseline
        def change(*args):
            result=original(*args)
            marker=home/".penpal/catalog/opencode.disabled"
            assert marker.is_relative_to(home)
            marker.parent.mkdir(parents=True,exist_ok=True);marker.write_text("")
            return result
        monkeypatch.setattr(observer,"_baseline",change)
        prior=get_cursor(cid)
        with pytest.raises((RecordingRefused,Unsupported)):
            observer.enroll_observer(rec,home,mid,cid,SCHEMA,"chosen")
        assert not rows(c,"recorded_owner") and not rows(c,"recorded_cohort_state") and get_cursor(cid)==prior


def test_core_ordinary_parser_failure_is_not_swallowed(corpus,tmp_path,monkeypatch):  # noqa: F811
    from penpal.sources.recipes.engine import RecipeEngine
    home,path,mid,cid,lineage,backup=stage(corpus,tmp_path)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);rec=Recorder(lineage);c=get_conn()
        observer.enroll_observer(rec,home,mid,cid,SCHEMA,"chosen")
        add_first(path)
        def core_fail(*args):raise RuntimeError("invented actual ordinary parser failure")
        monkeypatch.setattr(RecipeEngine,"_evaluate_record",core_fail)
        prior=get_cursor(cid)
        result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
        assert result.status=="failed" and get_cursor(cid)==prior and not rows(c,"recorded_receipt")
        assert len(rows(c,"raw_events"))==4


def test_recorded_postcommit_projection_fault_preserves_canonical_and_graph(corpus,tmp_path,monkeypatch):  # noqa: F811
    from penpal.sources import recorded_entity_projection
    home,path,mid,cid,lineage,backup=stage(corpus,tmp_path)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);rec=Recorder(lineage);c=get_conn()
        observer.enroll_observer(rec,home,mid,cid,SCHEMA,"chosen")
        add_first(path)
        def fail(*args):raise RuntimeError("invented postcommit projection fault")
        monkeypatch.setattr(recorded_entity_projection,"complete",fail)
        result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
        assert result.status=="done" and result.events==5
        assert get_cursor(cid)["watermark"]==1770000000013
        assert len(rows(c,"recorded_receipt"))==4 and len(rows(c,"raw_events"))==9
        assert all(r[-1] is None for r in rows(c,"recorded_named_entity"))
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        payload=wire(token,lineage,handle("chosen:request-part"))
        assert payload["proof_state"]=="recorded_source_declaration" and "named_entities" not in payload["anchor"]


def test_optional_observer_resolver_fault_preserves_ordinary_dispatch(corpus,tmp_path,monkeypatch):  # noqa: F811
    home,path,mid,cid,lineage,backup=stage(corpus,tmp_path)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);rec=Recorder(lineage);c=get_conn()
        observer.enroll_observer(rec,home,mid,cid,SCHEMA,"chosen")
        add_first(path)
        actual=observer.resolve_observer
        def fail(*args):
            assert actual(*args) is not None
            raise RuntimeError("invented optional resolver fault")
        monkeypatch.setattr(observer,"resolve_observer",fail)
        result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
        assert result.status=="done" and result.events==5
        assert get_cursor(cid)["watermark"]==1770000000013
        assert len(rows(c,"raw_events"))==9 and not rows(c,"recorded_receipt")
