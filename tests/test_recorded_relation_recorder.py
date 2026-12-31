"""Actual private component integration on invented packaged SQL material."""
import json
import sqlite3
from datetime import datetime, timezone

import pytest

from penpal.sources.plugins.ai_tools import AiToolsSource
from penpal.sources.recorded_relation_recorder import Recorder
from penpal.sources.sink import persist_semantic_event
from penpal.store.db import get_conn
from penpal.store.recorded_relation_owner import RecordingRefused, install_candidate
from penpal.store.sync_repo import ensure_source, save_cursor
from test_native_sql_fixture_host import database  # noqa: F401
from test_recorded_relation_ledger_fixture import Epoch

pytestmark=pytest.mark.usefixtures("own_db")


def setup(database,tmp_path):  # noqa: F811
    home,path,mid=database
    source=AiToolsSource(use_cursor=True,env={"HOME":str(home)})
    instance=next(i for i in source.discover() if i.metadata["tool_id"]=="opencode" and i.metadata["history_idx"]==0)
    cid=ensure_source("ai_tools",instance.locator)
    now=datetime.now(timezone.utc)
    ordinary=list(source.read(instance,now,now))
    install_candidate(get_conn())
    recorder=Recorder(Epoch(tmp_path/"epoch",create=True))
    enrollment=recorder.adopt(mid,cid,"opencode-v1-message-part","ses")
    return path,mid,cid,ordinary,recorder,enrollment


def rows(c,table):
    return [tuple(r) for r in c.execute(f"SELECT * FROM {table} ORDER BY rowid")]


def state(c):
    return {t:rows(c,t) for t in ("recorded_owner","recorded_node","recorded_edge","recorded_binding",
                                 "recorded_receipt","raw_events","evidence","sync_cursors")}


def append(path, timestamp=1770000000003):
    with sqlite3.connect(path) as c:
        c.execute("INSERT INTO message VALUES(?,?,?,?,?)",("m3","ses",timestamp,1,
            json.dumps({"role":"assistant","parentID":"m1","time":{"created":timestamp}})))
        c.execute("INSERT INTO part VALUES(?,?,?,?,?,?)",("p4","m3","ses",timestamp,1,
            json.dumps({"type":"text","text":"recorded append reply"})))


def test_real_append_exact_replay_and_ordinary_writer_refusal(database,tmp_path):  # noqa: F811
    path,mid,cid,ordinary,rec,enrollment=setup(database,tmp_path)
    c=get_conn()
    with pytest.raises(RecordingRefused):
        persist_semantic_event(ordinary[0])
    with pytest.raises(RecordingRefused):
        save_cursor(cid,{"watermark":999})
    assert not rows(c,"raw_events") and not rows(c,"sync_cursors")
    first=rec.capture_append(enrollment)
    old=state(c)
    assert len(old["raw_events"])==2 and len(old["recorded_binding"])==2
    assert rec.capture_append(enrollment,first)==first and state(c)==old
    append(path)
    second=rec.capture_append(enrollment,first)
    new=state(c)
    assert second!=first and len(new["raw_events"])==3 and not new["sync_cursors"]
    for table in ("recorded_node","recorded_edge","recorded_binding","recorded_receipt","raw_events","evidence"):
        assert new[table][:len(old[table])]==old[table]
    assert rec.capture_append(enrollment,second)==second and state(c)==new
    with pytest.raises(RecordingRefused):
        rec.capture_append(enrollment,first)
    assert state(c)==new


@pytest.mark.parametrize("change",["tie","late","edit","cross-root"])
def test_unqualified_append_preserves_history(database,tmp_path,change):  # noqa: F811
    path,mid,cid,ordinary,rec,enrollment=setup(database,tmp_path)
    c=get_conn(); first=rec.capture_append(enrollment)
    if change=="tie":
        append(path,1770000000002)
    elif change=="late":
        append(path,1770000000000)
    elif change=="edit":
        with sqlite3.connect(path) as source:
            source.execute("UPDATE part SET data=json_set(data,'$.text','edited') WHERE id='p2'")
    else:
        ensure_source("ai_tools","/fixture/ambiguous")
        append(path)
    before=state(c)
    with pytest.raises(RecordingRefused):
        rec.capture_append(enrollment,first)
    assert state(c)==before


def test_untouched_default_and_rollback(database,tmp_path,monkeypatch):  # noqa: F811
    path,mid,cid,ordinary,rec,enrollment=setup(database,tmp_path)
    c=get_conn(); first=rec.capture_append(enrollment)
    append(path)
    old=state(c)
    from penpal.sources import recorded_relation_recorder as module
    original=module.persist_semantic_event_material_receipt
    def broken(event,**kwargs):
        result=original(event,**kwargs)
        if event.external_id=="ses:p4":
            raise RecordingRefused("injected after exact new receipt")
        return result
    monkeypatch.setattr(module,"persist_semantic_event_material_receipt",broken)
    with pytest.raises(RecordingRefused):
        rec.capture_append(enrollment,first)
    assert state(c)==old


