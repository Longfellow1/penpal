"""Current-source exact paired historical evidence, invented ordinary v45 data."""
import hashlib
import json
import sqlite3

import pytest

from penpal.mcp.auth import create_grant,revoke_token
from penpal.sources import importer, recorded_corroboration as corroboration
from penpal.sources.sink import flush_named_entity_backfill
from penpal.store.db import get_conn
from test_recorded_eligibility import corpus, SCHEMA, SINCE, UNTIL  # noqa: F401


def add_message(conn,partition,mid,stamp,role,parent=None,text=None):
    data={"role":role,"time":{"created":stamp}}
    if parent:data["parentID"]=parent
    conn.execute("INSERT INTO message VALUES(?,?,?,?,?)",(mid,partition,stamp,1,json.dumps(data)))
    if text is not None:
        conn.execute("INSERT INTO part VALUES(?,?,?,?,?,?)",(mid+"-part",mid,partition,stamp,1,json.dumps({"type":"text","text":text})))


@pytest.fixture
def pair(corpus):  # noqa: F811
    # Corpus fixture creates and verifies a new outside-real-home pytest tmp.
    home,path,mid,cid=corpus
    with sqlite3.connect(path) as c:
        c.execute("INSERT INTO session VALUES('A:B','/invented/pair')")
        add_message(c,"A:B","a",1770000000010,"user",text="Invented question")
        c.execute("INSERT INTO part VALUES('sibling','a','A:B',1770000000010,1,?)",
                  (json.dumps({"type":"text","text":"Invented sibling material"}),))
        add_message(c,"A:B","b",1770000000011,"assistant","a","Invented answer")
        add_message(c,"A:B","other",1770000000012,"user",text="Invented independent material")
        add_message(c,"A:B","secret",1770000000013,"user",text="Invented hidden material")
    result=importer.import_source("ai_tools",since=SINCE,until=UNTIL)
    assert result.status=="done" and result.events==5
    flush_named_entity_backfill()
    c=get_conn()
    handles={r[0]:r[1] for r in c.execute("""SELECT e.external_id,v.id FROM raw_events e JOIN evidence v
      ON e.id=v.event_id WHERE e.external_id LIKE 'A:B:%'""")}
    assert len(handles)==5
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    return home,path,cid,handles,token


def run(pair,keys=("a-part","b-part"),native=None,partition="A:B",eids=None):
    home,_,cid,handles,token=pair
    return corroboration.corroborate_pair(home,eids or tuple(handles["A:B:"+k] for k in keys),cid,
                    SCHEMA,partition,native or keys,token,"reader")


def check(pair,keys=("a-part","b-part"),status="corroborated_as_of",relation="declared_child_owner"):
    _,path,*_=pair
    c=get_conn();before=tuple(c.iterdump());sha=hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
    result=run(pair,keys)
    assert result["status"]==status,result
    assert result["relation"]==relation
    assert result["capture_time_declaration"]==result["event_membership"]==result["producer_identity"]==result["producer_generation"]==result["ordinary_coverage"]=="unknown"
    assert "Invented" not in json.dumps(result) and "A:B" not in json.dumps(result) and str(path) not in json.dumps(result)
    assert tuple(c.iterdump())==before
    if path.exists():assert hashlib.sha256(path.read_bytes()).hexdigest()==sha
    return result


def test_actual_old_material_direct_and_same_owner(pair):
    # Actual incremental evidence ordinals 1-5, not full-source ordering.
    c=get_conn()
    assert c.execute("""SELECT v.offset_or_line FROM evidence v JOIN raw_events r ON r.id=v.event_id
                        WHERE r.external_id='A:B:a-part'""").fetchone()[0] in (1,2)
    assert check(pair)["observed_at"]
    assert check(pair,("b-part","a-part"),relation="declared_parent_owner")["observed_at"]
    assert check(pair,("a-part","sibling"),relation="same_observed_owner")["observed_at"]
    check(pair,("a-part","other-part"),status="unknown",relation=None)


