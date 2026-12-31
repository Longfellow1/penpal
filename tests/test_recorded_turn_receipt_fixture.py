"""M5.8 ordinary normalization + real owned graph transaction; proof-only.

Captured receipt is fixture-host-owned and survives only within the test.
No production activation, durable native authority, migration or reader route.
"""
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import sqlite3

import pytest

from penpal.capture.capture_control import set_source_enabled
from penpal.config import Config
from penpal.mcp import tools
from penpal.mcp.native_graph_reader_fixture import read_fixture_event
from penpal.mcp.auth import check_access, create_grant, revoke_token
from penpal.search.native_graph_projection import anchor_view, project
from penpal.sources import native_graph_capture as atomic
from penpal.sources.cleaning.config import load_cleaning_config
from penpal.sources.cleaning.dedup import dedup_events
from penpal.sources.importer import import_source
from penpal.sources.plugins.ai_tools import AiToolsSource
from penpal.sources.recipes import native_sql_graph_capture as host
from penpal.sources.recipes.native_sql_graph_capture import GraphFixtureRequest
from penpal.sources.registry import accept_event
from penpal.sources.sink import flush_named_entity_backfill, _comparable_metadata, persist_semantic_event
from penpal.store.db import database_authority_stamp, get_conn, init_db, close
from penpal.store.native_graph_read_types import FixtureReadOracle, MaterialStamp, SourceReadProof, VisibilityWitness
from penpal.store.native_graph_v46 import _header
from penpal.store.native_relations import _current_material
from penpal.store.repository import set_state, purge_raw_events
from penpal.store.sync_repo import save_cursor
from test_native_graph_source_recovery import setup, state
from test_native_sql_fixture_host import database, PIN  # noqa: F401

pytestmark = pytest.mark.usefixtures("own_db")

SINCE=datetime(2000,1,1,tzinfo=timezone.utc)
UNTIL=datetime(2100,1,1,tzinfo=timezone.utc)


@dataclass(frozen=True)
class CapturedReceipt:
    """In-memory fixture copy of writer-owned captured declarations.

    Never a live source oracle or read grant. No content bodies retained here.
    """
    authority: object
    nodes: tuple
    edges: tuple
    stamps: tuple
    revision: str
    prior_cursor: tuple | None
    cursor_scope: str
    destination: tuple


def prepare_ordinary(packet):
    """Shared ordinary accept/dedup, preserve one-to-one source material mapping.

    No override to semantic hash or native external ID. Abort graph admission
    when an ordinary projection was excluded or merged ambiguously.
    """
    cleaning=load_cleaning_config()
    deny=Config.load().privacy.url_deny_hosts
    material=[(key,replace(e,metadata=dict(e.metadata))) for key,e in packet.material]
    if not all(accept_event("ai_tools",e,cleaning,deny) for _,e in material):
        return None
    accepted=dedup_events([e for _,e in material],time_window_minutes=cleaning.dedup_time_window_minutes)
    if {id(e) for e in accepted}!={id(e) for _,e in material} or len(accepted)!=len(material):
        return None
    return replace(packet,material=tuple(material))


