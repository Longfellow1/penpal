"""M8.2c actual importer -> authorized SDK preview controls."""
# ruff: noqa: F811
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import pytest
from mcp import ClientSession,StdioServerParameters
from mcp.client.stdio import stdio_client
from penpal.mcp.auth import create_grant,revoke_token,rotate_grant
from penpal.mcp import tools as api
from penpal.services import recorded_lifecycle as life
from penpal.sources import sink
from penpal.store.db import get_conn,close,init_db
from test_recorded_lifecycle import profile  # noqa: F401
from test_recorded_eligibility import corpus  # noqa: F401
from test_recorded_lifecycle_observer import enroll,capture,run,source,graph
from test_recorded_corroboration import add_message


def env_for(profile,token):
    import penpal
    env={**os.environ,"PYTHONPATH":str(Path(penpal.__file__).resolve().parent.parent),
         "PENPAL_TOKEN":token,"PENPAL_CLIENT":"fixture-reader","PENPAL_RUNTIME_DISABLE_LAUNCHD_PROBE":"1"}
    assert Path(env["HOME"]).resolve()==profile[0]
    return env


@asynccontextmanager
async def wire(profile,token=None,enabled=True):
    args=["-m","penpal","mcp","serve"]
    if enabled:args+=["--recorded-event-preview-lineage",str(profile[2].path)]
    params=StdioServerParameters(command=sys.executable,args=args,env=env_for(profile,token or profile[3]),cwd=str(profile[0]))
    async with stdio_client(params) as (r,w):
        async with ClientSession(r,w) as client:
            await client.initialize()
            yield client


async def call(client,name,params):
    response=await asyncio.wait_for(client.call_tool(name,params),timeout=8)
    assert json.loads(response.content[0].text)==response.structuredContent
    return response.structuredContent


async def locate(client,marker):
    found=await call(client,"search_context",{"keywords":[marker]})
    assert found["status"]=="ok" and found["results"],found
    matches=[r for r in found["results"] if marker in json.dumps(r,ensure_ascii=False)]
    assert len(matches)==1,matches
    return matches[0]["evidence_id"]


async def preview(client,anchor,**kw):
    return await call(client,"get_event_evidence_preview",{"evidence_id":anchor,**kw})


def paired(profile):
    enroll(profile)
    with sqlite3.connect(source(profile)) as native:
        add_message(native,"chosen","parent",1770000000010,"user",text="Invented parentmarker request")
        add_message(native,"chosen","child",1770000000011,"assistant","parent","Invented childmarker response")
        add_message(native,"other","unrelated",1770000000012,"user",text="Invented unrelatedmarker")
    with capture(profile):assert run().events==3
    assert graph()==(("chosen:child-part","Work"),("chosen:parent-part","Work"))


def handle(label):
    row=get_conn().execute("""SELECT v.id FROM evidence v JOIN raw_events e ON e.id=v.event_id
        WHERE e.external_id=?""",(label,)).fetchone()
    assert row
    return "evd_"+str(row[0])


def unknown_anchor(payload):
    assert payload["status"]=="ok"
    assert payload["proof_state"]=="unknown" and payload["context_candidates"]==[]
    assert payload["original_state"]=="unknown" and payload["next_cursor"] is None


def test_actual_sdk_default_optin_typed_and_original_missing(profile):
    paired(profile)
    async def scenario():
        async with wire(profile,enabled=False) as client:
            assert "get_event_evidence_preview" not in {t.name for t in (await client.list_tools()).tools}
        async with wire(profile) as client:
            assert "get_event_evidence_preview" in {t.name for t in (await client.list_tools()).tools}
            anchor=await locate(client,"parentmarker")
            child=await locate(client,"childmarker")
            related=await preview(client,anchor)
            assert related["status"]=="ok" and related["proof_state"]=="recorded_source_declaration"
            assert [(r["evidence_id"],r["relation"]) for r in related["context_candidates"]]==[(child,"declared_child_owner")]
            assert related["original_state"]=="unknown" and related["event_membership"]=="unknown"
            source(profile).unlink()
            assert await preview(client,anchor)==related
    asyncio.run(scenario())


def test_actual_sdk_exact_grant_rotation_replacement_revocation(profile):
    paired(profile)
    async def scenario():
        async with wire(profile) as client:
            anchor=await locate(client,"parentmarker")
            assert (await preview(client,anchor))["proof_state"]=="recorded_source_declaration"
            fresh=rotate_grant("fixture-reader")
            assert (await preview(client,anchor))["status"]=="permission_denied"
        async with wire(profile,fresh) as client:
            anchor=await locate(client,"parentmarker")
            assert (await preview(client,anchor))["proof_state"]=="recorded_source_declaration"
            replacement=create_grant("fixture-reader",buckets=["Work"],sources=["ai_tools"])
            revoke_token(fresh)
            assert (await preview(client,anchor))["status"]=="permission_denied"
        async with wire(profile,replacement) as client:
            unknown_anchor(await preview(client,await locate(client,"parentmarker")))
            assert await locate(client,"childmarker")
    asyncio.run(scenario())


