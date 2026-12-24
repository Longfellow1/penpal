"""Isolated actual reader + normalization + receipt + dormant relation schema proof."""
import json,os,sqlite3,subprocess,sys
from pathlib import Path
import pytest
from penpal.sources.recipes import catalog
from penpal.sources.recipes.native_reader import NativeSnapshotReader,NativeSourceScope,NativeSnapshotUnknown
from penpal.sources.native_relation_ingest import persist_native_parent_snapshot
from penpal.sources.sink import persist_semantic_event
from penpal.store.db import get_conn
from penpal.store.sync_repo import ensure_source
from penpal.store.native_relations import invalidate_relation_evidence
from test_native_witness import PI
pytestmark=pytest.mark.usefixtures('own_db')

@pytest.fixture
def bundle(tmp_path,monkeypatch):
    packaged=tmp_path/'packaged';packaged.mkdir();(packaged/'pi_fixture.toml').write_text(PI.replace('created_at="timestamp"','created_at="timestamp",message_id="id"'))
    monkeypatch.setattr(catalog,'get_default_catalog_dir',lambda:packaged)
    tool=catalog.load_catalog()[0];assert catalog.has_bundled_relation_schema(tool,tool.history[0])
    root=tmp_path/'native';root.mkdir();c=get_conn();assert counts(c)[-3:]==(0,0,0)
    return tool,root

def make(root,rows=None):
    p=root/'session.jsonl';data=[{'type':'session','id':'s1'}]+(rows if rows is not None else [msg('a',None),msg('b','a'),msg('c','b')]);p.write_text(''.join(json.dumps(x)+'\n' for x in data));return p

def msg(id,parent):return {'type':'message','id':id,'parentId':parent,'timestamp':'2027-01-01T00:00:00Z','message':{'role':'user','content':'synthetic '+id}}

def counts(c):return tuple(c.execute('select count(*) from '+t).fetchone()[0] for t in ('sources','raw_events','evidence','native_relation_partition','native_relation_member','native_relation_edge'))

def reader_for(f,tool,root,c,epoch='policy-1',bucket='Work'):
    sid=ensure_source('ai_tools',str(root.resolve()),conn=c,commit=False)
    def authority(_fd,_identity):
        row=c.execute('select id,type,locator from sources where id=?',(sid,)).fetchone()
        return NativeSourceScope(sid,'fixture-source-partition',epoch) if c.in_transaction and row and row['type']=='ai_tools' and row['locator']==str(root.resolve()) else None
    return NativeSnapshotReader(f.fileno(),tool,tool.history[0],authority=authority)


def run(bundle,path=None,*,bucket='Work',generation='restore-1',epoch='policy-1',commit=True):
    tool,root=bundle;path=path or make(root);c=get_conn();c.execute('BEGIN IMMEDIATE')
    try:
        with path.open('rb') as f,reader_for(f,tool,root,c,epoch,bucket or 'Work') as reader:
            result=persist_native_parent_snapshot(reader,path=path,root=root,conn=c,source_partition='fixture-source-partition',recovery_generation=generation,policy_epoch=epoch,sealed_bucket=bucket)
        if commit and result:c.commit()
        else:c.rollback()
        return result
    except NativeSnapshotUnknown:c.rollback();return None
    except BaseException:c.rollback();raise

def test_actual_reader_receipt_atomic_parent_edges_no_bodies(bundle):
    c=get_conn();before=counts(c);p=run(bundle);assert p and tuple(x-y for x,y in zip(counts(c),before))==(1,3,3,1,3,2)
    rows=c.execute('select child_id,parent_id,witness_id,relation_type from native_relation_edge order by child_id').fetchall()
    assert all(r[0]==r[2] and r[0]!=r[1] and r[3]=='native_parent_reference' for r in rows)
    # Derived store contains only digests/references, no captured bodies or raw native IDs.
    for table in ('native_relation_partition','native_relation_member','native_relation_edge'):
        assert 'synthetic a' not in str([tuple(r) for r in c.execute('select * from '+table)])
    assert counts(c)[-1]==2


def test_caller_rollback_removes_material_and_relations(bundle):
    c=get_conn();before=counts(c);assert run(bundle,commit=False);assert counts(c)==before