def test_large_unrelated_hidden_body_same_partition_no_scan(pair,monkeypatch):
    _,path,*_=pair
    # Only invented fixture material is hidden. Huge malformed current source
    # payload of that unrelated row must never be inspected by the pair path.
    c=get_conn()
    c.execute("UPDATE raw_events SET bucket='Private' WHERE external_id='A:B:secret-part'");c.commit()
    with sqlite3.connect(path) as src:
        src.execute("UPDATE part SET data=? WHERE id='secret-part'",("x"*1_000_000,))
        for i in range(1024):
            add_message(src,"A:B",f"unrelated-{i}",1770000000020+i,"user",text=f"Invented extra {i}")
    real=sqlite3.connect
    traced=[]
    class Trace(sqlite3.Connection):
        def execute(self,sql,params=(),/):
            result=super().execute(sql,params)
            if sql.startswith("EXPLAIN QUERY PLAN"):
                traced.append((sql,result.fetchall()))
                return super().execute(sql,params)
            return result
    def connect(*args,**kwargs):
        if args and str(path) in str(args[0]):
            conn=real(*args,**kwargs,factory=Trace);conn.set_trace_callback(lambda q:traced.append((q,None)));return conn
        return real(*args,**kwargs)
    monkeypatch.setattr(sqlite3,"connect",connect)
    assert check(pair)["observed_at"]
    native=[q for q,p in traced if p is None and q.startswith("SELECT ") and
            (any(f'FROM "{t}"' in q for t in ("session","message","part")) or "FROM part p" in q)]
    assert len(native)==11 and all("WHERE" in q for q in native)
    assert not any("secret" in q or "unrelated-" in q for q,_ in traced)
    plans=[p for _,p in traced if p is not None]
    details=[r[3] for p in plans for r in p]
    assert len(plans)==11 and all(any("SEARCH" in r[3] for r in p) for p in plans)
    # Structural duplicate-key validation may scan json_each of the already
    # point-selected bounded JSON value; it must never scan a native table.
    assert all("SEARCH" in text or "CORRELATED SCALAR SUBQUERY" in text or "SCAN json_each VIRTUAL TABLE" in text
               for text in details),details


def test_colon_and_wrong_selector_denied_before_source(pair,monkeypatch):
    def forbidden(*args,**kwargs):pytest.fail("unmatched retained selectors must not open source")
    monkeypatch.setattr(corroboration,"_read_source_pair",forbidden)
    # A:B / a-part versus A / B:a-part regenerates same external_id.
    assert run(pair,native=("B:a-part","B:b-part"),partition="A")["status"]=="unknown"
    assert run(pair,native=("secret-part","b-part"))["status"]=="unknown"


def test_hidden_missing_same_result_before_source(pair,monkeypatch):
    c=get_conn()
    c.execute("UPDATE raw_events SET bucket='Private' WHERE external_id='A:B:b-part'");c.commit()
    def forbidden(*args,**kwargs):pytest.fail("hidden/missing evidence must not open source")
    monkeypatch.setattr(corroboration,"_read_source_pair",forbidden)
    assert run(pair)==run(pair,eids=(pair[3]["A:B:a-part"],999999))
    assert run(pair)["status"]=="unknown"


def test_current_relation_changed_is_not_capture_time_claim(pair):
    _,path,*_=pair
    with sqlite3.connect(path) as src:
        # Existing v45 material did not capture parent edge. Current distinct
        # structural declaration may only corroborate this new as-of relation.
        src.execute("UPDATE message SET data=json_set(data,'$.parentID','other') WHERE id='b'")
    check(pair,status="unknown",relation=None)
    assert check(pair,("other-part","b-part"),relation="declared_child_owner")["capture_time_declaration"]=="unknown"


def test_mutated_content_and_missing_source_abstain(pair):
    _,path,*_=pair
    with sqlite3.connect(path) as src:
        src.execute("UPDATE part SET data=json_set(data,'$.text','Invented changed') WHERE id='b-part'")
    check(pair,status="unknown",relation=None)
    moved=path.with_name("invented-moved.db")
    path.rename(moved)
    check(pair,status="unknown",relation=None)


def test_current_grant_revoked_after_source_snapshot(pair,monkeypatch):
    actual=corroboration._read_source_pair
    def change(*args):
        result=actual(*args)
        assert revoke_token(pair[-1])==1
        return result
    monkeypatch.setattr(corroboration,"_read_source_pair",change)
    assert run(pair)["status"]=="unknown"