def receipt_capture(monkeypatch, session, *, prepared=True, fail=False):
    """Intercept actual graph host's owned transaction, return receipt after commit."""
    receipts=[]
    tentative=[]
    original_commit=host.commit_graph
    original_publish=atomic.publish

    def observe_publish(c,a,**kwargs):
        assert c.in_transaction
        revision=original_publish(c,a,**kwargs)
        stamps=[]
        for b in kwargs["bindings"]:
            m,digest=_current_material(c,b.evidence_id,a.bucket)
            assert digest==b.material_proof and m.event_id==b.event_id
            stamps.append(MaterialStamp(b.node,m.source,m.source_locator,m.external_id,m.evidence_locator,
                                        m.evidence_line,m.content_hash,m.evidence_hash,a.bucket))
        tentative.append((a,tuple(kwargs["nodes"]),tuple(kwargs["edges"]),tuple(stamps),revision))
        if fail:
            raise sqlite3.OperationalError("invented transaction failure")
        return revision

    def capture(packet,revalidate,*,invalidate):
        assert packet.material_identity=="legacy" and packet.cursor_scope=="partition_only"
        qualified=prepare_ordinary(packet) if prepared else packet
        if qualified is None:
            return atomic.CaptureOutcome("unknown","ordinary_projection_excluded")
        outcome=original_commit(qualified,revalidate,invalidate=invalidate)
        if outcome.status=="committed":
            assert tentative
            receipts.append(CapturedReceipt(*tentative[-1],packet.ticket.prior_cursor,packet.cursor_scope,
                                            packet.ticket.destination))
        return outcome

    with monkeypatch.context() as patch:
        patch.setattr(host,"commit_graph",capture)
        patch.setattr(atomic,"publish",observe_publish)
        outcome=session.capture()
    return outcome, receipts


def ordinary_payload(c):
    rows=c.execute("""SELECT r.external_id,r.source,r.content_text,r.content_hash,r.metadata_json,
                        r.provenance_observation_json,r.speaker,r.kind,r.ts_start,r.bucket,
                        s.locator,e.locator,e.offset_or_line,e.content_hash
                        FROM raw_events r JOIN sources s ON s.id=r.source_id JOIN evidence e ON e.event_id=r.id
                        ORDER BY r.external_id""").fetchall()
    return [(*tuple(r)[:4],_comparable_metadata(r[4]),*tuple(r)[5:]) for r in rows]


def make_pair(path):
    """Add a second response part and unrelated same-session request."""
    with sqlite3.connect(path) as w:
        w.execute("UPDATE part SET data=? WHERE id='p1'",(json.dumps(
            {"type":"text","text":"Invented release-block question."}),))
        w.execute("UPDATE part SET data=? WHERE id='p2'",(json.dumps(
            {"type":"text","text":"Invented migration receipt remains pending."}),))
        w.execute("INSERT INTO part VALUES('p4','m2','ses',1770000000002,1,?)",(json.dumps(
            {"type":"text","text":"另一个留存证据。"*240}),))
        w.execute("INSERT INTO message VALUES('other','ses',1770000000003,1,?)",(json.dumps(
            {"role":"user","time":{"created":1770000000003}}),))
        w.execute("INSERT INTO part VALUES('unrelated','other','ses',1770000000003,1,?)",(json.dumps(
            {"type":"text","text":"Invented unrelated branch."}),))


def selected_adapter(home):
    adapter=AiToolsSource(use_cursor=True,env={"HOME":str(home)})
    instance=next(i for i in adapter.discover() if i.metadata["tool_id"]=="opencode" and i.metadata["history_idx"]==0)
    return adapter,instance


def normal_baseline(home, dest, tmp_path, monkeypatch, *, expected=4):
    """Actual ordinary importer on exact selected source instance only."""
    from penpal.sources import importer
    baseline=tmp_path/"ordinary.db"
    close();init_db(baseline)
    try:
        set_state("status","running");set_state("sources_onboarded",'{"via":"fixture"}')
        adapter,instance=selected_adapter(home)
        with monkeypatch.context() as patch:
            patch.setattr(adapter,"discover",lambda:[instance])
            patch.setattr(importer,"get_source",lambda name:adapter if name=="ai_tools" else None)
            result=import_source("ai_tools",since=SINCE,until=UNTIL)
            assert result.status=="done" and result.events==expected
        flush_named_entity_backfill()
        return ordinary_payload(get_conn())
    finally:
        close();init_db(dest)


def session_for(home, generation):
    adapter,instance=selected_adapter(home)
    session=adapter.open_native_graph_fixture(instance,GraphFixtureRequest(
        "opencode-v1-message-part",PIN,"ses",lambda:generation[0],cursor_scope="partition_only"))
    assert session is not None
    return session


