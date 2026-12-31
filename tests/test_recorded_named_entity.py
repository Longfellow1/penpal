"""Actual staged coordinator's postcommit named-entity parity and lifecycle."""
import json
import sqlite3
from dataclasses import replace

import pytest

from penpal.mcp.auth import create_grant
from penpal.sources import recorded_entity_projection as projection
from penpal.sources.recorded_cohort import CohortRecorder
from penpal.sources.recorded_control import owner_enroll,owner_activate,preview_release,commit_release
from penpal.sources.entity_extractor import extract_named_entities
from penpal.store.db import init_db,get_conn
from penpal.store.recorded_stage import prepared_scope
from penpal.services import purge
from penpal.store.purge_contract import PurgeSelector
from test_native_sql_fixture_host import database  # noqa: F401
from test_recorded_cutover import selected_active,link
from test_recorded_cohort import add_partition,add_old,handle,state
from test_recorded_relation_recorder import rows

pytestmark=pytest.mark.usefixtures("own_db")


def active(database,tmp_path,monkeypatch):  # noqa: F811
    adapter,inst,cid,lineage,backup=selected_active(database,tmp_path,monkeypatch)
    return adapter,inst,cid,lineage,backup


def delta(database):  # noqa: F811
    add_partition(database[1],"new",1770000000010)
    add_old(database[1])
    with sqlite3.connect(database[1]) as c:
        c.execute("UPDATE session SET directory='/invented/private-JIRA-9358' WHERE id='new'")
        c.execute("UPDATE part SET data=? WHERE id='newp0'",(json.dumps({"type":"text","text":"Fix JIRA-123 #456 in invented.py commit abcdef12"}),))
        c.execute("UPDATE part SET data=? WHERE id='oldtailpart'",(json.dumps({"type":"text","text":"Old partition GH-987 legacy.py"}),))


def test_actual_new_owned_and_unowned_postcommit_parity_and_fts(database,tmp_path,monkeypatch):  # noqa: F811
    adapter,inst,cid,lineage,backup=active(database,tmp_path,monkeypatch)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);c=get_conn()
        rec=CohortRecorder(lineage)
        enroll=owner_enroll(rec,adapter,inst.locator,database[2],cid,"opencode-v1-message-part")
        delta(database)
        actual=projection.complete
        seen=[]
        def verify(recorder,jobs):
            assert len(jobs)==3 and all(r[-1] is None for r in rows(c,"recorded_named_entity"))
            before=state(c)
            fts=lambda:[tuple(r) for r in c.execute("SELECT rowid FROM raw_events_fts WHERE raw_events_fts MATCH 'invented'")]
            hits=fts();assert hits
            actual(recorder,jobs)
            assert state(c)==before and fts()==hits
            for job in jobs:
                p=c.execute("SELECT payload FROM recorded_named_entity WHERE event_id=?",(job.row[1],)).fetchone()
                assert p and json.loads(p[0])==extract_named_entities(replace(job.event,artifact="",raw_ref="",metadata={}))
                seen.append(job.row[1])
        monkeypatch.setattr(projection,"complete",verify)
        result=owner_activate(rec,adapter,inst.locator,enroll,"new")
        assert result.events==3 and len(seen)==3 and result.projection_jobs==()
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        anchor=handle(c,"new:newp0")
        payload=link(token,anchor,lineage)
        assert payload["proof_state"]=="recorded_source_declaration"
        assert {"JIRA-123","#456","invented.py","abcdef1"}<=set(payload["anchor"]["named_entities"])
        assert "JIRA-9358" not in json.dumps(payload)
        old=link(token,handle(c,"ses:oldtailpart"),lineage)
        assert old["context_candidates"]==[] and "GH-987" in old["anchor"]["named_entities"]
        assert "named_entities" not in link(token,handle(c,"ses:p1"),lineage)["anchor"]
        # No permission to the visible record => same body as missing.
        denied=create_grant("reader",buckets=["Private"],sources=["ai_tools"])
        assert link(denied,anchor,lineage)==link(denied,"evd_999999",lineage)
        frozen=rows(c,"recorded_named_entity")
        monkeypatch.setattr(projection,"complete",actual)
        assert adapter.record_cohort(rec,enroll,"new",result.receipt,inst.locator).events==0
        assert rows(c,"recorded_named_entity")==frozen


