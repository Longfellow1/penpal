"""Ordinary shipped adapters + v45 receipt, no native graph or external declarations.

A captured receipt proves retained material only, not installed producer identity,
source generation/native revision, author, input action or graph membership.
"""
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from contextlib import closing
import json
import sqlite3

import pytest

from penpal.mcp import tools
from penpal.mcp.auth import create_grant, check_access, revoke_token
from penpal.search.engine import scoped_evidence
from penpal.sources.plugins.ai_tools import AiToolsSource
from penpal.sources.sink import MaterialIdentity, persist_semantic_event_material_receipt
from penpal.store.db import database_authority_stamp, get_conn
from penpal.store.native_relations import RelationMaterial, material_digest
from penpal.store.provenance import ProvenanceObservation, view as provenance_view
from penpal.store.repository import set_state

pytestmark = pytest.mark.usefixtures("own_db")

TS = "2026-03-10T12:00:00Z"
MS = 1773144000000


def count(c):
    return tuple(c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("raw_events", "evidence"))


def graph_absent(c):
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'native_graph_*'").fetchone()
    for name in ("native_relation_partition", "native_relation_member", "native_relation_edge"):
        assert not c.execute(f"SELECT 1 FROM {name} LIMIT 1").fetchone()


def source_fixture(home, shape):
    records = [("user", "ordinary first"), ("assistant", "ordinary second"),
               (None, "ordinary missing role"), ("observer", "ordinary unsupported role")]
    if shape == "opencode":
        path = home / ".local/share/opencode/opencode.db"
        path.parent.mkdir(parents=True)
        with sqlite3.connect(path) as c:
            c.executescript("""
            CREATE TABLE session(id TEXT PRIMARY KEY, directory TEXT NOT NULL);
            CREATE TABLE message(id TEXT PRIMARY KEY, session_id TEXT NOT NULL, time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL, data TEXT NOT NULL);
            CREATE TABLE part(id TEXT PRIMARY KEY, message_id TEXT NOT NULL, session_id TEXT NOT NULL, time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL, data TEXT NOT NULL);
            INSERT INTO session VALUES('fixture-thread','/synthetic-fixture');
            """)
            for i, (role, body) in enumerate(records):
                message = {"time":{"created":MS+i}}
                if role is not None:message["role"] = role
                c.execute("INSERT INTO message VALUES(?,?,?,?,?)", (f"m{i}", "fixture-thread", MS+i, 1, json.dumps(message)))
                c.execute("INSERT INTO part VALUES(?,?,?,?,?,?)", (f"p{i}", f"m{i}", "fixture-thread", MS+i, 1, json.dumps({"type":"text","text":body})))
    elif shape == "pi":
        path = home / ".pi/agent/sessions/project/session.jsonl"
        path.parent.mkdir(parents=True)
        rows=[]
        for i, (role, body) in enumerate(records):
            m={"content":body}
            if role is not None:m["role"]=role
            rows.append(dict(type="message", id=f"m{i}", timestamp=TS, message=m))
        # The adapter can retain this literal actor while the packaged role
        # proof only recognizes the 'message' discriminator. Do not promote it.
        rows.append(dict(type="custom_message",id="extra",timestamp=TS,message=dict(role="user",content="ordinary unknown provenance")))
        path.write_text("".join(json.dumps(r)+"\n" for r in rows))
    elif shape == "cursor":
        path = home / ".cursor/projects/project/agent-transcripts/thread/session.jsonl"
        path.parent.mkdir(parents=True)
        rows=[]
        for role,body in records:
            r={"message":{"content":body}}
            if role is not None:r["role"]=role
            rows.append(r)
        path.write_text("".join(json.dumps(r)+"\n" for r in rows))
    else:
        raise ValueError(shape)
    return path


def ordinary_read(home, shape, *, use_cursor=True):
    adapter = AiToolsSource(use_cursor=use_cursor, env={"HOME":str(home)})
    instance = next(i for i in adapter.discover() if i.metadata["tool_id"]==shape and i.metadata["history_idx"]==0)
    since=datetime(2000,1,1,tzinfo=timezone.utc)
    until=datetime(2100,1,1,tzinfo=timezone.utc)
    return adapter,instance,list(adapter.read(instance,since,until))


