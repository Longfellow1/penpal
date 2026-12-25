"""Frozen isolated M8.2a lifecycle controls; no actual recorder enrollment."""
from datetime import datetime,timezone,timedelta
import os
from pathlib import Path
import sqlite3

import pytest

from penpal.mcp.auth import create_grant,revoke_token,rotate_grant
from penpal.services import recorded_lifecycle as life
from penpal.store import recorded_lifecycle as state
from penpal.store.db import get_conn,close,init_db,canonical_supported_schema
from penpal.store.recorded_compatibility import prepare_compatible_off
from penpal.store.recorded_stage import ManagedLineage,prepared_scope,candidate_connection_allowed
from penpal.store.recorded_relation_owner import RecordingRefused
from test_recorded_eligibility import corpus,SCHEMA  # noqa: F401


@pytest.fixture
def profile(corpus):  # noqa: F811
    home,_,mid,cid=corpus;db=home/".penpal/penpal.db"
    prepare_compatible_off(db,quiescent=True)
    state.prepare_compatible_v2(db,quiescent=True)
    lineage=ManagedLineage(home/"lifecycle-epoch",create=True)
    token=create_grant("fixture-reader",buckets=["Work"],sources=["ai_tools"])
    selection=life.Selection(mid,cid,SCHEMA,"chosen","Work")
    return home,db,lineage,token,selection


def witness(profile):
    _,_,lineage,token,selection=profile
    return life.activation_witness(lineage,selection,token,"fixture-reader")


def activate(profile):
    _,_,lineage,token,_=profile
    return life.activate(lineage,witness(profile),token,"fixture-reader")


def allowed(profile,token=None,selection=None):
    _,_,lineage,original,scope=profile
    return life.admission_allowed(lineage,selection or scope,token or original,"fixture-reader")


def current():
    return state.lifecycle_row(get_conn())


def test_off_on_retired_and_repeat(profile):
    _,db,lineage,token,_=profile
    assert current().state=="OFF" and current().generation==0 and not allowed(profile)
    pending=witness(profile);old_epoch=lineage.read();life.activate(lineage,pending,token,"fixture-reader")
    assert current().state=="ON" and current().generation==1 and allowed(profile)
    with pytest.raises(RecordingRefused):life.activate(lineage,pending,token,"fixture-reader")
    result=life.retire(lineage.path,expected_generation=1)
    assert result.state=="RETIRED" and result.generation==2 and result.epoch_invalidated
    assert lineage.read()!=old_epoch and not allowed(profile)
    repeat=life.retire(lineage.path,expected_generation=1)
    assert repeat.generation==2 and lineage.read()!=old_epoch
    with pytest.raises(RecordingRefused):witness(profile)
    assert canonical_supported_schema(db)==46
    assert get_conn().execute("SELECT count(*) FROM recorded_owner").fetchone()[0]==0


@pytest.mark.parametrize("change",["grant_scope","different_grant","source_lifetime","disabled_source","lineage_epoch","partition"])
def test_stale_witness_and_changed_authority(profile,change):
    _,_,lineage,token,selection=profile
    pending=witness(profile);conn=get_conn()
    if change=="grant_scope":conn.execute("UPDATE access_grants SET buckets='[\"Work\",\"Private\"]'");conn.commit()
    elif change=="different_grant":token=create_grant("fixture-reader",buckets=["Work"],sources=["ai_tools"])
    elif change=="source_lifetime":conn.execute("UPDATE sources SET enabled=0 WHERE id=?",(selection.cursor_id,));conn.execute("UPDATE sources SET enabled=1 WHERE id=?",(selection.cursor_id,));conn.commit()
    elif change=="disabled_source":conn.execute("UPDATE app_state SET value='[\"ai_tools\"]' WHERE key='disabled_sources'");conn.execute("INSERT OR IGNORE INTO app_state(key,value,updated_at) VALUES('disabled_sources','[\"ai_tools\"]','fixture')");conn.commit()
    elif change=="lineage_epoch":
        with lineage.locked():lineage._rotate_locked()
    else:
        from dataclasses import replace
        pending=replace(pending,selection=replace(selection,partition="other"))
    with pytest.raises(RecordingRefused):life.activate(lineage,pending,token,"fixture-reader")
    assert current().state=="OFF" and current().generation==0