@pytest.mark.parametrize('rows',[
    [msg('a',None),msg('b','a'),msg('b','a')],
    [msg('a',None),{'type':'other','id':'b'},msg('b','a')],
    [msg('a','b'),msg('b',None)],
    [msg('a','b'),msg('b','a')],
    [msg('a',None),msg('b','c'),msg('c','a')],
    [msg('a',None),msg('b','missing')],
])
def test_ambiguous_or_unresolved_snapshot_abstains_without_material(bundle,rows):
    c=get_conn();before=counts(c);assert run(bundle,make(bundle[1],rows)) is None;assert counts(c)==before


@pytest.mark.parametrize('bucket,generation,epoch',[(None,'restore-1','policy-1'),('Private','restore-1','policy-1'),('Work','','policy-1'),('Work','restore-1','')])
def test_unsealed_or_wrong_scope_rolls_back(bundle,bucket,generation,epoch):
    c=get_conn();before=counts(c);assert run(bundle,bucket=bucket,generation=generation,epoch=epoch) is None;assert counts(c)==before


def test_existing_legacy_material_cannot_be_retroactively_bound(bundle):
    tool,root=bundle;p=make(root);c=get_conn()
    c.execute('BEGIN IMMEDIATE')
    with p.open('rb') as f,reader_for(f,tool,root,c) as reader:
        rows,_=reader.parent_materials(p,root)
    c.rollback()
    persist_semantic_event(rows['a'],async_named_entities=False)
    pre=counts(c);assert run(bundle,p) is None and counts(c)==pre


def test_reader_schema_mutation_before_commit_abstains(bundle,monkeypatch):
    tool,root=bundle;p=make(root);c=get_conn();before=counts(c)
    import penpal.sources.native_relation_ingest as ingest
    original=ingest.persist_semantic_event_material_receipt
    def tamper(*args,**kwargs):
        result=original(*args,**kwargs);tool.history[0].native_witness_rules=();return result
    monkeypatch.setattr(ingest,'persist_semantic_event_material_receipt',tamper)
    assert run(bundle,p) is None and counts(c)==before


def test_file_locator_and_descriptor_must_match(bundle):
    tool,root=bundle;p=make(root);other=root/'other.jsonl';other.write_bytes(p.read_bytes());c=get_conn();before=counts(c);c.execute('BEGIN IMMEDIATE')
    with p.open('rb') as f,reader_for(f,tool,root,c) as reader:
        assert persist_native_parent_snapshot(reader,path=other,root=root,conn=c,source_partition='fixture-source-partition',recovery_generation='r',policy_epoch='p',sealed_bucket='Work') is None
    c.rollback();assert counts(c)==before


def test_forget_hook_removes_whole_partition_atomically(bundle):
    c=get_conn();p=run(bundle);assert p;before=counts(c);row=c.execute('select event_id,evidence_id from native_relation_member limit 1').fetchone();c.execute('BEGIN IMMEDIATE');invalidate_relation_evidence(c,event_ids=(row[0],));c.execute('delete from evidence where id=?',(row[1],));c.rollback();assert counts(c)==before
    c.execute('BEGIN IMMEDIATE');invalidate_relation_evidence(c,evidence_ids=(row[1],));c.execute('delete from evidence where id=?',(row[1],));c.commit();assert counts(c)[-3:]==(0,0,0)


def links(c,anchor,*,sources=('ai_tools',),buckets=('Work',),generation='restore-1',epoch='policy-1'):
    from penpal.search.native_relations import select_native_parent_relations
    c.execute('BEGIN')
    try:return select_native_parent_relations(c,anchor,sources=list(sources),buckets=list(buckets),recovery_generation=generation,policy_epoch=epoch)
    finally:c.rollback()


def test_scoped_current_identity_and_structural_status(bundle):
    c=get_conn();assert run(bundle);child,parent=c.execute('select child_id,parent_id from native_relation_edge order by child_id limit 1').fetchone();result=links(c,child)
    assert any(x.evidence_id==parent and x.witness_evidence_id==child and x.relation_type=='native_parent_reference' and x.direction=='parent' for x in result)
    assert all(x.outcome==x.author==x.completeness=='unknown' for x in result)
    assert links(c,child,sources=('git_log',))==links(c,999999,sources=('git_log',))==()
    assert links(c,child,generation='restored')==() and links(c,child,epoch='new-policy')==()
    c.execute("UPDATE raw_events SET content_text='changed without hash update' WHERE id=(SELECT event_id FROM evidence WHERE id=?)",(parent,));c.commit()
    assert links(c,child)==() and counts(c)[-3:]==(0,0,0)


