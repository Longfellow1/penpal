"""Read-only native owner-selected eligibility, invented ordinary registration."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import pwd
import sqlite3

import pytest

from penpal.sources import importer, recorded_eligibility as eligibility
from penpal.sources.plugins.ai_tools import AiToolsSource
from penpal.sources.recorded_cohort import _read_source
from penpal.sources.recorded_relation_recorder import _schema
from penpal.sources.sink import flush_named_entity_backfill
from penpal.store.db import init_db, close, get_conn
from penpal.store.repository import set_state
from penpal.store.recorded_relation_owner import RecordingRefused
from penpal.store.sync_repo import ensure_source

SCHEMA="opencode-v1-message-part"
SINCE=datetime(2000,1,1,tzinfo=timezone.utc)
UNTIL=datetime(2100,1,1,tzinfo=timezone.utc)


def insert_partition(conn,part,count=2):
    conn.execute("INSERT INTO session VALUES(?,?)",(part,"/invented/"+part))
    for i in range(count):
        mid=f"{part}-m{i}";pid=f"{part}-p{i}"
        role="user" if i%2==0 else "assistant"
        t=1770000000000+i
        data={"role":role,"time":{"created":t}}
        if i%2:data["parentID"]=f"{part}-m{i-1}"
        conn.execute("INSERT INTO message VALUES(?,?,?,?,?)",(mid,part,t,1,json.dumps(data)))
        conn.execute("INSERT INTO part VALUES(?,?,?,?,?,?)",(pid,mid,part,t,1,json.dumps({"type":"text","text":f"Invented {part} {i}"})))


@pytest.fixture
def corpus(monkeypatch,tmp_path):
    # Both SQLite destinations are newly created inside pytest's unique temp.
    # Do not use or derive a write destination from the real account home.
    home=(tmp_path/"invented-owner").resolve()
    real_home=Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    assert home.is_relative_to(tmp_path.resolve()) and not home.is_relative_to(real_home)
    home.mkdir()
    monkeypatch.setenv("HOME",str(home))
    monkeypatch.setenv("PENPAL_ISOLATED","1")
    assert Path.home()==home
    path=home/".local/share/opencode/opencode.db"
    assert path.is_relative_to(home) and not path.exists()
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as src:
        src.executescript("""
        CREATE TABLE session(id TEXT PRIMARY KEY,directory TEXT NOT NULL);
        CREATE TABLE message(id TEXT PRIMARY KEY,session_id TEXT NOT NULL,time_created INTEGER NOT NULL,time_updated INTEGER NOT NULL,data TEXT NOT NULL);
        CREATE TABLE part(id TEXT PRIMARY KEY,message_id TEXT NOT NULL,session_id TEXT NOT NULL,time_created INTEGER NOT NULL,time_updated INTEGER NOT NULL,data TEXT NOT NULL);
        CREATE INDEX message_session_time_created_id_idx ON message(session_id,time_created,id);
        CREATE INDEX part_session_idx ON part(session_id);
        """)
        insert_partition(src,"chosen")
        insert_partition(src,"other")
    db=home/".penpal/penpal.db"
    assert db.is_relative_to(home) and not db.exists()
    db.parent.mkdir()
    init_db(db)
    try:
        set_state("status","running");set_state("sources_onboarded",'{"via":"fixture"}')
        a=AiToolsSource(use_cursor=True,env={"HOME":str(home)})
        inst=next(i for i in a.discover() if i.metadata["tool_id"]=="opencode" and i.metadata["history_idx"]==0)
        monkeypatch.setattr(a,"discover",lambda:[inst])
        monkeypatch.setattr(importer,"get_source",lambda n:a if n=="ai_tools" else None)
        assert importer.import_source("ai_tools",since=SINCE,until=UNTIL).events==4
        flush_named_entity_backfill()
        conn=get_conn()
        mid=conn.execute("SELECT id FROM sources WHERE type='ai_tools' AND locator=?",(str(path.parent),)).fetchone()[0]
        cid=conn.execute("SELECT id FROM sources WHERE type='ai_tools' AND locator=?",(inst.locator,)).fetchone()[0]
        yield home,path,mid,cid
    finally:
        close()


def check(corpus,partition="chosen",status="eligible",reason=None):
    home,path,mid,cid=corpus
    before=tuple(get_conn().iterdump())
    source_digest=hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
    result=eligibility.inspect_selected_partition(home,mid,cid,SCHEMA,partition)
    assert result["status"]==status,result
    if reason:assert result["reason"]==reason,result
    assert result["writer_admission"]=="not_proven" and result["ordinary_coverage"]=="unknown"
    assert result["producer_identity"]==result["producer_generation"]=="unknown"
    assert "chosen" not in json.dumps(result) and str(path) not in json.dumps(result)
    if status!="eligible":assert result["selected_partition_counts"] is None
    assert before==tuple(get_conn().iterdump())
    if path.exists():assert hashlib.sha256(path.read_bytes()).hexdigest()==source_digest
    return result


def test_small_real_ordinary_corpus_read_only(corpus):
    good=check(corpus)
    assert good["selected_partition_counts"]=={"native_nodes":4,"declared_edges":3,"material_projections":2}


def test_large_mixed_source_selected_index_seek_and_legacy_fast_refusal(corpus,monkeypatch):
    _,path,_,_=corpus
    with sqlite3.connect(path) as src:
        for i in range(1024):insert_partition(src,f"legacy-{i:04}",10)
        # Invalid huge unrelated body must never be parsed for selected scope.
        src.execute("UPDATE part SET data=? WHERE id='legacy-0000-p0'",("x"*1_000_000,))
    # Other ordinary registrations do not grant ownership, but don't force
    # technical eligibility to enumerate every unrelated source.
    ensure_source("ai_tools","/invented/other-root")
    ensure_source("ai_tools","other#0@/invented/other-root/unrelated.jsonl")
    import penpal.sources.recorded_cohort as cohort
    def forbidden(*args,**kwargs):pytest.fail("whole-container refusal must precede structural scan")
    monkeypatch.setattr(cohort,"scan",forbidden)
    with pytest.raises(RecordingRefused,match="partition census"):
        _read_source(path,_schema(SCHEMA),"fixture")
    real=sqlite3.connect
    traced=[]
    class Trace(sqlite3.Connection):
        def execute(self,sql,params=(),/):
            result=super().execute(sql,params)
            if sql.startswith("EXPLAIN QUERY PLAN"):
                plan=result.fetchall()
                traced.append((sql,plan))
                return super().execute(sql,params)
            return result
    def connect(*args,**kwargs):
        if args and str(path) in str(args[0]):
            c=real(*args,**kwargs,factory=Trace)
            c.set_trace_callback(lambda q:traced.append((q,None)))
            return c
        return real(*args,**kwargs)
    monkeypatch.setattr(sqlite3,"connect",connect)
    good=check(corpus)
    assert good["selected_partition_counts"]=={"native_nodes":4,"declared_edges":3,"material_projections":2}
    queries=[q for q,p in traced if p is None and q.startswith("SELECT ") and any(f'FROM "{t}"' in q for t in ("session","message","part"))]
    assert len(queries)==5 and all(" WHERE " in q and "'chosen'" in q for q in queries)
    plans=[plan for _,plan in traced if plan is not None]
    assert len(plans)==5 and all(any("SEARCH" in r[3] for r in p) for p in plans)
    assert not any("legacy-0000" in q for q,_ in traced)


@pytest.mark.parametrize("case,reason",[("nodes","partition_nodes"),("field","field_bytes"),("bytes","partition_bytes")])
def test_selected_overbound_refuses_before_actual_structural_parser(corpus,monkeypatch,case,reason):
    _,path,_,_=corpus
    with sqlite3.connect(path) as src:
        if case=="nodes":
            insert_partition(src,"too-much",129)
        elif case=="field":
            insert_partition(src,"too-much")
            src.execute("UPDATE part SET data=? WHERE id='too-much-p0'",("x"*65537,))
        else:
            insert_partition(src,"too-much",40)
            src.execute("UPDATE part SET data=? WHERE session_id='too-much'",("x"*60000,))
    def forbidden(*args,**kwargs):pytest.fail("selected preflight exceeded bound, parser must not run")
    monkeypatch.setattr(eligibility,"scan",forbidden)
    check(corpus,"too-much","overbound",reason)


def test_unknown_unavailable_and_unsupported_index_or_schema(corpus):
    _,path,_,_=corpus
    check(corpus,"missing","unknown","partition_unavailable")
    with sqlite3.connect(path) as src:
        src.execute("DROP INDEX part_session_idx")
    check(corpus,status="unsupported",reason="native_index")
    with sqlite3.connect(path) as src:
        src.execute("CREATE INDEX part_session_idx ON part(session_id)")
        src.execute("CREATE TABLE session_v2(id TEXT)")
    check(corpus,status="unsupported",reason="competing_native_schema")


def test_mixed_declaration_unknown_not_claimed_complete(corpus):
    _,path,_,_=corpus
    with sqlite3.connect(path) as src:
        src.execute("UPDATE message SET data=json_set(data,'$.parentID','other-m0') WHERE id='chosen-m1'")
    check(corpus,status="unknown",reason="declaration_unavailable")


def test_policy_and_invalid_registration_before_source_access(corpus,monkeypatch):
    home,_,mid,cid=corpus
    def forbidden(*args,**kwargs):pytest.fail("source read before exact selected registration/policy")
    monkeypatch.setattr(eligibility,"_read_partition",forbidden)
    missing=eligibility.inspect_selected_partition(home,mid,cid+999,SCHEMA,"chosen")
    assert missing["status"]=="unknown" and missing["selected_partition_counts"] is None
    set_state("disabled_sources",'["ai_tools"]')
    assert eligibility.inspect_selected_partition(home,mid,cid,SCHEMA,"chosen")==missing
    set_state("disabled_sources","[]"+" "*65536)
    assert eligibility.inspect_selected_partition(home,mid,cid,SCHEMA,"chosen")==missing


def test_concurrent_source_revision_abstains(corpus,monkeypatch):
    _,path,_,_=corpus
    writer=sqlite3.connect(path)
    writer.execute("PRAGMA journal_mode=WAL")
    original=eligibility.scan
    def change(conn,*args,**kwargs):
        snapshot=original(conn,*args,**kwargs)
        assert snapshot is not None
        writer.execute("UPDATE part SET data=json_set(data,'$.text','invented revision') WHERE id='chosen-p0'")
        writer.commit()
        return snapshot
    monkeypatch.setattr(eligibility,"scan",change)
    try:
        result=eligibility.inspect_selected_partition(corpus[0],corpus[2],corpus[3],SCHEMA,"chosen")
        assert result["status"]=="unknown" and result["reason"]=="source_changed" and result["selected_partition_counts"] is None
    finally:writer.close()


def test_current_policy_rechecked_after_native_selection(corpus,monkeypatch):
    real=eligibility._read_partition
    def change(*args):
        result=real(*args)
        set_state("disabled_sources",'["ai_tools"]')
        return result
    monkeypatch.setattr(eligibility,"_read_partition",change)
    result=eligibility.inspect_selected_partition(corpus[0],corpus[2],corpus[3],SCHEMA,"chosen")
    assert result["status"]=="unknown" and result["selected_partition_counts"] is None


def test_eligibility_does_not_claim_capture_or_fence_ordinary_import(corpus):
    _,path,_,_=corpus
    check(corpus)
    with sqlite3.connect(path) as src:
        insert_partition(src,"future",3)
    # Existing ordinary >timestamp cursor sees a later record only. The
    # diagnostic must not claim the unseen tied/older rows were captured.
    result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
    assert result.status=="done" and result.events==1
    flush_named_entity_backfill()
    good=check(corpus,"future")
    assert good["selected_partition_counts"]["material_projections"]==3
    assert good["ordinary_coverage"]=="unknown"
    assert get_conn().execute("SELECT count(*) FROM raw_events WHERE external_id LIKE 'future:%'").fetchone()[0]==1
    assert not get_conn().execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'recorded_*'").fetchone()


def test_missing_store_no_init(tmp_path,monkeypatch):
    home=(tmp_path/"invented-empty-owner").resolve()
    real_home=Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    assert home.is_relative_to(tmp_path.resolve()) and not home.is_relative_to(real_home)
    home.mkdir()
    monkeypatch.setenv("HOME",str(home))
    monkeypatch.setenv("PENPAL_ISOLATED","1")
    assert eligibility.inspect_selected_partition(home,1,2,SCHEMA,"chosen")["status"]=="unknown"
    assert list(home.iterdir())==[]


def test_nonmatching_descriptor_and_unqualified_manifest_no_source_access(corpus,monkeypatch):
    home,_,mid,cid=corpus
    def forbidden(*args,**kwargs):pytest.fail("unqualified descriptor must not read source")
    monkeypatch.setattr(eligibility,"_read_partition",forbidden)
    unsupported=eligibility.inspect_selected_partition(home,mid,cid,"unqualified-schema","chosen")
    assert unsupported["status"]=="unsupported" and unsupported["selected_partition_counts"] is None
    # Exact registration may belong to another packaged history; no arbitrary
    # source-file selection by passing a different schema.
    c=get_conn()
    c.execute("UPDATE sources SET locator=? WHERE id=?",("opencode#1@"+str(corpus[1]),cid))
    c.commit()
    result=eligibility.inspect_selected_partition(home,mid,cid,SCHEMA,"chosen")
    assert result["status"]=="unsupported" and result["reason"]=="native_descriptor"


def test_isolated_api_refuses_simulated_account_home_before_policy(tmp_path,monkeypatch):
    account=(tmp_path/"invented-account-home").resolve();account.mkdir()
    nested=account/"invented-isolated-home";nested.mkdir()
    monkeypatch.setenv("HOME",str(nested))
    # Synthetic account identity only: no actual home or account read.
    from types import SimpleNamespace
    monkeypatch.setattr(pwd,"getpwuid",lambda uid:SimpleNamespace(pw_dir=str(account)))
    monkeypatch.setattr(eligibility,"_policy",lambda *args:pytest.fail("account-home policy access"))
    result=eligibility.inspect_selected_partition(nested,1,2,SCHEMA,"chosen")
    assert result["status"]=="unknown" and result["selected_partition_counts"] is None


def test_current_packaged_descriptor_rechecked_after_observation(corpus,monkeypatch):
    home,_,mid,cid=corpus
    real=eligibility._read_partition
    def change(*args):
        result=real(*args)
        marker=home/".penpal/catalog/opencode.disabled"
        assert marker.is_relative_to(home)
        marker.parent.mkdir(parents=True,exist_ok=True)
        marker.write_text("")
        return result
    monkeypatch.setattr(eligibility,"_read_partition",change)
    result=eligibility.inspect_selected_partition(home,mid,cid,SCHEMA,"chosen")
    assert result["status"]=="unknown" and result["selected_partition_counts"] is None


def test_source_alias_after_observation_abstains(corpus,monkeypatch):
    home,path,mid,cid=corpus
    real=eligibility._read_partition
    def change(*args):
        result=real(*args)
        renamed=path.with_name("invented-moved.db")
        assert renamed.is_relative_to(home) and not renamed.exists()
        path.rename(renamed)
        path.symlink_to(renamed)
        return result
    monkeypatch.setattr(eligibility,"_read_partition",change)
    result=eligibility.inspect_selected_partition(home,mid,cid,SCHEMA,"chosen")
    assert result["status"]=="unknown" and result["reason"]=="source_changed"
    assert result["selected_partition_counts"] is None
