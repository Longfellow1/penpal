"""Selected-only staged profile, actual canonical transaction and ledger."""
import json
import os
from pathlib import Path
import pwd
import sqlite3

import pytest

from penpal.sources.recorded_pilot import inspect,seed,capture
from penpal.sources.recorded_relation_recorder import Recorder
from penpal.store.recorded_stage import ManagedLineage,prepare,prepared_scope
from penpal.store.db import init_db,get_conn,close
from penpal.store.repository import set_state
from penpal.store.recorded_relation_owner import RecordingRefused
from test_recorded_eligibility import insert_partition,SCHEMA
from test_recorded_corroboration import add_message


def make_source(home):
    path=home/".local/share/opencode/opencode.db"
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as c:
        c.executescript("""
        CREATE TABLE session(id TEXT PRIMARY KEY,directory TEXT NOT NULL);
        CREATE TABLE message(id TEXT PRIMARY KEY,session_id TEXT NOT NULL,time_created INTEGER NOT NULL,time_updated INTEGER NOT NULL,data TEXT NOT NULL);
        CREATE TABLE part(id TEXT PRIMARY KEY,message_id TEXT NOT NULL,session_id TEXT NOT NULL,time_created INTEGER NOT NULL,time_updated INTEGER NOT NULL,data TEXT NOT NULL);
        CREATE INDEX message_session_time_created_id_idx ON message(session_id,time_created,id);
        CREATE INDEX part_session_idx ON part(session_id);
        """)
        insert_partition(c,"chosen")
        insert_partition(c,"other")
    return path


@pytest.fixture
def pilot(tmp_path,monkeypatch):
    home=(tmp_path/"pilot-home").resolve()
    assert home.is_relative_to(tmp_path.resolve()) and not home.is_relative_to(Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())
    home.mkdir();monkeypatch.setenv("HOME",str(home));monkeypatch.setenv("PENPAL_ISOLATED","1")
    path=make_source(home)
    locator=f"opencode#0@{path}"
    plan=inspect(home,locator,SCHEMA,"chosen")["plan"]
    db=home/".penpal/penpal.db";db.parent.mkdir(exist_ok=True)
    init_db(db);set_state("status","running");set_state("sources_onboarded",'{"via":"pilot"}')
    lineage=ManagedLineage(home/"epoch",create=True);backup=prepare(lineage)
    with prepared_scope(backup.database,lineage):
        init_db(db)
        rec=Recorder(lineage)
        eid,count=seed(rec,home,locator,SCHEMA,"chosen",plan)
        assert count==2
        yield home,path,rec,eid
    close()


def add_pair(path):
    with sqlite3.connect(path) as c:
        add_message(c,"chosen","request",1770000000010,"user",text="Invented request")
        add_message(c,"chosen","response",1770000000011,"assistant","request","Invented response")
        add_message(c,"other","outside",1770000000012,"user",text="Unselected material")


def test_selected_pilot_append_only_and_replay(pilot):
    _,path,rec,eid=pilot;c=get_conn()
    assert c.execute("SELECT count(*) FROM raw_events").fetchone()[0]==2
    assert c.execute("SELECT count(*) FROM recorded_binding").fetchone()[0]==0
    add_pair(path)
    assert capture(rec,eid)=={"status":"captured","new":2,"coverage":"unknown"}
    assert c.execute("SELECT count(*) FROM raw_events").fetchone()[0]==4
    assert c.execute("SELECT count(*) FROM recorded_binding").fetchone()[0]==2
    prior=tuple(c.iterdump())
    assert capture(rec,eid)["status"]=="unchanged"
    assert tuple(c.iterdump())==prior


@pytest.mark.parametrize("change",["late","edit","tie","malformed","filtered"])
def test_bad_selected_batch_refuses_atomically(pilot,change):
    _,path,rec,eid=pilot;c=get_conn();prior=tuple(c.iterdump())
    with sqlite3.connect(path) as src:
        if change=="late":add_message(src,"chosen","late",1770000000000,"user",text="Late material")
        elif change=="tie":add_message(src,"chosen","tie",1770000000001,"user",text="Tied material")
        elif change=="edit":src.execute("UPDATE part SET data=json_set(data,'$.text','edited') WHERE id='chosen-p0'")
        elif change=="malformed":src.execute("UPDATE part SET data='not-json' WHERE id='chosen-p0'")
        else:
            add_message(src,"chosen","filtered",1770000000010,"user",text="Filtered material")
            src.execute("UPDATE part SET data=json_set(data,'$.synthetic',1) WHERE id='filtered-part'")
            add_message(src,"chosen","valid-next",1770000000011,"user",text="Valid material must not partially commit")
    # A capture-only structural addition without projected text is also incomplete.
    with pytest.raises(RecordingRefused):
        capture(rec,eid)
    assert tuple(c.iterdump())==prior