def test_rebucket_hook_and_hidden_endpoint_do_not_resurrect(bundle):
    c=get_conn();assert run(bundle);child,parent=c.execute('select child_id,parent_id from native_relation_edge order by child_id limit 1').fetchone();event=c.execute('select event_id from evidence where id=?',(parent,)).fetchone()[0]
    c.execute("UPDATE raw_events SET bucket='Private' WHERE id=?",(event,));c.commit();assert links(c,child)==() and counts(c)[-3:]==(0,0,0);assert links(c,parent)==links(c,999999)==()
    c.execute('BEGIN IMMEDIATE');invalidate_relation_evidence(c,event_ids=(event,));c.execute("UPDATE raw_events SET bucket='Work' WHERE id=?",(event,));c.commit();assert links(c,child)==() and counts(c)[-3:]==(0,0,0)


def test_source_rewrite_invalidates_whole_bounded_partition(bundle):
    from penpal.store.native_relations import invalidate_relation_file,digest
    c=get_conn();tool,root=bundle;p=make(root);assert run(bundle,p);old=counts(c);source_id,file_digest=c.execute('select source_id,file_digest from native_relation_partition').fetchone()
    assert file_digest==digest(str(p.resolve()))
    c.execute('BEGIN IMMEDIATE');invalidate_relation_file(c,source_id,file_digest);c.commit();assert counts(c)[:3]==old[:3] and counts(c)[-3:]==(0,0,0)
    # A later append cannot retroactively bind already-materialized rows in this narrow new-only slice.
    with p.open('a') as out:out.write(json.dumps(msg('d','c'))+'\n')
    before=counts(c);assert run(bundle,p) is None and counts(c)==before


def test_actual_same_inode_restore_requires_external_generation(bundle,tmp_path):
    c=get_conn();assert run(bundle);anchor=c.execute('select child_id from native_relation_edge limit 1').fetchone()[0];assert links(c,anchor)
    backup=tmp_path/'snapshot.db'
    with sqlite3.connect(backup) as dest:c.backup(dest)
    eid=c.execute('select event_id from native_relation_member limit 1').fetchone()[0];c.execute('BEGIN IMMEDIATE');invalidate_relation_evidence(c,event_ids=(eid,));c.commit();assert not links(c,anchor)
    with sqlite3.connect(backup) as source:source.backup(c)
    assert links(c,anchor)  # explicit counterexample: restored file with unrotated external generation
    assert not links(c,anchor,generation='restore-2')


def test_actual_child_crash_rolls_back_relation_and_canonical_material(bundle):
    c=get_conn();tool,root=bundle;p=make(root);before=counts(c);db=c.execute('PRAGMA database_list').fetchone()[2];packaged=Path(catalog.get_default_catalog_dir());src=Path(__file__).resolve().parents[1]
    script="""
import os,sys
from pathlib import Path
from penpal.store.db import init_db,get_conn
from penpal.store.sync_repo import ensure_source
from penpal.sources.recipes import catalog
from penpal.sources.recipes.native_reader import NativeSnapshotReader,NativeSourceScope
from penpal.sources import native_relation_ingest as ingest
init_db(Path(sys.argv[1]));c=get_conn();root=Path(sys.argv[2]);p=Path(sys.argv[3]);catalog.get_default_catalog_dir=lambda:Path(sys.argv[4]);tool=catalog.load_catalog()[0];c.execute('BEGIN IMMEDIATE');sid=ensure_source('ai_tools',str(root.resolve()),conn=c,commit=False)
def authority(fd,identity):return NativeSourceScope(sid,'fixture-source-partition','policy-1') if c.in_transaction else None
orig=ingest._store_parent_partition
def crash(*args,**kwargs):orig(*args,**kwargs);os._exit(73)
ingest._store_parent_partition=crash
with p.open('rb') as f,NativeSnapshotReader(f.fileno(),tool,tool.history[0],authority=authority) as reader:ingest.persist_native_parent_snapshot(reader,path=p,root=root,conn=c,source_partition='fixture-source-partition',recovery_generation='restore-1',policy_epoch='policy-1',sealed_bucket='Work')
raise AssertionError('expected crash')
"""
    r=subprocess.run([sys.executable,'-c',script,db,str(root),str(p),str(packaged)],env={**os.environ,'PYTHONPATH':str(src)},capture_output=True,timeout=20)
    assert r.returncode==73,r.stderr;assert counts(c)==before