def test_catalog_disable_after_source_snapshot(pair,monkeypatch):
    actual=corroboration._read_source_pair
    def change(*args):
        result=actual(*args)
        marker=pair[0]/".penpal/catalog/opencode.disabled"
        assert marker.is_relative_to(pair[0])
        marker.parent.mkdir(parents=True,exist_ok=True);marker.write_text("")
        return result
    monkeypatch.setattr(corroboration,"_read_source_pair",change)
    assert run(pair)["status"]=="unknown"


def test_ambiguous_retained_metadata_before_native_seek(pair,monkeypatch):
    c=get_conn()
    # Duplicate stored selector key cannot constrain an original read.
    row=c.execute("SELECT id,metadata_json FROM raw_events WHERE external_id='A:B:a-part'").fetchone()
    duplicate='{"conversation_id":"A",'+row["metadata_json"][1:]
    c.execute("UPDATE raw_events SET metadata_json=? WHERE id=?",(duplicate,row["id"]));c.commit()
    def forbidden(*args,**kwargs):pytest.fail("ambiguous retained metadata must not open source")
    monkeypatch.setattr(corroboration,"_read_source_pair",forbidden)
    assert run(pair)["status"]=="unknown"


def test_hidden_pair_never_resolves_cursor(pair,monkeypatch):
    c=get_conn()
    c.execute("UPDATE raw_events SET bucket='Private' WHERE external_id='A:B:b-part'");c.commit()
    def forbidden(*args,**kwargs):pytest.fail("cursor/descriptor resolved before both retained scopes")
    monkeypatch.setattr(corroboration,"_resolve_cursor",forbidden)
    assert run(pair)["status"]=="unknown"


def test_wrong_evidence_locator_prevents_source_read(pair,monkeypatch):
    _,path,_,handles,_=pair
    c=get_conn()
    c.execute("UPDATE evidence SET locator=? WHERE id=?",
              (str(path.with_name("invented-other.db")),handles["A:B:b-part"]));c.commit()
    def forbidden(*args,**kwargs):pytest.fail("different retained locator must not open source")
    monkeypatch.setattr(corroboration,"_read_source_pair",forbidden)
    assert run(pair)["status"]=="unknown"


def test_current_source_stamp_changes_before_publish(pair,monkeypatch):
    actual=corroboration._read_source_pair
    def change(*args):
        result=actual(*args)
        with sqlite3.connect(pair[1]) as source:
            source.execute("UPDATE part SET data=json_set(data,'$.text','Invented fresh edit') WHERE id='a-part'")
        return result
    monkeypatch.setattr(corroboration,"_read_source_pair",change)
    assert run(pair)["status"]=="unknown"


def test_oversized_selected_point_abstains_before_projection(pair,monkeypatch):
    with sqlite3.connect(pair[1]) as src:
        # Exact first selector has oversized native scalar. No JSON parse.
        src.execute("UPDATE part SET data=? WHERE id='a-part'",("x"*65537,))
    def forbidden(*args,**kwargs):pytest.fail("oversized selected source row must not parse projection")
    monkeypatch.setattr(corroboration,"_parse_projection",forbidden)
    check(pair,status="unknown",relation=None)


def test_current_unsupported_role_abstains(pair):
    with sqlite3.connect(pair[1]) as src:
        src.execute("UPDATE message SET data=json_set(data,'$.role','invented-unknown') WHERE id='b'")
    check(pair,status="unknown",relation=None)


def test_excessive_selected_schema_index_metadata_abstains(pair):
    with sqlite3.connect(pair[1]) as source:
        for i in range(65):
            source.execute(f"CREATE INDEX invented_extra_index_{i} ON part(time_created)")
    check(pair,status="unknown",relation=None)


def test_inconsistent_selected_owner_role_parent_abstains_without_third_read(pair):
    with sqlite3.connect(pair[1]) as src:
        # Current packaged role contract forbids a user owner declaring parent.
        src.execute("UPDATE message SET data=json_set(data,'$.parentID','other') WHERE id='a'")
    check(pair,status="unknown",relation=None)
