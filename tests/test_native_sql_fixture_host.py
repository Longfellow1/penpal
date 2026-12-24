"""Actual shipped adapter SQLite acquisition, packaged schema, fixture-only."""
import json
import sqlite3
from datetime import datetime, timezone

import pytest

from penpal.sources.plugins.ai_tools import AiToolsSource
from penpal.sources.recipes import native_sql_fixture as fixture_host
from penpal.store.db import get_conn
from penpal.store.repository import set_state
from penpal.store.sync_repo import ensure_source
from penpal.capture.capture_control import set_source_enabled

pytestmark=pytest.mark.usefixtures("own_db")
PIN="4ee426ba549131c4903a71dfb6259200467aca81"


@pytest.fixture
def database(tmp_path):
    home=tmp_path/"home";root=home/".local/share/opencode";root.mkdir(parents=True)
    p=root/"opencode.db"
    with sqlite3.connect(p) as c:
        c.executescript("""
        CREATE TABLE session(id TEXT PRIMARY KEY,directory TEXT NOT NULL);
        CREATE TABLE message(id TEXT PRIMARY KEY,session_id TEXT NOT NULL,time_created INTEGER NOT NULL,time_updated INTEGER NOT NULL,data TEXT NOT NULL);
        CREATE TABLE part(id TEXT PRIMARY KEY,message_id TEXT NOT NULL,session_id TEXT NOT NULL,time_created INTEGER NOT NULL,time_updated INTEGER NOT NULL,data TEXT NOT NULL);
        CREATE INDEX message_session_time_created_id_idx ON message(session_id,time_created,id);
        CREATE INDEX part_session_idx ON part(session_id);
        INSERT INTO session VALUES('ses','/fixture');
        """)
        for i,mid,role,parent in [(1,"m1","user",None),(2,"m2","assistant","m1")]:
            data={"role":role,"time":{"created":1770000000000+i}}
            if parent:data["parentID"]=parent
            c.execute("INSERT INTO message VALUES(?,?,?,?,?)",(mid,"ses",1770000000000+i,1,json.dumps(data)))
        for pid,mid,kind,text in [("p1","m1","text","request"),("p2","m2","text","response"),("p3","m2","tool","never project")]:
            c.execute("INSERT INTO part VALUES(?,?,?,?,?,?)",(pid,mid,"ses",1770000000000,1,json.dumps({"type":kind,"text":text})))
        c.commit()
    set_state("status","running");set_state("sources_onboarded",'{"via":"fixture"}')
    canonical=ensure_source("ai_tools",str(root.resolve()))
    return home,p,canonical


def run(home,observer=None,producer=PIN):
    s=AiToolsSource(use_cursor=True,env={"HOME":str(home)},native_sql_fixture=(
        fixture_host.NativeSqlFixtureRequest("opencode-v1-message-part",producer,"ses","fixture-gen",observer)
        if observer else None))
    inst=next(i for i in s.discover() if i.metadata.get("tool_id")=="opencode" and i.metadata["history_idx"]==0)
    now=datetime.now(timezone.utc)
    events=list(s.read(inst,now,now));s.commit_cursors()
    return events


def test_actual_same_connection_and_default(database,monkeypatch):
    home,p,canonical=database
    seen=[];calls=[];old=fixture_host.FixtureProbe.acquire
    def acquire(self,conn,authority):
        assert conn.in_transaction and conn.execute("PRAGMA query_only").fetchone()[0]==1
        calls.append(conn.execute("PRAGMA database_list").fetchone()[2])
        return old(self,conn,authority)
    monkeypatch.setattr(fixture_host.FixtureProbe,"acquire",acquire)
    assert len(run(home))==2 and not calls
    # Cursor is now unchanged: opt-in must still perform bounded whole partition.
    assert run(home,seen.append)==[] and len(seen)==1
    result=seen[0]
    assert calls==[str(p)] and result.material_source_id==canonical!=result.cursor_source_id
    assert {x.external_id for x in result.projections}=={"ses:p1","ses:p2"}
    assert len(result.snapshot.edges)==4
    assert not any(hasattr(x,"text") for x in result.projections)
    assert get_conn().execute("SELECT count(*) FROM raw_events").fetchone()[0]==0
    assert get_conn().execute("SELECT count(*) FROM native_relation_edge").fetchone()[0]==0


@pytest.mark.parametrize("reason",["disabled","paused","no_onboard","wrong_pin","missing_canonical","collision","two_schema"])
def test_scope_denial(database,reason):
    home,p,canonical=database
    if reason=="disabled":set_source_enabled("ai_tools",False)
    elif reason=="paused":set_state("status","paused")
    elif reason=="no_onboard":set_state("sources_onboarded","")
    elif reason=="missing_canonical":
        c=get_conn();c.execute("DELETE FROM sources WHERE id=?",(canonical,));c.commit()
    elif reason=="collision":ensure_source("ai_tools","other#0@"+str(p.parent/"other.db"))
    elif reason=="two_schema":
        with sqlite3.connect(p) as c:c.execute("CREATE TABLE session_v2(id TEXT)")
    seen=[]
    run(home,seen.append,producer="wrong" if reason=="wrong_pin" else PIN)
    assert not seen


def test_concurrent_wal_and_policy_change(database,monkeypatch):
    home,p,_=database
    writer=sqlite3.connect(p)
    writer.execute("PRAGMA journal_mode=WAL")
    old=fixture_host.FixtureProbe.acquire
    def mutate(self,conn,authority):
        result=old(self,conn,authority)
        assert result is not None
        writer.execute("UPDATE part SET data=json_set(data,'$.text','late') WHERE id='p2'")
        writer.commit()
        return result
    monkeypatch.setattr(fixture_host.FixtureProbe,"acquire",mutate)
    seen=[]
    try:run(home,seen.append)
    finally:writer.close()
    assert not seen
    def revoke(self,conn,authority):
        result=old(self,conn,authority)
        assert result is not None
        set_source_enabled("ai_tools",False)
        return result
    monkeypatch.setattr(fixture_host.FixtureProbe,"acquire",revoke)
    run(home,seen.append)
    assert not seen


def test_revision_update_read_even_unchanged_watermark(database):
    home,p,_=database
    seen=[]
    run(home,seen.append);assert len(seen)==1
    with sqlite3.connect(p) as c:
        c.execute("UPDATE part SET data=json_set(data,'$.text','corrected') WHERE id='p2'")
        c.commit()
    assert run(home,seen.append)==[] and len(seen)==2
    from penpal.sources.recipes.native_sql_observation import reconcile
    manifest,_,_=fixture_host._package("opencode-v1-message-part")
    delta=reconcile(seen[0].snapshot,seen[1].snapshot,manifest)
    assert delta.invalidate_partition and {x.native_id for x in delta.changed}=={"p2"}