def handle(c, external_id):
    return c.execute("SELECT e.id FROM evidence e JOIN raw_events r ON e.event_id=r.id WHERE r.external_id=?",
                     (external_id,)).fetchone()[0]


def recorded_proof(c,grant,receipt,generation,*,hide_structure=False):
    a=receipt.authority
    if receipt.destination!=database_authority_stamp(c) or generation[0]!=a.generation:
        return None
    # Independent fixture authority for structural witnesses, not inferred
    # from visible anchor or shared source bucket.
    visible=VisibilityWitness(grant.id,a.scope.key,a.generation,
        frozenset(n.key for n in receipt.nodes if n.projection is None) if not hide_structure else frozenset(),
        frozenset((e.child,e.parent,e.kind) for e in receipt.edges) if not hide_structure else frozenset())
    rev=_header(c,a.scope)
    if rev is None or rev[9]!=receipt.revision:
        return None
    return SourceReadProof(a,receipt.nodes,receipt.edges,receipt.stamps,visible)


class RecordedFixtureOracle(FixtureReadOracle):
    def __init__(self,receipt,generation):
        self.receipt=receipt
        self.generation=generation

    def __call__(self,c,grant):
        return recorded_proof(c,grant,self.receipt,self.generation)


def captured_read(receipt, token, eid, generation, *, hide_structure=False):
    """Read saved fixture observation, not original; scoped authorization on all proof members."""
    c=get_conn()
    c.execute("BEGIN")
    try:
        grant=check_access(token,"reader","read",conn=c).grant
        if grant is None:
            return {"status":"not_found"}
        sources=list(grant.sources) if grant.sources is not None else None
        buckets=list(grant.buckets)
        base=anchor_view(c,eid,sources,buckets)
        if not base.units:return {"status":"not_found"}
        proof=recorded_proof(c,grant,receipt,generation,hide_structure=hide_structure)
        view=project(c,eid,sources,buckets,grant.id,proof) if proof is not None else base
        # Actual projection supplies visible units only. Bound wire bytes,
        # never clip citation handles or fabricate completeness.
        result={"status":"ok","capture_state":"retained","source_current_state":"unknown",
                "event_membership":"unknown","author":"unknown","outcome":"unknown",
                "truncated":view.more_visible,"evidence":[]}
        for unit in view.units:
            item={"evidence_id":f"evd_{unit.evidence_id}","witness":unit.witness,
                  "text":tools._redact_text(unit.text)[:500]}
            if len(unit.text)>500:result["truncated"]=True
            result["evidence"].append(item)
            if len(json.dumps(result,ensure_ascii=False).encode())>6000:
                item["text"]="";result["truncated"]=True
                if len(json.dumps(result,ensure_ascii=False).encode())>6000:
                    result["evidence"].pop();break
        return result
    finally:
        c.rollback()


def ids(result):
    return {r["evidence_id"]:r["witness"] for r in result["evidence"]}


def qualify(fixture_data,tmp_path,monkeypatch,*,prepared=True,fail=False):
    home,path,_=fixture_data
    make_pair(path)
    dest=database_authority_stamp()[0]
    baseline=normal_baseline(home,dest,tmp_path,monkeypatch)
    c=setup();generation=["external-invented-generation"]
    s=session_for(home,generation)
    save_cursor(s.authority.cursor_source_id,{"watermark":42})
    before=state(c)
    outcome,receipts=receipt_capture(monkeypatch,s,prepared=prepared,fail=fail)
    return c,path,s,generation,baseline,before,outcome,receipts