def test_actual_sdk_retirement_running_and_restart_ordinary_search(profile):
    paired(profile)
    async def scenario():
        async with wire(profile) as client:
            anchor=await locate(client,"parentmarker")
            assert (await preview(client,anchor))["proof_state"]=="recorded_source_declaration"
            life.retire(profile[2].path,expected_generation=1)
            unknown_anchor(await preview(client,anchor))
            assert await locate(client,"childmarker")
        async with wire(profile) as client:
            unknown_anchor(await preview(client,await locate(client,"parentmarker")))
    asyncio.run(scenario())


def test_hidden_vs_absent_and_same_owner_before_visible_cap(profile,monkeypatch):
    enroll(profile)
    real=sink.resolve_for_event
    def classify(conn,source,app_name,process_name=None,**kw):
        if ":msg:hidden-" in json.loads(kw["metadata_json"]).get("artifact",""):return "Private"
        return real(conn,source,app_name,process_name,**kw)
    monkeypatch.setattr(sink,"resolve_for_event",classify)
    # Include all sibling parts in actual initial import. Adding parts to an
    # already-watermarked message is ignored by the ordinary importer.
    with sqlite3.connect(source(profile)) as native:
        add_message(native,"chosen","parent",1770000000010,"user",text="Invented parentmarker request")
        for i in range(5):
            native.execute("INSERT INTO part VALUES(?, 'parent','chosen',1770000000010,1,?)",
                (f"hidden-{i}",json.dumps({"type":"text","text":f"Invented secret witness {i}"})))
        add_message(native,"chosen","child",1770000000011,"assistant","parent","Invented childmarker response")
    with capture(profile):assert run().events==7
    assert graph()==(("chosen:child-part","Work"),("chosen:parent-part","Work"))
    hidden=handle("chosen:hidden-0")
    async def before():
        async with wire(profile) as client:
            anchor=await locate(client,"parentmarker")
            missing=await preview(client,"evd_999999999")
            assert await preview(client,hidden)==missing
            result=await preview(client,anchor,context_turns=1)
            assert result["proof_state"]=="recorded_source_declaration" and not result["truncated"]
            return anchor,result,missing
    anchor,with_hidden,missing=asyncio.run(before())
    # Synthetic absent twin: remove only the unbound hidden canonical
    # rows/evidence. Preserve all visible IDs and recorded visible relations.
    c=get_conn()
    ids=[r[0] for r in c.execute("SELECT id FROM raw_events WHERE external_id LIKE 'chosen:hidden-%'")]
    assert len(ids)==5
    c.executemany("DELETE FROM evidence WHERE event_id=?",[(i,) for i in ids])
    c.executemany("DELETE FROM raw_events WHERE id=?",[(i,) for i in ids]);c.commit()
    async def after():
        async with wire(profile) as client:
            assert await preview(client,hidden)==missing
            assert json.dumps(await preview(client,anchor,context_turns=1),sort_keys=True)==json.dumps(with_hidden,sort_keys=True)
    asyncio.run(after())


def test_no_visible_bridge_through_private_parent(profile,monkeypatch):
    enroll(profile)
    real=sink.resolve_for_event
    def classify(conn,source,app_name,process_name=None,**kw):
        if ":msg:hidden-parent" in json.loads(kw["metadata_json"]).get("artifact",""):return "Private"
        return real(conn,source,app_name,process_name,**kw)
    monkeypatch.setattr(sink,"resolve_for_event",classify)
    with sqlite3.connect(source(profile)) as native:
        add_message(native,"chosen","ancestor",1770000000010,"user",text="Invented ancestormarker")
        add_message(native,"chosen","hidden-parent",1770000000011,"assistant","ancestor","Invented hiddenmarker")
        add_message(native,"chosen","descendant",1770000000012,"user","hidden-parent","Invented descendantmarker")
    with capture(profile):assert run().events==3
    async def scenario():
        async with wire(profile) as client:
            result=await preview(client,await locate(client,"descendantmarker"))
            unknown_anchor(result);assert "hiddenmarker" not in json.dumps(result)
    asyncio.run(scenario())


def direct(profile,anchor,**kw):
    return api.get_event_evidence_preview(profile[3],anchor,client="fixture-reader",
                                          lifecycle_preview_lineage=profile[2],**kw)