def test_actual_owner_cli_and_stdio(tmp_path,monkeypatch):
    import asyncio
    import subprocess
    import sys
    import penpal
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client

    home=(tmp_path/"external-profile").resolve()
    assert home.is_relative_to(tmp_path.resolve()) and not home.is_relative_to(Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())
    home.mkdir(mode=0o700)
    path=make_source(home)
    locator=f"opencode#0@{path}"
    env={**os.environ,"PYTHONPATH":str(Path(penpal.__file__).resolve().parent.parent),"PENPAL_ISOLATED":"1"}
    env.pop("PENPAL_TOKEN",None);env.pop("PENPAL_CLIENT",None)
    prefix=[sys.executable,"-m","penpal.recorded_pilot_cli","--profile",str(home)]
    selection=["--source",locator,"--schema",SCHEMA,"--partition","chosen","--client","reader"]

    def cli(*args):
        result=subprocess.run([*prefix,*args],env=env,cwd=tmp_path,capture_output=True,text=True,timeout=25)
        assert result.returncode==0,result.stderr
        return json.loads(result.stdout)

    assert cli("status")["status"]=="off"
    plan=cli("inspect",*selection)
    assert plan["status"]=="eligible" and not (home/".penpal").exists()
    assert cli("enable",*selection,"--confirm",plan["confirm"])["baseline_anchors"]==2
    add_pair(path)
    assert cli("capture")["new"]==2
    grant=cli("grant","--confirm","reader")
    token=grant["token"]
    params=StdioServerParameters(command=prefix[0],args=[*prefix[1:],"serve"],env={**env,"PENPAL_TOKEN":token,"PENPAL_CLIENT":"reader"},cwd=str(tmp_path))

    async def run():
        async with stdio_client(params) as (a,b):
            async with ClientSession(a,b) as session:
                await session.initialize()
                assert "get_event_evidence_preview" in {t.name for t in (await session.list_tools()).tools}
                search=(await session.call_tool("search_context",{"keywords":["Invented request"],"sources":["ai_tools"]})).structuredContent
                anchor=next(r["evidence_id"] for r in search["results"] if "Invented request" in r.get("snippet",""))
                preview=(await session.call_tool("get_event_evidence_preview",{"evidence_id":anchor})).structuredContent
                assert preview["proof_state"]=="recorded_source_declaration"
                assert len(preview["context_candidates"])==1
                permit_file=home/".penpal/selected-preview.json"
                old=json.loads(permit_file.read_text())
                permit_file.write_text(json.dumps({**old,"client":"other-client"}))
                assert (await session.call_tool("get_event_evidence_preview",{"evidence_id":anchor})).structuredContent["status"]=="permission_denied"
                refused=await asyncio.to_thread(subprocess.run,[*prefix,"serve"],env={**env,"PENPAL_TOKEN":token,"PENPAL_CLIENT":"reader"},
                                               cwd=tmp_path,capture_output=True,text=True,timeout=10)
                assert refused.returncode!=0 and not refused.stdout
                permit_file.write_text(json.dumps(old))
                plan=await asyncio.to_thread(cli,"disable")
                assert (await asyncio.to_thread(cli,"disable","--confirm",plan["confirm"]))["status"]=="off"
                denied=(await session.call_tool("get_event_evidence_preview",{"evidence_id":anchor})).structuredContent
                assert denied["status"]=="permission_denied"
                assert (await session.call_tool("get_evidence",{"evidence_id":anchor})).structuredContent["evidence"]["excerpt"]=="Invented request"
        # Reopen same explicit profile, no preview after disable; read remains.
        async with stdio_client(params) as (a,b):
            async with ClientSession(a,b) as session:
                await session.initialize()
                assert "get_event_evidence_preview" not in {t.name for t in (await session.list_tools()).tools}
                assert (await session.call_tool("search_context",{"keywords":["Invented request"]})).structuredContent["results"]

    asyncio.run(run())
    assert cli("status")["status"]=="off"
    with sqlite3.connect(home/".penpal/penpal.db") as conn:
        assert conn.execute("SELECT count(*) FROM raw_events").fetchone()[0]==4
    denied=subprocess.run([*prefix,"capture"],env=env,cwd=tmp_path,capture_output=True,text=True,timeout=25)
    assert denied.returncode!=0