def test_actual_ordinary_projection_receipt_atomic_turn_and_cursor(database,tmp_path,monkeypatch):  # noqa: F811
    c,path,s,generation,baseline,before,outcome,receipts=qualify(database,tmp_path,monkeypatch)
    assert outcome.status=="committed" and len(receipts)==1
    receipt=receipts[0]
    assert ordinary_payload(c)==baseline
    assert state(c)["sync_cursors"]==before["sync_cursors"]
    assert receipt.cursor_scope=="partition_only" and receipt.prior_cursor is not None
    assert len(receipt.stamps)==4  # no fake evidence for structural owners or tool part
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    answer=handle(c,"ses:p2")
    result=captured_read(receipt,token,answer,generation)
    assert ids(result)=={f"evd_{answer}":"anchor",f"evd_{handle(c,'ses:p4')}":"same_native_owner",
                         f"evd_{handle(c,'ses:p1')}":"declared_direct_parent"}
    assert f"evd_{handle(c,'ses:unrelated')}" not in ids(result)
    assert len(json.dumps(result,ensure_ascii=False).encode())<=6000
    assert len(result["evidence"])<=8 and result["truncated"]
    assert all(result[k]=="unknown" for k in ("event_membership","author","outcome","source_current_state"))
    hidden=captured_read(receipt,token,answer,generation,hide_structure=True)
    assert ids(hidden)=={f"evd_{answer}":"anchor"}
    # Actual source removed; committed capture proof doesn't need a live file.
    path.unlink()
    assert captured_read(receipt,token,answer,generation)==result


def test_unprepared_graph_projection_differs_from_actual_ordinary_writer(database,tmp_path,monkeypatch):  # noqa: F811
    c,_,_,_,baseline,_,outcome,receipts=qualify(database,tmp_path,monkeypatch,prepared=False)
    assert outcome.status=="committed" and receipts
    captured=ordinary_payload(c)
    assert [(r[0],r[2]) for r in captured]==[(r[0],r[2]) for r in baseline]
    assert [r[3] for r in captured]!=[r[3] for r in baseline]
    assert all("dedup_count" not in r[4] for r in captured)
    assert all(r[4]["dedup_count"]==1 for r in baseline)


def test_owned_rollback_no_receipt_graph_material_or_cursor(database,tmp_path,monkeypatch):  # noqa: F811
    c,_,_,_,_,before,outcome,receipts=qualify(database,tmp_path,monkeypatch,fail=True)
    assert outcome.status=="unknown" and receipts==[] and state(c)==before


def test_visibility_forget_restore_and_lifetime(database,tmp_path,monkeypatch):  # noqa: F811
    c,_,s,generation,_,_,outcome,receipts=qualify(database,tmp_path,monkeypatch)
    assert outcome.status=="committed"
    receipt=receipts[0];answer=handle(c,"ses:p2")
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    baseline=captured_read(receipt,token,answer,generation)
    # Add unrelated ordinary material outside granted bucket; no hidden hint/count.
    adapter,instance=selected_adapter(database[0])
    event=next(iter(adapter.read(instance,SINCE,UNTIL)))
    hidden=replace(event,external_id="unrelated-private-test",intent="Invented unrelated private record.")
    hid=persist_semantic_event(hidden,async_named_entities=False)
    c.execute("UPDATE raw_events SET bucket='Private' WHERE id=?",(hid,));c.commit()
    assert captured_read(receipt,token,answer,generation)==baseline
    generation[0]="rotated-fixture-generation"
    assert len(captured_read(receipt,token,answer,generation)["evidence"])==1
    generation[0]=receipt.authority.generation  # fixture reset only, not supported production restore
    source=s.authority.source_id
    row=tuple(c.execute("SELECT id,type,locator,created_at,enabled FROM sources WHERE id=?",(source,)).fetchone())
    c.execute("DELETE FROM sources WHERE id=?",(source,))
    c.execute("INSERT INTO sources(id,type,locator,created_at,enabled) VALUES(?,?,?,?,?)",row);c.commit()
    assert len(captured_read(receipt,token,answer,generation)["evidence"])==1
    assert revoke_token(token)==1
    assert captured_read(receipt,token,answer,generation)=={"status":"not_found"}