def test_source_partition_identity_is_not_consumption_bucket(bundle):
    tool,root=bundle;p=make(root);c=get_conn();pre=counts(c);c.execute('BEGIN IMMEDIATE')
    with p.open('rb') as f,reader_for(f,tool,root,c) as reader:
        assert persist_native_parent_snapshot(reader,path=p,root=root,conn=c,source_partition='Work',recovery_generation='r',policy_epoch='policy-1',sealed_bucket='Work') is None
    c.rollback();assert counts(c)==pre


def test_public_bridge_has_no_arbitrary_edge_or_material_admission(bundle):
    from penpal.store import native_relations
    import inspect
    assert not hasattr(native_relations,"store_parent_partition")
    signature=inspect.signature(persist_native_parent_snapshot)
    assert not {"members","parents","edges","materials","receipt"}&set(signature.parameters)
    tool,root=bundle;p=make(root);c=get_conn()
    assert run(bundle,p);pre=counts(c)
    # Existing material did not become a new witness by passing a different
    # descriptor with otherwise legitimate native shape.
    p.write_text(''.join(json.dumps(x)+'\n' for x in [
        {"type":"session","id":"s1"},msg("a",None),msg("b","a"),msg("c","a")]))
    assert run(bundle,p) is None and counts(c)==pre
    old_edges=c.execute("select child_id,parent_id from native_relation_edge order by child_id").fetchall()
    assert len(old_edges)==2 and old_edges[1][1]==old_edges[0][0]


def test_private_storage_defense_rejects_forged_cycle(bundle):
    from penpal.store import native_relations as store
    c=get_conn();assert run(bundle);pre=counts(c)
    # This deliberately calls private code: not a public authority mechanism.
    p=c.execute("select * from native_relation_partition").fetchone()
    ids=c.execute("select evidence_id from native_relation_member order by evidence_id").fetchall()
    members={name:store._current_material(c,row[0],"Work")[0] for name,row in zip("abc",ids)}
    c.execute("BEGIN IMMEDIATE")
    with pytest.raises(ValueError,match="non-prior"):
        store._store_parent_partition(c,source_id=p["source_id"],file_digest="forged",snapshot_digest="fake",capability_digest="fake",source_partition_digest="fake",recovery_generation="restore-1",policy_epoch="policy-1",bucket="Work",members=members,parents={"a":"b","b":"a"})
    assert counts(c)==pre;c.rollback()


@pytest.mark.parametrize("mutation",[
    "DELETE FROM evidence WHERE id=:eid",
    "DELETE FROM raw_events WHERE id=:rid",
    "DELETE FROM sources WHERE id=:sid",
    "UPDATE raw_events SET bucket='Private' WHERE id=:rid",
    "UPDATE raw_events SET source_id=NULL WHERE id=:rid",
    "UPDATE raw_events SET source='git_log' WHERE id=:rid",
    "UPDATE raw_events SET external_id='new' WHERE id=:rid",
    "UPDATE raw_events SET content_hash='new' WHERE id=:rid",
    "UPDATE raw_events SET session_id='other' WHERE id=:rid",
    "UPDATE evidence SET event_id=:other WHERE id=:eid",
    "UPDATE evidence SET locator='synthetic://new' WHERE id=:eid",
    "UPDATE evidence SET offset_or_line=999 WHERE id=:eid",
    "UPDATE evidence SET available=0 WHERE id=:eid",
    "UPDATE sources SET locator='synthetic://new' WHERE id=:sid",
    "UPDATE sources SET enabled=0 WHERE id=:sid",
])
def test_migrated_direct_lifecycle_triggers_fk_off_atomic(bundle,mutation):
    c=get_conn();assert run(bundle);before=counts(c)
    c.execute("PRAGMA foreign_keys=OFF");c.execute("PRAGMA recursive_triggers=OFF")
    assert c.execute("PRAGMA foreign_keys").fetchone()[0]==c.execute("PRAGMA recursive_triggers").fetchone()[0]==0
    rid,eid=c.execute("select event_id,evidence_id from native_relation_member order by event_id limit 1").fetchone()
    other=c.execute("select event_id from native_relation_member where event_id!=? limit 1",(rid,)).fetchone()[0]
    sid=c.execute("select source_id from native_relation_partition").fetchone()[0]
    values=dict(eid=eid,rid=rid,sid=sid,other=other)
    c.execute("BEGIN IMMEDIATE");c.execute(mutation,values);assert counts(c)[-3:]==(0,0,0);c.rollback();assert counts(c)==before
    c.execute("BEGIN IMMEDIATE");c.execute(mutation,values);c.commit();assert counts(c)[-3:]==(0,0,0)