def test_two_snapshot_authority_change_rebuilds_unknown_anchor(profile,monkeypatch):
    paired(profile);anchor=handle("chosen:parent-part")
    assert direct(profile,anchor)["proof_state"]=="recorded_source_declaration"
    real=api.audit.record;calls=[]
    def invalidate(*args,**kw):
        result=real(*args,**kw)
        if kw.get("tool")==api.TOOL_GET_EVENT_PREVIEW and kw.get("allowed") and not calls:
            calls.append(1);conn=get_conn()
            conn.execute("UPDATE sources SET enabled=0 WHERE id=?",(profile[4].cursor_id,));conn.commit()
        return result
    with monkeypatch.context() as m:
        m.setattr(api.audit,"record",invalidate)
        payload=direct(profile,anchor,max_chars=1024)
    assert calls;unknown_anchor(payload)
    assert payload==direct(profile,anchor,max_chars=1024)


def test_two_snapshot_grant_revocation_denies(profile,monkeypatch):
    paired(profile);anchor=handle("chosen:parent-part")
    real=api.audit.record;calls=[]
    def revoke(*args,**kw):
        result=real(*args,**kw)
        if kw.get("tool")==api.TOOL_GET_EVENT_PREVIEW and kw.get("allowed") and not calls:
            calls.append(1);revoke_token(profile[3])
        return result
    monkeypatch.setattr(api.audit,"record",revoke)
    assert direct(profile,anchor)["status"]=="permission_denied" and calls


def test_corrupt_graph_clone_and_epoch_loss_fail_closed(profile):
    paired(profile);home,db,lineage,_,_=profile;anchor=handle("chosen:parent-part")
    clone=home/"copy.sqlite"
    with sqlite3.connect(clone) as dest:get_conn().backup(dest)
    close();init_db(clone)
    unknown_anchor(direct(profile,anchor))
    close();init_db(db)
    assert direct(profile,anchor)["proof_state"]=="recorded_source_declaration"
    conn=get_conn();conn.execute("UPDATE recorded_edge SET stamp='corrupt'");conn.commit()
    unknown_anchor(direct(profile,anchor))
    lineage.path.unlink()
    unknown_anchor(direct(profile,anchor))


def test_explicit_optin_never_creates_missing_or_migrates_default(tmp_path,monkeypatch):
    import penpal
    home=tmp_path/"synthetic-empty";home.mkdir()
    env={**os.environ,"HOME":str(home),"PENPAL_ISOLATED":"1",
         "PENPAL_RUNTIME_DISABLE_LAUNCHD_PROBE":"1","PYTHONPATH":str(Path(penpal.__file__).resolve().parent.parent)}
    args=[sys.executable,"-m","penpal","mcp","serve","--recorded-event-preview-lineage",str(home/"missing-epoch")]
    result=subprocess.run(args,env=env,cwd=home,capture_output=True,text=True,timeout=8)
    assert result.returncode!=0 and not (home/".penpal/penpal.db").exists()
    monkeypatch.setenv("HOME",str(home));monkeypatch.setenv("PENPAL_ISOLATED","1")
    db=home/".penpal/penpal.db";init_db(db);close()
    before=db.read_bytes()
    result=subprocess.run(args,env=env,cwd=home,capture_output=True,text=True,timeout=8)
    assert result.returncode!=0 and db.read_bytes()==before
    with sqlite3.connect(db) as conn:assert conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]==45


def test_recorded_source_lifetime_deleted_recreated_unknown(profile):
    paired(profile);anchor=handle("chosen:parent-part")
    from penpal.store.sync_repo import ensure_source
    conn=get_conn();cid=profile[4].cursor_id
    locator=conn.execute("SELECT locator FROM sources WHERE id=?",(cid,)).fetchone()[0]
    conn.execute("DELETE FROM sources WHERE id=?",(cid,));conn.commit()
    assert ensure_source("ai_tools",locator)!=cid
    unknown_anchor(direct(profile,anchor))


def test_actual_forget_candidate_and_anchor(profile):
    paired(profile);parent=handle("chosen:parent-part");child=handle("chosen:child-part")
    from penpal.services import purge
    from penpal.store.purge_contract import PurgeSelector
    def forget(external):
        row=get_conn().execute("SELECT ts_start FROM raw_events WHERE external_id=?",(external,)).fetchone()
        plan=purge.preview_purge(PurgeSelector(source="ai_tools",since=row[0],until=row[0]))
        assert purge.commit_purge(plan).backup_cleanup_complete
    forget("chosen:child-part")
    unknown_anchor(direct(profile,parent))
    assert direct(profile,child)==direct(profile,"evd_99999999")
    forget("chosen:parent-part")
    assert direct(profile,parent)==direct(profile,"evd_99999999")


