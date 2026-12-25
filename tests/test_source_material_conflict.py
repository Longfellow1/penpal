"""Canonical source identity is not the row ID returned by global dedup."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json

import pytest

from penpal.mcp import auth, tools
from penpal.sources import sink, registry
from penpal.sources.types import SemanticEvent, DataSource, DataSourceInstance
from penpal.store.db import get_conn

pytestmark = pytest.mark.usefixtures('own_db')
TS = datetime(2020, 1, 1, tzinfo=timezone.utc)


def _fixture(tmp_path, source='claude_code'):
    work=tmp_path/'work';work.mkdir();private=tmp_path/'private';private.mkdir()
    a=work/'visible.txt';a.write_text('known visible fixture\n')
    b=private/'synthetic-other-origin.txt';b.write_text('synthetic other origin\n')
    event=SemanticEvent(time=TS,source=source,actor='user',intent='synthetic shared retained content',artifact='fixture',raw_ref='fixture-ref',privacy_tier='green',metadata={'session_id':'fixture-session'},source_locator=str(work),external_id='a',evidence_locator=str(a),evidence_line=1,kind='message')
    other=replace(event,source_locator=str(private),external_id='b',evidence_locator=str(b))
    return event,other


def _bucket(source,bucket):
    c=get_conn();c.execute("DELETE FROM policies WHERE mode='bucket'")
    c.execute("INSERT INTO policies(scope_type,scope_value,mode,config_json,created_at,updated_at) VALUES('source',?,'bucket',?,'now','now')",(source,json.dumps({'bucket':bucket})));c.commit()


def _snapshot():
    c=get_conn()
    return {table:[tuple(r) for r in c.execute(f'SELECT * FROM {table} ORDER BY id')] for table in ('raw_events','sources','evidence')}


@pytest.mark.parametrize('source',['claude_code','spotlight'])
@pytest.mark.parametrize('reverse',[False,True])
def test_distinct_canonical_source_material_never_extends_prior_evidence(tmp_path,source,reverse):
    a,b=_fixture(tmp_path,source);assert sink._content_hash(a)==sink._content_hash(b)
    ordered=[('Private',b),('Work',a)] if reverse else [('Work',a),('Private',b)]
    _bucket(source,ordered[0][0]);rid=sink.persist_semantic_event(ordered[0][1],async_named_entities=False);before=_snapshot()
    _bucket(source,ordered[1][0]);assert sink.persist_semantic_event(ordered[1][1],async_named_entities=False)==0
    assert _snapshot()==before
    token=auth.create_grant('fixture',buckets=['Work'],sources=[source])
    resp=tools.get_evidence(token,'evd_2',True,3,client='fixture')
    assert resp['status']=='not_found'
    assert 'synthetic other origin' not in json.dumps(resp)
    first=tools.get_evidence(token,'evd_1',True,3,client='fixture')
    assert first['status']==('not_found' if reverse else 'ok')
    assert rid>0


@pytest.mark.parametrize('case',['external_revision','new_locator','shifted_line','changed_bucket','distinct_external','cross_instance'])
def test_collision_leaves_material_and_backfill_unchanged(tmp_path,monkeypatch,case):
    a,b=_fixture(tmp_path);_bucket(a.source,'Work');first=sink.persist_semantic_event(a,async_named_entities=False)
    before=_snapshot();called=[];monkeypatch.setattr(sink,'_submit_named_entity_backfill',lambda *args:called.append(args))
    changed={'external_revision':replace(a,intent='revised distinct content'), 'new_locator':replace(a,evidence_locator=b.evidence_locator), 'shifted_line':replace(a,evidence_line=2), 'changed_bucket':a, 'distinct_external':replace(a,external_id='other'), 'cross_instance':b}[case]
    if case=='changed_bucket':_bucket(a.source,'Private')
    with pytest.raises(sink.SourceMaterialConflict):sink.persist_semantic_event(changed,raise_when_blocked=True)
    assert _snapshot()==before and not called
    _bucket(a.source,'Work');assert sink.persist_semantic_event(a,raise_when_blocked=True)==first
    assert _snapshot()==before and not called


def test_new_source_and_material_rollback_on_evidence_failure(tmp_path,monkeypatch):
    a,_=_fixture(tmp_path);before=_snapshot()
    def fail(*args,**kwargs):raise RuntimeError('injected failure')
    monkeypatch.setattr(sink,'add_evidence_with_disposition',fail)
    with pytest.raises(RuntimeError,match='injected'):sink.persist_semantic_event(a)
    assert _snapshot()==before


class _FixtureSource(DataSource):
    name='claude_code';privacy_tier='green';liveness='always'
    def __init__(self,events):self.events=events;self.commits=[]
    def discover(self):return [DataSourceInstance(plugin=self.name,locator='fixture',label='fixture')]
    def read(self,instance,since,until):yield from self.events
    def commit_cursors(self,*,failed=False):self.commits.append(failed)


class _Window:
    def __init__(self):self.saved=[]
    def load(self,plugin):return TS
    def save(self,plugin,until):self.saved.append((plugin,until))


def test_actual_scan_holds_cursor_and_retries_at_bounded_cooldown(tmp_path,monkeypatch):
    from penpal.sources.scheduler import SourcesScheduler, MATERIAL_CONFLICT_BACKOFF_SEC
    from penpal.sources import importer
    a,b=_fixture(tmp_path);_bucket(a.source,'Work');known=replace(a,metadata={**a.metadata,'dedup_count':1})
    assert sink.persist_semantic_event(known,async_named_entities=False)>0
    plugin=_FixtureSource([b]);monkeypatch.setattr(registry,'_PLUGINS',{plugin.name:plugin});monkeypatch.setattr(registry,'accept_event',lambda *args:True)
    monotonic=[100.0];window=_Window();scheduler=SourcesScheduler(history_allowed_fn=lambda:True,now_fn=lambda:TS+timedelta(days=1),monotonic_fn=lambda:monotonic[0],debounce_sec=0,window_store=window)
    before=_snapshot();assert scheduler._claim_scan(plugin.name,reason='fixture');scheduler._scan_plugin(plugin.name,'fixture')
    assert plugin.commits==[True] and window.saved==[] and _snapshot()==before
    assert not scheduler._claim_scan(plugin.name,reason='fixture')
    monotonic[0]+=MATERIAL_CONFLICT_BACKOFF_SEC;assert scheduler._claim_scan(plugin.name,reason='fixture');scheduler._scan_plugin(plugin.name,'fixture')
    assert plugin.commits==[True,True] and not window.saved
    assert scheduler._material_conflict_retry_mono[plugin.name]==monotonic[0]+2*MATERIAL_CONFLICT_BACKOFF_SEC
    plugin.events=[a];monotonic[0]+=2*MATERIAL_CONFLICT_BACKOFF_SEC
    assert scheduler._claim_scan(plugin.name,reason='fixture');scheduler._scan_plugin(plugin.name,'fixture')
    assert plugin.commits==[True,True,False] and len(window.saved)==1 and plugin.name not in scheduler._material_conflict_retry_mono
    plugin.events=[b];monkeypatch.setattr(importer,'accept_event',lambda *args:True);monkeypatch.setattr(importer,'_probe',lambda _:type('Status',(),{'available':True})())
    result=importer.import_source(plugin.name,since=TS,until=TS+timedelta(days=1))
    assert result.status=='failed' and result.reason=='material_conflict' and plugin.commits[-1] is True
    assert importer.read_progress(plugin.name)['reason']=='material_conflict'


def test_validated_l4_count_replay_never_changes_canonical_material(tmp_path,monkeypatch):
    from penpal.sources.cleaning.dedup import dedup_events
    a,b=_fixture(tmp_path,'codex_cli');_bucket(a.source,'Work')
    def scan(n):
        return dedup_events([replace(a,metadata=dict(a.metadata)) for _ in range(n)])[0]
    first=scan(1);rid=sink.persist_semantic_event(first,async_named_entities=False);before=_snapshot()
    called=[];monkeypatch.setattr(sink,'_submit_named_entity_backfill',lambda *args:called.append(args))
    for n in (2,3,1):
        candidate=scan(n);assert candidate.metadata['dedup_count']==n
        assert sink.persist_semantic_event(candidate,raise_when_blocked=True)==rid
        assert _snapshot()==before and not called
    candidate=scan(3)
    for changed in (replace(candidate,evidence_locator=b.evidence_locator),replace(candidate,evidence_line=2),
                    replace(candidate,metadata={**candidate.metadata,'unrelated':'changed'}),
                    replace(scan(1),source_locator=b.source_locator),replace(candidate,metadata={**candidate.metadata,'dedup_count':True})):
        with pytest.raises(sink.SourceMaterialConflict):sink.persist_semantic_event(changed,raise_when_blocked=True)
        assert _snapshot()==before and not called
    _bucket(a.source,'Private')
    with pytest.raises(sink.SourceMaterialConflict):sink.persist_semantic_event(candidate,raise_when_blocked=True)
    assert _snapshot()==before


def test_l4_count_replay_requires_historical_digest(tmp_path):
    a,_=_fixture(tmp_path,'codex_cli');_bucket(a.source,'Work');a=replace(a,metadata={**a.metadata,'dedup_count':1})
    rid=sink.persist_semantic_event(a,async_named_entities=False);c=get_conn()
    c.execute('UPDATE raw_events SET content_hash=? WHERE id=?',('unrelated-hash',rid));c.commit();before=_snapshot()
    changed=replace(a,metadata={**a.metadata,'dedup_count':2})
    with pytest.raises(sink.SourceMaterialConflict):sink.persist_semantic_event(changed,raise_when_blocked=True)
    assert _snapshot()==before


def test_capture_switch_rechecked_inside_write_transaction(tmp_path,monkeypatch):
    a,_=_fixture(tmp_path);before=_snapshot();checks=[]
    def writes_allowed(source, *, conn=None):
        checks.append(get_conn().in_transaction);return not get_conn().in_transaction
    monkeypatch.setattr(sink,'source_writes_allowed',writes_allowed)
    assert sink.persist_semantic_event(a)==0 and checks==[False,True] and _snapshot()==before
    with pytest.raises(sink.SourceWritesBlocked):sink.persist_semantic_event(a,raise_when_blocked=True)
    assert _snapshot()==before


@pytest.mark.parametrize('command',[['sync'],['read','--json']])
def test_sources_cli_reports_material_conflict_incomplete_without_corrupting_json(tmp_path,monkeypatch,command):
    from click.testing import CliRunner
    from penpal.sources import discover
    a,b=_fixture(tmp_path);_bucket(a.source,'Work')
    assert sink.persist_semantic_event(replace(a,metadata={**a.metadata,'dedup_count':1}),async_named_entities=False)>0
    plugin=_FixtureSource([b]);monkeypatch.setattr(registry,'_PLUGINS',{plugin.name:plugin});monkeypatch.setattr(registry,'accept_event',lambda *args:True)
    monkeypatch.setattr(discover,'_require_history_gate_open',lambda:None);monkeypatch.setattr(discover,'init_db',lambda *_:None)
    result=CliRunner().invoke(discover.sources_group,command+['--source',plugin.name])
    assert result.exit_code==1 and 'source scan incomplete' in result.stderr and plugin.commits==[True]
    if command[0]=='read':
        assert all(isinstance(json.loads(line),dict) for line in result.stdout.splitlines())