def test_postcommit_failure_keeps_canonical_and_unknown_on_replay(database,tmp_path,monkeypatch):  # noqa: F811
    adapter,inst,cid,lineage,backup=active(database,tmp_path,monkeypatch)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);c=get_conn();rec=CohortRecorder(lineage)
        enroll=owner_enroll(rec,adapter,inst.locator,database[2],cid,"opencode-v1-message-part")
        delta(database)
        with monkeypatch.context() as p:
            def fail(*args):raise RuntimeError("fixture worker failure")
            p.setattr(projection,"_derive",fail)
            result=owner_activate(rec,adapter,inst.locator,enroll,"new")
        frozen=state(c)
        assert len(rows(c,"recorded_named_entity"))==3 and all(r[-1] is None for r in rows(c,"recorded_named_entity"))
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        payload=link(token,handle(c,"new:newp0"),lineage)
        assert payload["proof_state"]=="recorded_source_declaration" and "named_entities" not in payload["anchor"]
        assert adapter.record_cohort(rec,enroll,"new",result.receipt,inst.locator).events==0
        assert state(c)==frozen and all(r[-1] is None for r in rows(c,"recorded_named_entity"))


@pytest.mark.parametrize("change",["forget","rebucket","release"])
def test_stale_postcommit_refuses_and_purge_is_physical(database,tmp_path,monkeypatch,change):  # noqa: F811
    adapter,inst,cid,lineage,backup=active(database,tmp_path,monkeypatch)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);c=get_conn();rec=CohortRecorder(lineage)
        enroll=owner_enroll(rec,adapter,inst.locator,database[2],cid,"opencode-v1-message-part")
        delta(database)
        actual=projection.complete
        deferred=[]
        monkeypatch.setattr(projection,"complete",lambda recorder,jobs:deferred.extend(jobs))
        result=owner_activate(rec,adapter,inst.locator,enroll,"new")
        assert result.events==3 and len(deferred)==3
        if change=="forget":
            plan=purge.preview_purge(PurgeSelector(source="ai_tools"))
            assert dict(plan.counts)["recorded_named_entity"]==3
            purge.commit_purge(plan)
        elif change=="rebucket":
            # Unowned coordinator material also carries exact scope.
            c.execute("UPDATE raw_events SET bucket='Private' WHERE external_id='ses:oldtailpart'");c.commit()
        else:
            commit_release(rec,preview_release(rec,enroll))
        frozen=state(c)
        actual(rec,tuple(deferred))
        assert state(c)==frozen
        if change=="release":
            assert len(rows(c,"recorded_named_entity"))==3 and all(r[-1] is None for r in rows(c,"recorded_named_entity"))
        elif change=="rebucket":
            assert len(rows(c,"recorded_named_entity"))==2
            assert all(r[-1] is not None for r in rows(c,"recorded_named_entity"))
            assert len(rows(c,"recorded_receipt"))==1
        else:
            assert rows(c,"recorded_named_entity")==[] and rows(c,"recorded_receipt")==[]


def test_failed_canonical_transaction_produces_no_job(database,tmp_path,monkeypatch):  # noqa: F811
    from penpal.sources import recorded_cohort
    from penpal.store.recorded_relation_owner import RecordingRefused
    adapter,inst,cid,lineage,backup=active(database,tmp_path,monkeypatch)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);c=get_conn();rec=CohortRecorder(lineage)
        enroll=owner_enroll(rec,adapter,inst.locator,database[2],cid,"opencode-v1-message-part")
        delta(database)
        before=state(c)
        calls=[]
        def fail(*args):raise RecordingRefused("fixture transaction abort before cursor")
        monkeypatch.setattr(recorded_cohort,"_save_cursor_rows",fail)
        monkeypatch.setattr(projection,"complete",lambda *a:calls.append(a))
        with pytest.raises(RecordingRefused):
            owner_activate(rec,adapter,inst.locator,enroll,"new")
        assert state(c)==before and not rows(c,"recorded_named_entity") and not calls


def test_actual_managed_restore_discards_projection_jobs(database,tmp_path,monkeypatch):  # noqa: F811
    from penpal.store.recorded_stage import restore
    adapter,inst,cid,lineage,backup=active(database,tmp_path,monkeypatch)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);c=get_conn();rec=CohortRecorder(lineage)
        enroll=owner_enroll(rec,adapter,inst.locator,database[2],cid,"opencode-v1-message-part")
        delta(database)
        deferred=[]
        actual=projection.complete
        monkeypatch.setattr(projection,"complete",lambda recorder,jobs:deferred.extend(jobs))
        result=owner_activate(rec,adapter,inst.locator,enroll,"new")
        assert result.events==3 and deferred
        restore(lineage,backup)
    init_db(backup.database);c=get_conn()
    assert c.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]==45
    before=rows(c,"raw_events")
    actual(rec,tuple(deferred))
    assert rows(c,"raw_events")==before
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='recorded_named_entity'").fetchone()