def test_source_change_before_owned_commit_refuses(pilot,monkeypatch):
    from penpal.sources import recorded_pilot
    _,path,rec,eid=pilot
    c=get_conn();prior=tuple(c.iterdump())
    add_pair(path)
    original=recorded_pilot._fresh
    def change(subject,home,locator):
        with sqlite3.connect(path) as source:
            source.execute("UPDATE part SET time_updated=2 WHERE id='request-part'")
        return original(subject,home,locator)
    monkeypatch.setattr(recorded_pilot,"_fresh",change)
    with pytest.raises(RecordingRefused,match="selected source changed"):
        capture(rec,eid)
    assert tuple(c.iterdump())==prior


def test_optional_pilot_gate_changes_during_real_mcp_publication(pilot,monkeypatch):
    import asyncio
    from mcp.shared.memory import create_connected_server_and_client_session
    from penpal.mcp import audit
    from penpal.mcp.auth import create_grant
    from penpal.mcp.server import build_server

    _,path,rec,eid=pilot;add_pair(path);capture(rec,eid)
    conn=get_conn()
    ev=conn.execute("SELECT v.id FROM evidence v JOIN raw_events e ON e.id=v.event_id WHERE e.external_id='chosen:request-part'").fetchone()[0]
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    active=True
    record=audit.record
    def change(*a,**kw):
        nonlocal active
        result=record(*a,**kw)
        if kw.get("reason_code")=="recorded_preview":
            active=False
        return result
    monkeypatch.setattr(audit,"record",change)

    async def run():
        server=build_server(token_provider=lambda:token,client_provider=lambda:"reader",
                            experimental_event_preview=True,recorded_lineage=rec.lineage,
                            recorded_gate=lambda c,client:active)
        async with create_connected_server_and_client_session(server._mcp_server) as client:
            out=await client.call_tool("get_event_evidence_preview",{"evidence_id":f"evd_{ev}"})
            assert out.structuredContent["status"]=="permission_denied"
    asyncio.run(run())


def _cli_fixture(tmp_path):
    import penpal
    import sys
    home=(tmp_path/"cli-profile").resolve()
    assert home.is_relative_to(tmp_path.resolve()) and not home.is_relative_to(Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())
    home.mkdir(mode=0o700)
    path=make_source(home)
    env={**os.environ,"PYTHONPATH":str(Path(penpal.__file__).resolve().parent.parent),"PENPAL_ISOLATED":"1"}
    env.pop("PENPAL_TOKEN",None);env.pop("PENPAL_CLIENT",None)
    prefix=[sys.executable,"-m","penpal.recorded_pilot_cli","--profile",str(home)]
    selection=["--source",f"opencode#0@{path}","--schema",SCHEMA,"--partition","chosen","--client","reader"]
    return home,path,env,prefix,selection


@pytest.mark.parametrize("fault",["seed","permit"])
def test_exact_setup_incomplete_recovery(tmp_path,fault):
    import subprocess
    home,path,env,prefix,selection=_cli_fixture(tmp_path)
    def run(*args):
        return subprocess.run([*prefix,*args],env=env,cwd=tmp_path,capture_output=True,text=True,timeout=25)
    check=run("inspect",*selection)
    assert check.returncode==0
    plan=json.loads(check.stdout)["confirm"]
    # Inject one benign setup failure in a disposable child process.
    inject=(
        "import penpal.recorded_pilot_cli as c\n"
        "def fail(*a,**k): raise RuntimeError('invented setup failure')\n"
    )
    if fault=="permit":
        inject+="c._write_permit=fail\n"
    else:
        # Inject only after CLI bootstrap sets HOME; import source within read-only context.
        inject=("import penpal.recorded_pilot_cli as c\n"
                "original=c._write_json\n"
                "def fail_pending(path,permit):\n"
                " original(path,permit)\n"
                " if path.name.endswith('pending.json'):\n"
                "  from penpal.store import recorded_stage\n"
                "  prepare=recorded_stage.prepare\n"
                "  def fail_after_prepare(*a,**k):\n"
                "   prepare(*a,**k)\n"
                "   raise RuntimeError('invented setup interruption')\n"
                "  recorded_stage.prepare=fail_after_prepare\n"
                "c._write_json=fail_pending\n")
    inject+="raise SystemExit(c.main())"
    broken=subprocess.run([prefix[0],"-c",inject,*prefix[3:],"enable",*selection,"--confirm",plan],
                          env=env,cwd=tmp_path,capture_output=True,text=True,timeout=25)
    assert broken.returncode!=0
    assert json.loads(run("status").stdout)["status"]=="setup_incomplete"
    if fault=="permit":
        with sqlite3.connect(home/".penpal/penpal.db") as conn:
            assert conn.execute("SELECT count(*) FROM raw_events").fetchone()[0]==2
    recovered=run("enable",*selection,"--confirm",plan)
    assert recovered.returncode==0,recovered.stderr
    assert json.loads(recovered.stdout)["baseline_anchors"]==2
    with sqlite3.connect(home/".penpal/penpal.db") as conn:
        assert conn.execute("SELECT count(*) FROM raw_events").fetchone()[0]==2
    assert not (home/".penpal/selected-preview-pending.json").exists()