def test_exact_grant_rotation_and_expiry(profile):
    activate(profile);_,_,_,old,selection=profile
    fresh=rotate_grant("fixture-reader")
    assert not allowed(profile,old) and allowed(profile,fresh)
    new=create_grant("fixture-reader",buckets=["Work"],sources=["ai_tools"])
    assert not allowed(profile,new)
    conn=get_conn();conn.execute("UPDATE access_grants SET expires_at=? WHERE id=?",
        ((datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat(),current().grant_id));conn.commit()
    assert not allowed(profile,fresh)
    assert current().state=="ON"


def test_revoke_scope_edit_partition_and_whitelist(profile):
    activate(profile);_,_,_,token,selection=profile
    from dataclasses import replace
    assert not allowed(profile,selection=replace(selection,partition="other"))
    conn=get_conn();conn.execute("UPDATE access_grants SET sources='[\"ai_tools\",\"other\"]'");conn.commit()
    assert not allowed(profile)
    conn.execute("UPDATE access_grants SET sources='[\"ai_tools\"]'");conn.commit()
    assert allowed(profile)  # current semantic equality; arbitrary edit/revert history not proven
    conn.execute("DELETE FROM client_whitelist");conn.commit()
    assert not allowed(profile)
    revoke_token(token)
    assert not allowed(profile)


@pytest.mark.parametrize("missing",["epoch","corrupt_epoch","source","grant","lock"])
def test_retirement_does_not_require_live_graph_authority(profile,missing):
    activate(profile);_,db,lineage,_,selection=profile
    if missing=="epoch":lineage.path.unlink()
    elif missing=="corrupt_epoch":lineage.path.write_text("corrupt")
    elif missing=="source":get_conn().execute("DELETE FROM sources WHERE id=?",(selection.cursor_id,));get_conn().commit()
    elif missing=="grant":get_conn().execute("DELETE FROM access_grants");get_conn().commit()
    elif missing=="lock":lineage.lock.unlink()
    assert not allowed(profile)
    result=life.retire(lineage.path,expected_generation=1)
    assert result.generation==2 and current().state=="RETIRED"
    assert result.epoch_invalidated==(missing!="lock")
    assert canonical_supported_schema(db)==46


def test_restore_of_old_on_db_denies_after_retire(profile):
    activate(profile);_,db,lineage,_,_=profile
    backup=db.parent/"old-on.db"
    with sqlite3.connect(backup) as dest:get_conn().backup(dest)
    life.retire(lineage.path,expected_generation=1)
    close()
    # Managed owner keeps the external epoch outside of restored database bytes.
    with sqlite3.connect(backup) as src, sqlite3.connect(db) as dest:src.backup(dest)
    init_db(db)
    assert current().state=="ON" and not allowed(profile)


def test_atomic_activation_rollback(profile,monkeypatch):
    pending=witness(profile);_,_,lineage,token,_=profile
    original=state.transition_on
    def fault(*args,**kwargs):
        original(*args,**kwargs);raise RuntimeError("fixture crash")
    monkeypatch.setattr(state,"transition_on",fault)
    with pytest.raises(RuntimeError):life.activate(lineage,pending,token,"fixture-reader")
    assert current().state=="OFF" and current().generation==0 and not allowed(profile)


def test_retire_rotation_then_sql_rollback_denies_and_retry(profile,monkeypatch):
    activate(profile);_,_,lineage,_,_=profile
    old=lineage.read();original=state.transition_retire
    def fault(*args,**kwargs):
        original(*args,**kwargs);raise RuntimeError("fixture crash")
    with monkeypatch.context() as m:
        m.setattr(state,"transition_retire",fault)
        with pytest.raises(RuntimeError):life.retire(lineage.path,expected_generation=1)
    assert lineage.read()!=old and current().state=="ON" and not allowed(profile)
    result=life.retire(lineage.path,expected_generation=1)
    assert result.generation==2 and not allowed(profile)


@pytest.mark.parametrize("corruption",["missing_lifecycle","invalid_lifecycle","graph","stage_authority"])
def test_canonical_admission_independent_of_mutable_corruption(profile,corruption):
    activate(profile);_,db,lineage,_,_=profile;conn=get_conn()
    if corruption=="missing_lifecycle":conn.execute("DELETE FROM recorded_feature_lifecycle")
    elif corruption=="invalid_lifecycle":conn.execute("PRAGMA ignore_check_constraints=ON");conn.execute("UPDATE recorded_feature_lifecycle SET generation=99")
    elif corruption=="graph":conn.execute("INSERT INTO recorded_receipt VALUES('orphan',1,NULL,'fixture','fixture')")
    else:
        from penpal.store.recorded_stage import _lineage_namespace
        conn.execute("INSERT INTO recorded_stage_authority VALUES(1,?,?)",(lineage.read(),_lineage_namespace(lineage)))
    conn.commit();close();init_db(db)
    assert canonical_supported_schema(db)==46 and not allowed(profile)
    assert get_conn().execute("SELECT count(*) FROM raw_events").fetchone()[0]>0
    get_conn().execute("INSERT OR REPLACE INTO app_state(key,value,updated_at) VALUES('fixture_lifecycle','normal','fixture')");get_conn().commit()
    with prepared_scope(db,lineage):assert not candidate_connection_allowed(get_conn(),46)


def test_counterfeit_immutable_seal_denies_canonical(profile):
    _,db,_,_,_=profile;conn=get_conn()
    from penpal.store.recorded_relation_owner import _schema_digest
    conn.execute("CREATE TABLE recorded_counterfeit(id INTEGER)")
    conn.execute("UPDATE recorded_schema_seal SET definition=?",(_schema_digest(conn),));conn.commit();close()
    assert canonical_supported_schema(db)==45


def test_clone_cannot_authorize_or_rotate_original_epoch(profile):
    activate(profile);home,db,lineage,_,_=profile
    old=lineage.read();clone=home/"cloned.db"
    with sqlite3.connect(clone) as dest:get_conn().backup(dest)
    close();init_db(clone)
    assert canonical_supported_schema(clone)==46 and not allowed(profile)
    result=life.retire(lineage.path,expected_generation=1)
    assert result.generation==2 and not result.epoch_invalidated and lineage.read()==old
    close();init_db(db)
    assert current().state=="ON" and allowed(profile)


def test_wrong_lineage_does_not_rotate_foreign_epoch(profile):
    activate(profile);home,_,lineage,_,_=profile
    other=ManagedLineage(home/"unrelated-epoch",create=True)
    old=lineage.read();foreign=other.read()
    result=life.retire(other.path,expected_generation=1)
    assert result.generation==2 and not result.epoch_invalidated
    assert other.read()==foreign and lineage.read()==old and not allowed(profile)


def test_corrupt_epoch_symlink_retirement_does_not_write_target(profile):
    activate(profile);home,_,lineage,_,_=profile
    unrelated=home/"unrelated";unrelated.write_text("untouched")
    lineage.path.unlink();lineage.path.symlink_to(unrelated)
    assert not allowed(profile)
    result=life.retire(lineage.path,expected_generation=1)
    assert result.generation==2 and not result.epoch_invalidated
    assert unrelated.read_text()=="untouched"


def test_reseal_rollback_keeps_exact_v1(corpus,monkeypatch):  # noqa: F811
    home,_,_,_=corpus;db=home/".penpal/penpal.db"
    prepare_compatible_off(db,quiescent=True)
    from penpal.store.recorded_compatibility import compatible_off_connection_allowed
    original=state._create_v2
    def fault(conn):
        original(conn);raise RuntimeError("fixture reseal crash")
    with monkeypatch.context() as m:
        m.setattr(state,"_create_v2",fault)
        with pytest.raises(RuntimeError):state.prepare_compatible_v2(db,quiescent=True)
    assert compatible_off_connection_allowed(get_conn(),46)
    assert canonical_supported_schema(db)==46
    assert not get_conn().execute("SELECT 1 FROM sqlite_master WHERE name='recorded_feature_lifecycle'").fetchone()


def test_expiry_passage_without_row_mutation(profile,monkeypatch):
    from penpal.mcp import auth
    _,_,lineage,_,selection=profile
    now=datetime.now(timezone.utc)
    token=create_grant("fixture-reader",buckets=["Work"],sources=["ai_tools"],expires_at=now+timedelta(minutes=5))
    pending=life.activation_witness(lineage,selection,token,"fixture-reader")
    life.activate(lineage,pending,token,"fixture-reader")
    assert allowed(profile,token)
    monkeypatch.setattr(auth,"_now",lambda:now+timedelta(minutes=6))
    assert not allowed(profile,token)


def test_actual_schema_mismatch_denies_low_level_lifecycle(profile):
    conn=get_conn();conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("UPDATE _schema_version SET version=47 WHERE version=46")
        with pytest.raises(RecordingRefused):state.lifecycle_row(conn)
        with pytest.raises(RecordingRefused):state.transition_retire(conn)
    finally:conn.rollback()


def test_actual_ordinary_stdio_and_canonical_capture_across_lifecycle(profile,tmp_path):
    import asyncio,sys,penpal
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client
    from penpal.sources import importer
    from penpal.services import purge
    from penpal.store.purge_contract import PurgeSelector
    from test_recorded_corroboration import add_message
    from test_recorded_eligibility import SINCE,UNTIL
    home,db,lineage,token,selection=profile
    source=home/".local/share/opencode/opencode.db"
    env={**os.environ,"PYTHONPATH":str(Path(penpal.__file__).resolve().parent.parent),
         "PENPAL_TOKEN":token,"PENPAL_CLIENT":"fixture-reader","PENPAL_RUNTIME_DISABLE_LAUNCHD_PROBE":"1"}
    assert Path(env["HOME"]).resolve().is_relative_to(tmp_path.resolve())
    env.pop("PENPAL_ISOLATED",None)
    params=StdioServerParameters(command=sys.executable,args=["-m","penpal","mcp","serve"],env=env,cwd=str(tmp_path))
    async def wire():
        async with stdio_client(params) as (r,w):
            async with ClientSession(r,w) as session:
                await session.initialize()
                names={t.name for t in (await session.list_tools()).tools}
                assert "search_context" in names and "get_event_evidence_preview" not in names
                found=(await session.call_tool("search_context",{"keywords":["Invented"]})).structuredContent
                assert found["status"]=="ok" and found["results"]
                anchor=found["results"][0]["evidence_id"]
                actual=(await session.call_tool("get_evidence",{"evidence_id":anchor})).structuredContent
                assert actual["evidence"]["id"]==anchor
    asyncio.run(wire())
    activate(profile);asyncio.run(wire())
    assert allowed(profile)
    with sqlite3.connect(source) as src:
        add_message(src,"chosen","lifecycle-next",1770000000010,"user",text="Invented ordinary delta")
    assert importer.import_source("ai_tools",since=SINCE,until=UNTIL).events==1
    assert allowed(profile)  # canonical cursor advances, registration intent remains exact
    conn=get_conn()
    assert conn.execute("SELECT count(*) FROM raw_events").fetchone()[0]==5
    victim=conn.execute("SELECT id,ts_start FROM raw_events WHERE external_id='chosen:lifecycle-next-part'").fetchone()
    preview=purge.preview_purge(PurgeSelector(source="ai_tools",since=victim[1],until=victim[1]))
    outcome=purge.commit_purge(preview)
    assert outcome.backup_cleanup_complete
    assert not conn.execute("SELECT 1 FROM raw_events WHERE id=?",(victim[0],)).fetchone()
    life.retire(lineage.path,expected_generation=1);asyncio.run(wire())
    assert canonical_supported_schema(db)==46 and not allowed(profile)
    assert conn.execute("SELECT count(*) FROM recorded_owner").fetchone()[0]==0


def test_missing_or_invalid_lineage_argument_is_only_rotation_failure(profile):
    activate(profile);_,_,lineage,_,_=profile
    old=lineage.read()
    result=life.retire(None,expected_generation=1)
    assert result.generation==2 and not result.epoch_invalidated and lineage.read()==old