def test_actual_ordinary_import_parity_before_and_after_append(database,tmp_path,monkeypatch):  # noqa: F811
    path,mid,cid,ordinary,rec,enrollment=setup(database,tmp_path)
    from test_recorded_turn_receipt_fixture import normal_baseline, ordinary_payload
    # Use a separate actual ordinary importer DB and compare complete material
    # projections (excluding only the existing asynchronous named entities).
    expected=normal_baseline(database[0],rec.destination[0],tmp_path,monkeypatch,expected=2)
    first=rec.capture_append(enrollment)
    assert ordinary_payload(get_conn())==expected
    append(path)
    # A fresh independent ordinary destination for the full appended snapshot.
    second_tmp=tmp_path/"second";second_tmp.mkdir()
    expected=normal_baseline(database[0],rec.destination[0],second_tmp,monkeypatch,expected=3)
    rec.capture_append(enrollment,first)
    assert ordinary_payload(get_conn())==expected


def test_oversize_and_registration_churn(database,tmp_path):  # noqa: F811
    path,mid,cid,ordinary,rec,enrollment=setup(database,tmp_path)
    c=get_conn(); first=rec.capture_append(enrollment)
    append(path)
    with sqlite3.connect(path) as source:
        source.execute("UPDATE part SET data=? WHERE id='p4'",(json.dumps({"type":"text","text":"x"*65537}),))
    before=state(c)
    with pytest.raises(RecordingRefused):
        rec.capture_append(enrollment,first)
    assert state(c)==before
    c.execute("UPDATE sources SET enabled=0 WHERE id=?",(cid,));c.commit()
    c.execute("UPDATE sources SET enabled=1 WHERE id=?",(cid,));c.commit()
    assert c.execute("SELECT active FROM recorded_owner").fetchone()[0]==0
    with pytest.raises(RecordingRefused):
        rec.capture_append(enrollment,first)
    with pytest.raises(RecordingRefused):
        save_cursor(cid,{"watermark":999})


def test_distinct_ordinary_root_still_captures_and_blocks_new_recording(database,tmp_path):  # noqa: F811
    from dataclasses import replace
    path,mid,cid,ordinary,rec,enrollment=setup(database,tmp_path)
    c=get_conn();first=rec.capture_append(enrollment)
    other=replace(ordinary[0],source_locator="/invented/other",evidence_locator="/invented/other/source.jsonl",
                  external_id="other:unrelated",intent="distinct ordinary capture",artifact="other-workspace",
                  raw_ref="other-material")
    rid=persist_semantic_event(other,async_named_entities=False)
    assert rid>0
    other_cursor=ensure_source("ai_tools","other#0@/invented/other/source.jsonl")
    save_cursor(other_cursor,{"z":1,"a":2})
    assert c.execute("SELECT cursor FROM sync_cursors WHERE source_id=?",(other_cursor,)).fetchone()[0]=='{"a": 2, "z": 1}'
    append(path)
    before=state(c)
    with pytest.raises(RecordingRefused):
        rec.capture_append(enrollment,first)
    assert state(c)==before


def test_distinct_cursor_failure_rolls_back_candidate_transaction(database,tmp_path):  # noqa: F811
    path,mid,cid,ordinary,rec,enrollment=setup(database,tmp_path)
    c=get_conn()
    other=ensure_source("ai_tools","other#0@/invented/source.db")
    c.execute(f"""CREATE TRIGGER fail_sync BEFORE UPDATE OF last_sync ON sources WHEN NEW.id={other}
        BEGIN SELECT RAISE(ABORT,'invented cursor write failure'); END""")
    c.commit()
    before=state(c)
    with pytest.raises(sqlite3.IntegrityError):
        save_cursor(other,{"watermark":1})
    assert not c.in_transaction and state(c)==before


def test_legacy_unowned_material_prevents_adoption(database,tmp_path):  # noqa: F811
    home,path,mid=database
    source=AiToolsSource(use_cursor=True,env={"HOME":str(home)})
    instance=next(i for i in source.discover() if i.metadata["tool_id"]=="opencode" and i.metadata["history_idx"]==0)
    cid=ensure_source("ai_tools",instance.locator)
    now=datetime.now(timezone.utc)
    event=next(iter(source.read(instance,now,now)))
    rid=persist_semantic_event(event,async_named_entities=False)
    c=get_conn()
    c.execute("UPDATE raw_events SET source_id=NULL WHERE id=?",(rid,));c.commit()
    install_candidate(c)
    rec=Recorder(Epoch(tmp_path/"epoch",create=True))
    before=state(c)
    with pytest.raises(RecordingRefused):
        rec.adopt(mid,cid,"opencode-v1-message-part","ses")
    assert state(c)==before