@pytest.mark.parametrize("bad",["synthetic","low_signal","empty"])
def test_bad_baseline_never_creates_profile(tmp_path,bad):
    import subprocess
    home,path,env,prefix,selection=_cli_fixture(tmp_path)
    with sqlite3.connect(path) as conn:
        if bad=="synthetic":conn.execute("UPDATE part SET data=json_set(data,'$.synthetic',1) WHERE id='chosen-p0'")
        elif bad=="low_signal":conn.execute("UPDATE part SET data=json_set(data,'$.text','!') WHERE id='chosen-p0'")
        else:
            conn.execute("DELETE FROM part WHERE session_id='chosen'")
            conn.execute("DELETE FROM message WHERE session_id='chosen'")
    result=subprocess.run([*prefix,"inspect",*selection],env=env,cwd=tmp_path,capture_output=True,text=True,timeout=25)
    assert result.returncode!=0 and not (home/".penpal").exists()


def test_concurrent_grant_mint_only_one(tmp_path):
    import subprocess
    from concurrent.futures import ThreadPoolExecutor
    home,_,env,prefix,selection=_cli_fixture(tmp_path)
    def run(*args):
        return subprocess.run([*prefix,*args],env=env,cwd=tmp_path,capture_output=True,text=True,timeout=25)
    plan=json.loads(run("inspect",*selection).stdout)["confirm"]
    assert run("enable",*selection,"--confirm",plan).returncode==0
    inject="""import penpal.recorded_pilot_cli as cli
from contextlib import contextmanager
from time import sleep
original=cli._opened
@contextmanager
def opened(root):
    with original(root) as scope:
        from penpal.mcp import auth
        create=auth.create_grant
        def delayed(*a,**k):
            sleep(.3)
            return create(*a,**k)
        auth.create_grant=delayed
        yield scope
cli._opened=opened
raise SystemExit(cli.main())
"""
    def delayed_grant(_):
        return subprocess.run([prefix[0],"-c",inject,*prefix[3:],"grant","--confirm","reader"],
                              env=env,cwd=tmp_path,capture_output=True,text=True,timeout=25)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(delayed_grant,range(2)))
    assert sorted(r.returncode for r in results)==[0,1]
    with sqlite3.connect(home/".penpal/penpal.db") as conn:
        assert conn.execute("SELECT count(*) FROM access_grants WHERE revoked_at IS NULL").fetchone()[0]==1


def test_ordinary_local_permit_edit_not_new_client_authority(tmp_path):
    import subprocess
    home,_,env,prefix,selection=_cli_fixture(tmp_path)
    def run(*args):
        return subprocess.run([*prefix,*args],env=env,cwd=tmp_path,capture_output=True,text=True,timeout=25)
    plan=json.loads(run("inspect",*selection).stdout)["confirm"]
    assert run("enable",*selection,"--confirm",plan).returncode==0
    file=home/".penpal/selected-preview.json"
    original=json.loads(file.read_text())
    file.write_text(json.dumps({**original,"client":"other-client"}))
    assert run("grant","--confirm","other-client").returncode!=0
    with sqlite3.connect(home/".penpal/penpal.db") as conn:
        assert conn.execute("SELECT count(*) FROM access_grants").fetchone()[0]==0
    file.write_text(json.dumps(original))
    assert run("grant","--confirm","reader").returncode==0
    assert run("revoke","--confirm","reader").returncode==0
    with sqlite3.connect(home/".penpal/penpal.db") as conn:
        assert conn.execute("SELECT count(*) FROM access_grants WHERE revoked_at IS NULL").fetchone()[0]==0