def test_two_snapshot_anchor_rebucket_denies_visibility(profile,monkeypatch):
    paired(profile);anchor=handle("chosen:parent-part")
    real=api.audit.record;calls=[]
    def move(*args,**kw):
        result=real(*args,**kw)
        if kw.get("tool")==api.TOOL_GET_EVENT_PREVIEW and kw.get("allowed") and not calls:
            calls.append(1);conn=get_conn()
            conn.execute("UPDATE raw_events SET bucket='Private' WHERE external_id='chosen:parent-part'");conn.commit()
        return result
    monkeypatch.setattr(api.audit,"record",move)
    assert direct(profile,anchor)==direct(profile,"evd_99999999") and calls


def test_two_snapshot_expiry_clock_denies_without_grant_row_mutation(profile,monkeypatch):
    from datetime import datetime,timezone,timedelta
    from penpal.mcp import auth
    now=datetime.now(timezone.utc)
    expiring=create_grant("fixture-reader",buckets=["Work"],sources=["ai_tools"],expires_at=now+timedelta(minutes=2))
    profile=(profile[0],profile[1],profile[2],expiring,profile[4])
    paired(profile);anchor=handle("chosen:parent-part")
    real=api.audit.record;calls=[]
    def expire(*args,**kw):
        result=real(*args,**kw)
        if kw.get("tool")==api.TOOL_GET_EVENT_PREVIEW and kw.get("allowed") and not calls:
            calls.append(1);monkeypatch.setattr(auth,"_now",lambda:now+timedelta(minutes=3))
        return result
    monkeypatch.setattr(api.audit,"record",expire)
    assert direct(profile,anchor)["status"]=="permission_denied" and calls


def test_late_read_exception_corrects_tentative_audit(profile,monkeypatch):
    paired(profile);anchor=handle("chosen:parent-part")
    from penpal.mcp import recorded_preview
    real=recorded_preview._linked;calls=[];audits=[]
    record=api.audit.record
    def fault(*a,**kw):
        calls.append(1)
        if len(calls)==2:raise sqlite3.OperationalError("fixture late read unavailable")
        return real(*a,**kw)
    def audit(*a,**kw):
        if kw.get("tool")==api.TOOL_GET_EVENT_PREVIEW:audits.append((kw.get("allowed"),kw.get("reason_code")))
        return record(*a,**kw)
    monkeypatch.setattr(recorded_preview,"_linked",fault);monkeypatch.setattr(api.audit,"record",audit)
    assert direct(profile,anchor)["status"]!="ok"
    assert audits==[(True,"recorded_preview"),(False,"publication_changed")]


def test_symlinked_epoch_optional_unknown_no_target_read(profile):
    paired(profile);anchor=handle("chosen:parent-part");lineage=profile[2]
    target=profile[0]/"invented-unrelated-file";target.write_text("untouched")
    lineage.path.unlink();lineage.path.symlink_to(target)
    unknown_anchor(direct(profile,anchor))
    assert target.read_text()=="untouched"


def test_attach_race_does_not_open_replaced_store(profile,monkeypatch):
    from penpal.store import db as store
    _,db,_,_,_=profile
    # Actual synthetic v45 backup from explicit v1 preparation.
    backup=next(db.parent.glob("*.v45-*.bak"))
    replacement=db.parent/"replacement.sqlite"
    replacement.write_bytes(backup.read_bytes())
    old=store._connect;calls=[]
    close()
    def race(path):
        os.replace(replacement,path)
        return old(path)
    def should_not_read(_):
        calls.append(1);raise AssertionError("replacement schema must not be probed")
    monkeypatch.setattr(store,"_connect",race)
    from penpal.store import recorded_lifecycle
    monkeypatch.setattr(recorded_lifecycle,"_actual_profile",should_not_read)
    with pytest.raises(store.DatabasePathConflict):store.bind_existing_compatible_v2(db)
    assert not calls
    with sqlite3.connect(db) as conn:assert conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]==45


def test_persisted_redaction_change_denies_stale_process_mask(profile,monkeypatch):
    cfg=profile[0]/".penpal/config.toml"
    cfg.write_text("[privacy]\nredact_emails = false\nredact_phones = true\n")
    previous=api._publication_policy_stamp()
    api.configure(mask_emails=False,mask_phones=True)
    try:
        paired(profile);anchor=handle("chosen:parent-part")
        assert direct(profile,anchor)["proof_state"]=="recorded_source_declaration"
        real=api.audit.record;calls=[]
        def tighten(*args,**kw):
            result=real(*args,**kw)
            if kw.get("tool")==api.TOOL_GET_EVENT_PREVIEW and kw.get("allowed") and not calls:
                calls.append(1);cfg.write_text("[privacy]\nredact_emails = true\nredact_phones = true\n")
            return result
        monkeypatch.setattr(api.audit,"record",tighten)
        assert direct(profile,anchor)["status"]!="ok" and calls
    finally:api.configure(mask_emails=previous[0],mask_phones=previous[1])