def test_forget_rebucket_and_disable_retract_graph(database,tmp_path,monkeypatch):  # noqa: F811
    c,_,_,generation,_,_,outcome,receipts=qualify(database,tmp_path,monkeypatch)
    assert outcome.status=="committed"
    receipt=receipts[0];answer=handle(c,"ses:p2");parent=handle(c,"ses:p1")
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    c.execute("UPDATE raw_events SET bucket='Private' WHERE id=(SELECT event_id FROM evidence WHERE id=?)",(parent,));c.commit()
    assert len(captured_read(receipt,token,answer,generation)["evidence"])==1
    set_source_enabled("ai_tools",False)
    purge_raw_events(source="ai_tools")
    assert captured_read(receipt,token,answer,generation)=={"status":"not_found"}


def test_filtered_material_cannot_publish_complete_graph(database,monkeypatch):  # noqa: F811
    home,path,_=database
    with sqlite3.connect(path) as w:
        w.execute("UPDATE part SET data=? WHERE id='p2'",(json.dumps({"type":"text","text":"!"}),))
    c=setup();s=session_for(home,["external-invented-generation"])
    before=state(c)
    outcome,receipts=receipt_capture(monkeypatch,s)
    assert outcome.status=="unknown" and receipts==[] and state(c)==before


@pytest.mark.xfail(strict=True,reason="v46 conflates original availability with recorded structural witness lifetime")
def test_desired_historical_link_survives_public_source_availability_refresh(database,tmp_path,monkeypatch):  # noqa: F811
    c,path,_,generation,_,_,outcome,receipts=qualify(database,tmp_path,monkeypatch)
    assert outcome.status=="committed"
    receipt=receipts[0];answer=handle(c,"ses:p2")
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    historical=captured_read(receipt,token,answer,generation)
    path.unlink()
    response=tools.get_evidence(token,f"evd_{answer}",full=True,client="reader")
    assert response["status"]=="source_unavailable" and response["evidence"]["text"]
    # Desired product behavior is independent of original availability.
    assert captured_read(receipt,token,answer,generation)==historical


def test_exact_prepared_replay_preserves_material_graph_revision_and_global_cursor(database,tmp_path,monkeypatch):  # noqa: F811
    c,_,s,_,baseline,_,outcome,receipts=qualify(database,tmp_path,monkeypatch)
    assert outcome.status=="committed" and receipts
    old=state(c)
    repeat,again=receipt_capture(monkeypatch,s)
    assert repeat.status=="committed" and again
    assert ordinary_payload(c)==baseline
    for t in ("raw_events","evidence","native_graph_node","native_graph_edge","native_graph_binding","sync_cursors"):
        assert state(c)[t]==old[t]
    assert receipts[0].revision==again[0].revision
    # Existing graph attempt/iteration can rotate on exact replay; this is not
    # an immutable historical ledger, only material/declaration parity.


@pytest.mark.xfail(strict=True,reason="same-file DB restore without external generation rotation resurrects fixture authority")
def test_desired_restore_cannot_resurrect_historical_graph_without_generation(database,tmp_path,monkeypatch):  # noqa: F811
    c,_,_,generation,_,_,outcome,receipts=qualify(database,tmp_path,monkeypatch)
    assert outcome.status=="committed"
    receipt=receipts[0];answer=handle(c,"ses:p2")
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    historical=captured_read(receipt,token,answer,generation)
    assert len(historical["evidence"])==3
    backup=tmp_path/"synthetic-backup.db"
    with sqlite3.connect(backup) as copy:
        c.backup(copy)
    purge_raw_events(source="ai_tools")
    assert captured_read(receipt,token,answer,generation)=={"status":"not_found"}
    # Ordinary SQLite backup restore into the same disposable destination file.
    with sqlite3.connect(backup) as copy:
        copy.backup(c)
    assert len(captured_read(receipt,token,answer,["rotated-invented-generation"])["evidence"])==1
    assert len(captured_read(receipt,token,answer,generation)["evidence"])==1