@dataclass(frozen=True)
class RetainedObservationRef:
    """Test-only exact stored material ref, not a signed/native observation ID."""
    material: MaterialIdentity
    material_digest: str
    provenance_storage: str
    # Real installed producer and immutable native revision not established
    # by an ordinary capture receipt. Do NOT manufacture these from rowids.
    producer_identity: str = "unknown"
    producer_generation: str = "unknown"
    native_revision: str = "unknown"


def authorized_retained_ref(token, material, expected_ref=None, *, client="reader"):
    """Fixture-only read of exact captured material, entirely without graph.

    Uses an actual grant, independent query-only destination, scoped evidence
    and existing exact material digest; not authority over original file state.
    """
    stamp=database_authority_stamp()
    with closing(sqlite3.connect(stamp[0].resolve().as_uri()+"?mode=ro",uri=True)) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        try:
            database_authority_stamp(conn,expected=stamp)
            grant=check_access(token,client,"read",conn=conn).grant
            if grant is None:return None
            sources=list(grant.sources) if grant.sources is not None else None
            row=scoped_evidence(material.evidence_id,sources=sources,buckets=list(grant.buckets),conn=conn,preview=True)
            if row is None or row.get("oversized") or row["event_id"]!=material.event_id:return None
            canonical=RelationMaterial(**asdict(material))
            proof=material_digest(conn,canonical,row["bucket"])
            if proof is None:return None
            # This canonical storage observation can be unknown even where raw
            # actor was accepted by the capture filter. No role requirement.
            observed=provenance_view(row["provenance_observation_json"])
            ref=RetainedObservationRef(material,proof,row["provenance_observation_json"])
            if expected_ref is not None and ref!=expected_ref:return None
            database_authority_stamp(conn,expected=stamp)
            return ref,observed,row["excerpt_text"]
        finally:conn.rollback()


