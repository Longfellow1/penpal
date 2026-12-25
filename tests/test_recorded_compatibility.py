"""Isolated additive compatibility OFF proof. No feature activation."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from penpal.store import recorded_compatibility as compatible
from penpal.store.db import init_db,get_conn,close,canonical_supported_schema,DatabaseSchemaTooNewError
from penpal.store.recorded_stage import ManagedLineage,prepare,prepared_scope
from penpal.store.migrations import SCHEMA_VERSION,DEFAULT_SCHEMA_VERSION
from test_recorded_eligibility import corpus,SCHEMA,SINCE,UNTIL  # noqa: F401
from test_recorded_corroboration import add_message
from penpal.sources import importer
from penpal.store.sync_repo import get_cursor,ensure_source
from penpal.mcp.auth import create_grant,check_access,revoke_token
from penpal.runtime.evaluate import loaded_identity
from penpal.config import Config


def canonical(conn):
    tables=("raw_events","evidence","sources","sync_cursors","access_grants","client_whitelist",
            "policies","app_state","sessions")
    result={t:[tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY rowid")] for t in tables}
    result["fts"]=[tuple(r) for r in conn.execute("SELECT rowid FROM raw_events_fts WHERE raw_events_fts MATCH 'Invented' ORDER BY rowid")]
    return result


def _prepare(corpus):  # noqa: F811
    home,path,mid,cid=corpus;db=home/".penpal/penpal.db"
    backup,sha=compatible.prepare_compatible_off(db,quiescent=True)
    assert backup.is_file() and len(sha)==64
    return home,path,mid,cid,db,backup


def test_default45_never_prepares_compatible_schema(corpus):  # noqa: F811
    home,_,_,_=corpus;db=home/".penpal/penpal.db"
    close();init_db(db)
    assert SCHEMA_VERSION==DEFAULT_SCHEMA_VERSION==canonical_supported_schema(db)==45
    assert get_conn().execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]==45
    assert not get_conn().execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'recorded_*'").fetchone()


def test_prior_private_stage_not_ordinary_compatibility(corpus,tmp_path):  # noqa: F811
    home,_,_,_=corpus;db=home/".penpal/penpal.db"
    lineage=ManagedLineage(tmp_path/"old-private-epoch",create=True)
    backup=prepare(lineage)
    with prepared_scope(backup.database,lineage):
        init_db(db);assert get_conn()
    # This is the real prior failure mode: prepared private46 cannot
    # provide normal canonical reads outside its context. It still must deny.
    with pytest.raises(DatabaseSchemaTooNewError):
        get_conn()
    close()
    with pytest.raises(DatabaseSchemaTooNewError):
        init_db(db)
    assert canonical_supported_schema(db)==45
    lineage.path.unlink()
    with pytest.raises(DatabaseSchemaTooNewError):
        init_db(db)


def test_compatible_off_preserves_canonical_and_normal_worker_context(corpus):  # noqa: F811
    home,path,mid,cid=corpus
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    before=canonical(get_conn())
    home,path,mid,cid,db,backup=_prepare(corpus)
    assert canonical(get_conn())==before
    assert canonical_supported_schema(db)==46
    assert loaded_identity(Config()).supported_schema_version==46
    assert SCHEMA_VERSION==45
    assert not (home/".penpal/selected-preview-epoch").exists()
    with sqlite3.connect(backup) as old:
        assert canonical(old)==before
        assert old.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]==45
    close();init_db(db)
    def worker():
        c=get_conn()
        assert c.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]==46
        assert check_access(token,"reader","read").grant is not None
        new_id=ensure_source("ai_tools","/invented/new-thread")
        close()
        return new_id
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(worker).result()>0
    with sqlite3.connect(path) as source:
        add_message(source,"chosen","ordinary-next",1770000000010,"user",text="Invented ordinary delta")
        add_message(source,"other","ordinary-other",1770000000011,"user",text="Invented other delta")
    result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
    assert result.status=="done" and result.events==2
    assert get_cursor(cid)["watermark"]==1770000000011
    c=get_conn()
    assert c.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]==6
    assert c.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]==6
    assert c.execute("SELECT COUNT(*) FROM raw_events_fts WHERE raw_events_fts MATCH 'Invented'").fetchone()[0]==6
    assert not c.execute("SELECT 1 FROM recorded_owner").fetchone()
    assert not c.execute("SELECT 1 FROM recorded_binding").fetchone()
    assert not c.execute("SELECT 1 FROM recorded_stage_authority").fetchone()
    assert check_access(token,"reader","read").grant
    # Canonical forget + evidence/FTS privacy remain ordinary; backup pruned.
    from penpal.services import purge
    from penpal.store.purge_contract import PurgeSelector
    victim=c.execute("SELECT id,ts_start FROM raw_events WHERE external_id='chosen:ordinary-next-part'").fetchone()
    preview=purge.preview_purge(PurgeSelector(source="ai_tools",since=victim[1],until=victim[1]))
    assert dict(preview.counts)["raw_events"]==1 and dict(preview.counts)["evidence"]==1
    actual=purge.commit_purge(preview)
    assert actual.backup_cleanup_complete and not backup.exists()
    assert not c.execute("SELECT 1 FROM raw_events WHERE id=?",(victim[0],)).fetchone()
    assert not c.execute("SELECT 1 FROM raw_events_fts WHERE rowid=? AND raw_events_fts MATCH 'ordinary'",(victim[0],)).fetchone()
    assert get_cursor(cid)["watermark"]==1770000000011
    assert revoke_token(token)==1 and check_access(token,"reader","read").grant is None
    assert canonical_supported_schema(db)==46


def test_actual_normal_fresh_stdio_and_old_wheel_refusal(corpus,tmp_path):  # noqa: F811
    import penpal
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client
    home,_,_,_=corpus
    db=home/".penpal/penpal.db"
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    before=canonical(get_conn())
    old=os.environ.get("M511_OLD_PYTHON")
    if not old:
        pytest.skip("exact public stock wheel interpreter not supplied")
    old_env={k:v for k,v in os.environ.items() if k!="PYTHONPATH"}
    stock_read=subprocess.run([old,"-I","-c",
        "import sys; from pathlib import Path; from penpal.store.db import init_db; from penpal.mcp.tools import search_context; init_db(Path(sys.argv[1])); assert search_context(__import__('os').environ['PENPAL_TOKEN'],['Invented'],client='reader')['results']",
        str(db)],env={**old_env,"PENPAL_TOKEN":token},cwd=tmp_path,capture_output=True,text=True,timeout=15)
    assert stock_read.returncode==0,stock_read.stderr
    _,_,_,_,db,backup=_prepare(corpus)
    assert canonical(get_conn())==before
    env={**os.environ,"PYTHONPATH":str(Path(penpal.__file__).resolve().parent.parent),
         "PENPAL_TOKEN":token,"PENPAL_CLIENT":"reader","PENPAL_RUNTIME_DISABLE_LAUNCHD_PROBE":"1"}
    # Ordinary compatibility is not provided by the isolated fixture flag:
    # remove it only for this child, whose HOME is positively synthetic.
    assert Path(env["HOME"]).resolve().is_relative_to(tmp_path.resolve())
    env.pop("PENPAL_ISOLATED",None)
    params=StdioServerParameters(command=sys.executable,args=["-m","penpal","mcp","serve"],env=env,cwd=str(tmp_path))
    async def run():
        async with stdio_client(params) as (r,w):
            async with ClientSession(r,w) as session:
                await session.initialize()
                tools={t.name for t in (await session.list_tools()).tools}
                assert "search_context" in tools and "get_event_evidence_preview" not in tools
                found=(await session.call_tool("search_context",{"keywords":["Invented"]})).structuredContent
                assert found["status"]=="ok" and found["results"]
                anchor=found["results"][0]["evidence_id"]
                evidence=(await session.call_tool("get_evidence",{"evidence_id":anchor})).structuredContent
                assert evidence["evidence"]["id"]==anchor
                timeline=(await session.call_tool("get_timeline",{"start":"2026-02-02","end":"2026-02-02","sources":["ai_tools"]})).structuredContent
                assert timeline["status"]=="ok" and timeline["results"]
    asyncio.run(run())
    assert canonical(get_conn())==before
    proc=subprocess.run([old,"-I","-c","from pathlib import Path; from penpal.store.db import init_db; init_db(Path(__import__('sys').argv[1]))",str(db)],
                        env=old_env,cwd=tmp_path,capture_output=True,text=True,timeout=15)
    assert proc.returncode!=0 and "DatabaseSchemaTooNewError" in proc.stderr
    assert canonical(get_conn())==before


@pytest.mark.parametrize("change",["header","seal","schema","future","orphan"])
def test_compatible_off_malformed_profile_fails_closed(corpus,change):  # noqa: F811
    _,_,_,_,db,_=_prepare(corpus);c=get_conn()
    if change=="header":c.execute("DELETE FROM recorded_compatibility")
    elif change=="seal":c.execute("UPDATE recorded_schema_seal SET definition='wrong'")
    elif change=="schema":c.execute("ALTER TABLE recorded_compatibility ADD COLUMN extra TEXT")
    elif change=="future":c.execute("INSERT INTO _schema_version VALUES(47,'invented')")
    else:c.execute("INSERT INTO recorded_node VALUES('orphan','n','part','r',NULL,1,'s')")
    c.commit()
    with pytest.raises(DatabaseSchemaTooNewError):
        get_conn()
    close()
    with pytest.raises(DatabaseSchemaTooNewError):
        init_db(db)
    assert canonical_supported_schema(db)==45


@pytest.mark.parametrize("step",["before_backup","after_backup","mid_ddl","after_commit"])
def test_compatible_migration_crash_boundaries(corpus,monkeypatch,step):  # noqa: F811
    home,_,_,_=corpus;db=home/".penpal/penpal.db"
    before=canonical(get_conn())
    original=compatible._apply_transactional
    def fail(*a,**k):
        raise RuntimeError("invented migration interruption")
    if step=="before_backup":
        monkeypatch.setattr(compatible,"write_pre_migration_backup",fail)
    elif step=="after_backup":
        monkeypatch.setattr(compatible,"_apply_transactional",fail)
    elif step=="mid_ddl":
        def halfway(conn):
            compatible.create_candidate_schema(conn)
            fail()
        monkeypatch.setattr(compatible,"_create_off",halfway)
    else:
        def after(*a,**k):
            original(*a,**k)
            fail()
        monkeypatch.setattr(compatible,"_apply_transactional",after)
    with pytest.raises(RuntimeError,match="invented"):
        compatible.prepare_compatible_off(db,quiescent=True)
    assert canonical(get_conn())==before
    version=get_conn().execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]
    assert version==(46 if step=="after_commit" else 45)
    backups=tuple(db.parent.glob("penpal.db.v45-*.bak"))
    assert bool(backups)==(step!="before_backup")
    if step!="after_commit":
        assert not get_conn().execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'recorded_*'").fetchone()
    close();init_db(db)
    assert canonical_supported_schema(db)==version
    assert canonical(get_conn())==before


def test_changed_schema_with_recomputed_self_seal_still_denied(corpus):  # noqa: F811
    from penpal.store.recorded_relation_owner import _schema_digest
    _,_,_,_,db,_=_prepare(corpus);c=get_conn()
    c.execute("DROP TRIGGER recorded_policy_insert")
    c.execute("UPDATE recorded_schema_seal SET definition=? WHERE singleton=1",(_schema_digest(c),))
    c.commit()
    with pytest.raises(DatabaseSchemaTooNewError):
        get_conn()
    assert canonical_supported_schema(db)==45


def test_exact_seal_cache_not_shared_between_connections(corpus,monkeypatch):  # noqa: F811
    _,_,_,_,db,_=_prepare(corpus)
    original=compatible._schema_digest
    calls=[]
    def traced(conn):
        calls.append(conn)
        return original(conn)
    monkeypatch.setattr(compatible,"_schema_digest",traced)
    with sqlite3.connect(db) as a,sqlite3.connect(db) as b:
        assert compatible.compatible_off_connection_allowed(a,46)
        assert compatible.compatible_off_connection_allowed(a,46)
        assert compatible.compatible_off_connection_allowed(b,46)
    assert calls==[a,b]
    a.close();b.close()


def test_app_normal_startup_and_runtime_identity_separation(corpus,monkeypatch):  # noqa: F811
    from penpal import app
    import importlib
    evaluator=importlib.import_module("penpal.runtime.evaluate")
    _,_,_,_,db,_=_prepare(corpus)
    cfg=Config();cfg.app.db_path=str(db)
    assert evaluator.loaded_identity(cfg).supported_schema_version==46
    monkeypatch.setattr(evaluator,"_installed_fingerprint",lambda:"different-installation")
    monkeypatch.setattr(evaluator,"_code_fingerprint",lambda:"loaded-compatibility")
    assert evaluator.current_identity(cfg).supported_schema_version==45
    assert evaluator.loaded_identity(cfg).supported_schema_version==46
    monkeypatch.setattr(app,"setup_logging",lambda *_:None)
    monkeypatch.setattr(app,"cap_launchd_output_logs",lambda:[])
    class Lock:
        def __init__(self,*a):pass
        def acquire(self):return True
        def release(self):pass
    monkeypatch.setattr(app,"SingleInstanceLock",Lock)
    monkeypatch.setattr(app,"_suspend_for_new_schema",lambda *a:pytest.fail("compatible OFF suspended"))
    class ReachedCanonicalOpen(Exception):pass
    def actual_open(path):
        init_db(path)
        assert get_conn().execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]==46
        raise ReachedCanonicalOpen()
    monkeypatch.setattr(app,"init_db",actual_open)
    with pytest.raises(ReachedCanonicalOpen):
        app.run(cfg)


def test_normal_compatible_off_rebucket_and_grants(corpus,monkeypatch):  # noqa: F811
    from penpal.store import buckets
    from penpal.mcp.tools import search_context,get_evidence
    _,_,_,_,db,_=_prepare(corpus)
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    found=search_context(token,["Invented"],client="reader")
    assert found["status"]=="ok" and found["results"]
    anchor=found["results"][0]["evidence_id"]
    cfg=Config.model_validate({"buckets":{"source_defaults":{"ai_tools":"Private"}}})
    monkeypatch.setattr(Config,"load",classmethod(lambda cls,**kw:cfg))
    buckets.reset_cache()
    try:
        assert buckets.reapply_buckets(get_conn())==4
        assert get_conn().execute("SELECT COUNT(*) FROM raw_events WHERE bucket='Private'").fetchone()[0]==4
        assert get_evidence(token,anchor,client="reader")["status"]=="not_found"
        assert not search_context(token,["Invented"],client="reader").get("results")
        assert canonical_supported_schema(db)==46
    finally:
        buckets.reset_cache()