def test_projection_budget_abstains_without_canonical_failure(database,tmp_path,monkeypatch):  # noqa: F811
    adapter,inst,cid,lineage,backup=active(database,tmp_path,monkeypatch)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);c=get_conn();rec=CohortRecorder(lineage)
        enroll=owner_enroll(rec,adapter,inst.locator,database[2],cid,"opencode-v1-message-part")
        delta(database)
        monkeypatch.setattr(projection,"MAX_INPUT_BYTES",10)
        assert owner_activate(rec,adapter,inst.locator,enroll,"new").events==3
        assert len(rows(c,"recorded_named_entity"))==3 and all(r[-1] is None for r in rows(c,"recorded_named_entity"))
        assert len(rows(c,"recorded_receipt"))==1


def test_old_stock_ordinary_postcommit_contains_safe_staged_subset(database,tmp_path,monkeypatch):  # noqa: F811
    """Same actual parsed redacted event, old installed ordinary sink vs coordinator."""
    import os
    import subprocess
    from dataclasses import asdict
    old=os.environ.get("M511_OLD_PYTHON")
    if not old:
        pytest.skip("verified public old wheel interpreter required")
    adapter,inst,cid,lineage,backup=active(database,tmp_path,monkeypatch)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);c=get_conn();rec=CohortRecorder(lineage)
        enroll=owner_enroll(rec,adapter,inst.locator,database[2],cid,"opencode-v1-message-part")
        delta(database)
        actual=projection.complete
        expected={}
        input_events=[]
        def complete(recorder,jobs):
            actual(recorder,jobs)
            for job in jobs:
                e=asdict(job.event)
                e["time"]=job.event.time.isoformat()
                input_events.append(e)
                payload=c.execute("SELECT payload FROM recorded_named_entity WHERE event_id=?",(job.row[1],)).fetchone()[0]
                expected[job.event.external_id]=json.loads(payload)
        monkeypatch.setattr(projection,"complete",complete)
        owner_activate(rec,adapter,inst.locator,enroll,"new")
        script="""import sys,json,penpal
from dataclasses import fields
from datetime import datetime
from pathlib import Path
from penpal.store.db import init_db,get_conn
from penpal.store.repository import set_state
from penpal.sources.sink import persist_semantic_event
from penpal.sources.types import SemanticEvent
assert 'site-packages' in penpal.__file__
init_db(Path(sys.argv[1]))
set_state('status','running');set_state('sources_onboarded','{"via":"fixture"}')
values={}
for item in json.load(sys.stdin):
    item['time']=datetime.fromisoformat(item['time'])
    item.pop('native_partition_ref',None);item.pop('ordinary_route_stamp',None)
    e=SemanticEvent(**{k:v for k,v in item.items() if k in {f.name for f in fields(SemanticEvent)}})
    rid=persist_semantic_event(e,async_named_entities=False,raise_when_blocked=True)
    assert rid>0
    row=get_conn().execute('SELECT metadata_json FROM raw_events WHERE id=?',(rid,)).fetchone()
    values[e.external_id]=json.loads(row[0])['entities'].get('named_entities',[])
print(json.dumps(values))
"""
        env={k:v for k,v in os.environ.items() if k!="PYTHONPATH"}
        result=subprocess.check_output([old,"-c",script,str(tmp_path/"ordinary-entities.db")],
            input=json.dumps(input_events),text=True,cwd=tmp_path,env=env)
        old_values=json.loads(result)
        assert set(old_values)==set(expected)
        assert all(set(values)<=set(old_values[key]) for key,values in expected.items())
        assert "JIRA-9358" in old_values["new:newp0"]
        assert "JIRA-9358" not in expected["new:newp0"]


def test_contextual_personal_mask_before_tokenization_and_tail_abstention(database,tmp_path,monkeypatch):  # noqa: F811
    adapter,inst,cid,lineage,backup=active(database,tmp_path,monkeypatch)
    with prepared_scope(backup.database,lineage):
        init_db(backup.database);c=get_conn();rec=CohortRecorder(lineage)
        enroll=owner_enroll(rec,adapter,inst.locator,database[2],cid,"opencode-v1-message-part")
        delta(database)
        body="Visible #456 Order No. deadbeef12345 "+" filler"*75+" JIRA-9999"
        with sqlite3.connect(database[1]) as source:
            source.execute("UPDATE part SET data=? WHERE id='newp0'",(json.dumps({"type":"text","text":body}),))
        owner_activate(rec,adapter,inst.locator,enroll,"new")
        token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
        payload=link(token,handle(c,"new:newp0"),lineage)
        assert "#456" in payload["anchor"]["named_entities"]
        assert "deadbee" not in json.dumps(payload) and "JIRA-9999" not in json.dumps(payload)
        assert "ORDER_NO" in payload["anchor"]["excerpt"]
        assert "deadbee" not in json.dumps([r[-1] for r in rows(c,"recorded_named_entity")])