def capture(home,shape):
    set_state("status","running")
    adapter,instance,events=ordinary_read(home,shape)
    conn=get_conn();graph_absent(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        receipts=[persist_semantic_event_material_receipt(e,conn=conn) for e in events]
        assert all(r.status=="new_exact" and r.identity is not None for r in receipts)
        conn.commit()
    except BaseException:
        conn.rollback();raise
    adapter.commit_cursors()
    return receipts,events,instance


@pytest.mark.parametrize("shape,expected",[
    ("opencode",["unknown","unknown"]),("pi",["user","assistant","unknown"]),("cursor",["unknown","unknown"]),
])
def test_ordinary_retained_atomic_evidence_with_known_and_unknown_declared_role(tmp_path,shape,expected):
    home=tmp_path/"fixture-home";source_fixture(home,shape)
    receipts,events,instance=capture(home,shape)
    c=get_conn();graph_absent(c)
    assert count(c)==(len(expected),len(expected))
    # Distinguish role used only for ingestion filtering from authoritative
    # source-declared role observation. Never create synthetic accepted roles.
    assert [e.actor for e in events]==(["user","assistant","user"] if shape=="pi" else ["user","assistant"])
    assert [e.source_declared_role or "unknown" for e in events]==expected
    assert {e.intent for e in events}==({"ordinary first","ordinary second","ordinary unknown provenance"} if shape=="pi" else {"ordinary first","ordinary second"})
    assert all(r.identity is not None for r in receipts)
    grant=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    denied=create_grant("private-reader",buckets=["Private"],sources=["ai_tools"])
    by_text={e.intent:(e,r) for e,r in zip(events,receipts,strict=True)}
    refs=[]
    for text,(event,receipt) in by_text.items():
        identity=receipt.identity
        assert identity.external_id==event.external_id and identity.source_locator==event.source_locator
        assert identity.evidence_locator==event.evidence_locator and identity.evidence_line==event.evidence_line
        assert c.execute("SELECT locator FROM sources WHERE id=?",(identity.source_id,)).fetchone()[0]==event.source_locator
        captured=authorized_retained_ref(grant,identity)
        assert captured is not None
        ref,proof,body=captured;refs.append(ref)
        assert body==text
        assert ref.producer_identity==ref.producer_generation==ref.native_revision=="unknown"
        assert proof==provenance_view(ProvenanceObservation("source_record",event.source_declared_role).storage())
        assert proof["source_declared_role"]==(event.source_declared_role or "unknown")
        assert proof["author_identity"]==proof["input_action"]=="unknown"
        assert authorized_retained_ref(grant,identity,ref)==captured
        assert authorized_retained_ref(denied,identity,client="private-reader") is None
        # Ordinary public get_evidence may audit/read availability, but no graph
        # is installed or required. Exact retained text and role are visible.
        response=tools.get_evidence(grant,f"evd_{identity.evidence_id}",full=True,client="reader")
        assert response["status"] in ("ok","source_unavailable","not_resolvable")
        evidence=response["evidence"]
        assert evidence["text"]==text and evidence["provenance"]==proof
        assert evidence["projection_sha256"] and evidence["event_id"]==f"evt_{identity.event_id}"
        assert tools.get_evidence(denied,f"evd_{identity.evidence_id}",full=True,client="private-reader").get("evidence") is None
    # The ordinary cursor is not a completeness claim. Exact re-import cannot
    # provide a new receipt identity for an existing material row.
    adapter,again_instance,replayed=ordinary_read(home,shape,use_cursor=False)
    assert again_instance.locator==instance.locator and len(replayed)==len(events)
    c.execute("BEGIN IMMEDIATE")
    try:
        replay_receipts=[persist_semantic_event_material_receipt(e,conn=c) for e in replayed]
        assert all(r.status=="existing_exact" and r.identity is None for r in replay_receipts)
        c.commit()
    except BaseException:c.rollback();raise
    assert count(c)==(len(expected),len(expected))
    graph_absent(c)
    for ref in refs:assert authorized_retained_ref(grant,ref.material,ref) is not None


@pytest.mark.parametrize("shape",["opencode","pi","cursor"])
def test_removed_original_is_still_retained_only_not_producer_authority(tmp_path,shape):
    home=tmp_path/"fixture-home";path=source_fixture(home,shape)
    receipts,_,_=capture(home,shape)
    identity=receipts[0].identity
    grant=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    before=authorized_retained_ref(grant,identity);assert before
    path.unlink()
    after=authorized_retained_ref(grant,identity,before[0])
    # Retained identity remains exact, but doesn't attest original state.
    assert before==after and after[0].producer_generation=="unknown"
    ev=tools.get_evidence(grant,f"evd_{identity.evidence_id}",full=True,client="reader")
    assert ev["status"] in ("source_unavailable","not_resolvable")
    assert ev["evidence"]["text"]==before[2]
    assert revoke_token(grant)==1
    assert authorized_retained_ref(grant,identity,before[0]) is None
    graph_absent(get_conn())


def test_rolled_back_new_receipt_cannot_be_resolved_as_retained_material(tmp_path):
    home=tmp_path/"fixture-home";source_fixture(home,"pi")
    _,_,events=ordinary_read(home,"pi")
    c=get_conn();grant=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    c.execute("BEGIN IMMEDIATE")
    receipt=persist_semantic_event_material_receipt(events[0],conn=c)
    assert receipt.status=="new_exact" and receipt.identity is not None
    c.rollback()
    assert count(c)==(0,0)
    assert authorized_retained_ref(grant,receipt.identity) is None
    graph_absent(c)


@pytest.mark.parametrize("shape",["opencode","pi","cursor"])
def test_changed_source_material_cannot_supply_new_exact_receipt_for_old_identity(tmp_path,shape):
    home=tmp_path/"fixture-home";path=source_fixture(home,shape)
    receipts,_,_=capture(home,shape)
    first=receipts[0].identity
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    before=authorized_retained_ref(token,first);assert before is not None
    if shape=="opencode":
        with sqlite3.connect(path) as w:w.execute("UPDATE part SET data=json_set(data,'$.text','ordinary revised first') WHERE id='p0'")
    else:
        path.write_text(path.read_text().replace("ordinary first","ordinary revised first",1))
    _,_,events=ordinary_read(home,shape,use_cursor=False)
    changed=next(e for e in events if e.intent=="ordinary revised first")
    assert changed.external_id==first.external_id
    c=get_conn();old_count=count(c)
    c.execute("BEGIN IMMEDIATE")
    result=persist_semantic_event_material_receipt(changed,conn=c)
    assert result.status=="mismatch" and result.identity is None
    c.commit()
    assert count(c)==old_count
    # Do not pretend an exact stored ref proves a live native revision.
    assert authorized_retained_ref(token,first,before[0])==before
    assert before[0].native_revision=="unknown"
    graph_absent(c)