@pytest.mark.parametrize("table,id_column",[("sources","source_id"),("evidence","evidence_id")])
def test_explicit_id_replace_does_not_depend_on_recursive_delete(bundle,table,id_column):
    c=get_conn();assert run(bundle);c.execute("PRAGMA foreign_keys=OFF");c.execute("PRAGMA recursive_triggers=OFF")
    relation="native_relation_partition" if table=="sources" else "native_relation_member"
    ident=c.execute(f"select {id_column} from {relation} limit 1").fetchone()[0]
    row=c.execute(f"select * from {table} where id=?",(ident,)).fetchone()
    columns=','.join(row.keys());params=','.join('?' for _ in row)
    c.execute(f"insert or replace into {table} ({columns}) values ({params})",tuple(row));c.commit()
    assert counts(c)[-3:]==(0,0,0)


def test_noop_and_ordinary_source_revisit_preserve_proof(bundle):
    c=get_conn();assert run(bundle);before=counts(c)
    sid=c.execute("select source_id from native_relation_partition").fetchone()[0]
    assert ensure_source('ai_tools',str(bundle[1].resolve()))==sid
    c.execute("update raw_events set bucket=bucket, content_text=content_text")
    c.execute("update evidence set available=available")
    c.execute("update sources set last_sync='changed',health='ok'");c.commit()
    assert counts(c)==before


def test_purge_partial_partition_dry_run_counts_and_preserves_other_partition(bundle):
    from penpal.store.repository import purge_raw_events
    c=get_conn();root=bundle[1]
    rows=[msg('a',None),msg('b','a'),msg('c','b')];rows[0]['timestamp']='2020-01-02T00:00:00Z'
    p=make(root,rows);first=run(bundle,p);assert first
    second_file=root/'second.jsonl';second_file.write_text(''.join(json.dumps(x)+'\n' for x in [{"type":"session","id":"s2"},msg('d',None),msg('e','d')]))
    second=run(bundle,second_file);assert second and first!=second
    before=counts(c);source='ai_tools';ts=c.execute("SELECT ts_start FROM raw_events WHERE content_text='synthetic a'").fetchone()[0]
    c.execute('PRAGMA foreign_keys=OFF');c.execute('PRAGMA recursive_triggers=OFF')
    kwargs=dict(since=ts,until=ts,source=source)
    dry=purge_raw_events(**kwargs,dry_run=True)
    assert (dry['raw_events'],dry['native_relation_partition'],dry['native_relation_member'],dry['native_relation_edge'])==(1,1,3,2)
    assert counts(c)==before
    actual=purge_raw_events(**kwargs);assert actual==dry
    assert counts(c)[-3:]==(1,2,1) and c.execute('select partition_id from native_relation_partition').fetchone()[0]==second


def test_real_cli_purge_cleans_relation_partition(bundle,tmp_path):
    c=get_conn();rows=[msg('a',None),msg('b','a')];rows=[{**x,'timestamp':'2020-01-02T00:00:00Z'} for x in rows]
    assert run(bundle,make(bundle[1],rows));home=tmp_path/'cli-home';home.mkdir();data=home/'.penpal';data.mkdir();db=data/'penpal.db'
    with sqlite3.connect(db) as dest:c.backup(dest)
    env={**os.environ,'HOME':str(home),'PENPAL_ISOLATED':'1','PYTHONPATH':str(Path(__file__).resolve().parents[1])}
    command=[sys.executable,'-c','from penpal.cli import main; main()','purge','--source','ai_tools']
    dry=subprocess.run(command+['--dry-run'],env=env,capture_output=True,text=True,timeout=20)
    assert dry.returncode==0 and 'native_relation_partition: 1' in dry.stdout,dry.stderr+dry.stdout
    with sqlite3.connect(db) as check:assert counts(check)[-3:]==(1,2,1)
    actual=subprocess.run(command+['--confirm'],env=env,capture_output=True,text=True,timeout=20)
    assert actual.returncode==0 and 'native_relation_partition: 1' in actual.stdout,actual.stderr+actual.stdout
    with sqlite3.connect(db) as check:assert counts(check)[-3:]==(0,0,0)