@pytest.mark.xfail(strict=True,reason="productive re-adoption fence #259 not present on current #264 base")
def test_desired_changed_lifetime_cannot_reopen_same_location_automatically(database,tmp_path,monkeypatch):  # noqa: F811
    c,path,s,generation,_,_,outcome,receipts=qualify(database,tmp_path,monkeypatch)
    assert outcome.status=="committed"
    source=s.authority.source_id
    row=tuple(c.execute("SELECT id,type,locator,created_at,enabled FROM sources WHERE id=?",(source,)).fetchone())
    c.execute("DELETE FROM sources WHERE id=?",(source,))
    c.execute("INSERT INTO sources(id,type,locator,created_at,enabled) VALUES(?,?,?,?,?)",row);c.commit()
    with sqlite3.connect(path) as w:
        w.execute("DELETE FROM part")
        w.execute("DELETE FROM message")
        w.execute("DELETE FROM session")
        w.execute("INSERT INTO session VALUES('new','/fixture')")
        w.execute("INSERT INTO message VALUES('new-m','new',1770000000009,1,?)",
                  (json.dumps({"role":"user","time":{"created":1770000000009}}),))
        w.execute("INSERT INTO part VALUES('new-p','new-m','new',1770000000009,1,?)",
                  (json.dumps({"type":"text","text":"Invented new source incarnation."}),))
    adapter,instance=selected_adapter(database[0])
    # A new valid descriptor at the same path is not explicit owner re-adoption.
    assert adapter.open_native_graph_fixture(instance,GraphFixtureRequest(
        "opencode-v1-message-part",PIN,"new",lambda:generation[0],cursor_scope="partition_only")) is None


def test_actual_fanout_and_utf8_budget(database,tmp_path,monkeypatch):  # noqa: F811
    home,path,_=database
    make_pair(path)
    with sqlite3.connect(path) as w:
        for i in range(10):
            w.execute("INSERT INTO part VALUES(?, 'm2','ses',1770000000002,1,?)",
                      (f"extra-{i}",json.dumps({"type":"text","text":f"记录{i}："+("多字节材料。"*170)})))
    dest=database_authority_stamp()[0]
    baseline=normal_baseline(home,dest,tmp_path,monkeypatch,expected=14)
    c=setup();generation=["external-invented-generation"];s=session_for(home,generation)
    outcome,receipts=receipt_capture(monkeypatch,s)
    assert outcome.status=="committed" and ordinary_payload(c)==baseline
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    result=captured_read(receipts[0],token,handle(c,"ses:p2"),generation)
    assert len(result["evidence"])==8 and result["truncated"]
    assert any(not x["text"] for x in result["evidence"])  # byte cap actually engaged
    assert len(json.dumps(result,ensure_ascii=False).encode())<=6000


def test_recorded_fixture_oracle_reuses_publication_recheck_without_original(database,tmp_path,monkeypatch):  # noqa: F811
    c,path,_,generation,_,_,outcome,receipts=qualify(database,tmp_path,monkeypatch)
    assert outcome.status=="committed"
    receipt=receipts[0];answer=handle(c,"ses:p2")
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    oracle=RecordedFixtureOracle(receipt,generation)
    path.unlink()
    initial=read_fixture_event(token,f"evd_{answer}",client="reader",oracle=oracle)
    assert len(initial["evidence"])==3
    redactor=tools._redact_text
    changed=False
    def redact_then_revoke(text):
        nonlocal changed
        value=redactor(text)
        if not changed:
            changed=True
            assert revoke_token(token)==1
        return value
    monkeypatch.setattr(tools,"_redact_text",redact_then_revoke)
    denied=read_fixture_event(token,f"evd_{answer}",client="reader",oracle=oracle)
    assert changed and denied==tools.permission_denied()
