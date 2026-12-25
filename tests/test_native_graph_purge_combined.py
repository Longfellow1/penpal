"""Real common confirmation contract with explicitly installed synthetic graph schema."""
import sqlite3

import pytest

from penpal.services.purge import PurgeSelector,PurgeStale,preview_purge,commit_purge,derived_purge_sources
from penpal.store.db import get_conn
from penpal.store import memories
from penpal.store.native_graph_v46 import authority_epoch
from penpal.sources.recipes import native_sql_graph_capture as host
from test_native_sql_fixture_host import database  # noqa: F401
from test_native_graph_source_recovery import setup,state,coverage,open_session

pytestmark=pytest.mark.usefixtures("own_db")


def test_schema45_no_graph_backward_compatible():
    c=get_conn()
    p=preview_purge(PurgeSelector(source="ai_tools"))
    assert not p.has_effect and not any(k.startswith("native_graph_") for k,_ in p.counts)
    result=commit_purge(p)
    assert result.counts==p.counts
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'native_graph_*'").fetchone()
    assert "ai_tools" not in derived_purge_sources()


@pytest.mark.parametrize("shape",["empty","structure","material"])
@pytest.mark.parametrize("selector",[PurgeSelector(source="ai_tools"),PurgeSelector(app_name="No matching app"),
                                     PurgeSelector(since="2099-01-01")])
def test_real_confirmed_graph_effect_with_or_without_raw_matches(database,shape,selector):  # noqa: F811
    home,path,_=database;c=setup()
    if shape!="material":
        with sqlite3.connect(path) as w:
            w.execute("DELETE FROM part")
            if shape=="empty":w.execute("DELETE FROM message")
    _,_,s=open_session(home)
    assert s and s.capture().status=="committed"
    before=state(c)
    assert "ai_tools" in derived_purge_sources()
    p=preview_purge(selector)
    counts=dict(p.counts)
    assert p.has_effect and counts["native_graph_forget_fence"]==1
    assert counts["native_graph_partition"]==1
    for table in ("native_graph_node","native_graph_edge","native_graph_binding"):
        assert counts[table]==len(before[table])
    expected_raw=2 if selector.source=="ai_tools" and shape=="material" else 0
    assert counts["raw_events"]==expected_raw
    assert state(c)==before
    assert preview_purge(selector)==p
    result=commit_purge(p)
    assert result.counts==p.counts
    after=state(c)
    assert not any(after[t] for t in ("native_graph_partition","native_graph_node","native_graph_edge","native_graph_binding"))
    assert len(after["raw_events"])==len(before["raw_events"])-expected_raw
    assert after["sync_cursors"]==before["sync_cursors"]
    # One explicit fence tick plus graph partition cleanup trigger. This
    # detects double effect application; material deletion no longer sees graph.
    assert authority_epoch(c)==before["native_graph_authority_clock"][0][1]+2
    assert "ai_tools" not in derived_purge_sources()


def test_zero_graph_and_raw_pending_acquisition_fenced_by_actual_confirmation(database,monkeypatch):  # noqa: F811
    home,_,_=database;c=setup();_,_,s=open_session(home)
    assert s and not coverage(c)
    real_commit=host.commit_graph
    def forget_then_commit(packet,validate,*,invalidate):
        before=state(c)
        p=preview_purge(PurgeSelector(source="ai_tools"))
        counts=dict(p.counts)
        assert p.has_effect and counts["raw_events"]==counts["native_graph_partition"]==0
        assert counts["native_graph_forget_fence"]==1 and state(c)==before
        assert commit_purge(p).counts==p.counts
        assert authority_epoch(c)==before["native_graph_authority_clock"][0][1]+1
        return real_commit(packet,validate,invalidate=invalidate)
    with monkeypatch.context() as m:
        m.setattr(host,"commit_graph",forget_then_commit)
        assert s.capture().status=="stale"
    assert not coverage(c) and not state(c)["raw_events"] and not state(c)["sync_cursors"]
    # Semantic forget fence is not permanent source exclusion.
    assert s.capture().status=="committed"


def test_same_count_unknown_attempt_changes_confirmation_revision(database):  # noqa: F811
    home,path,_=database;c=setup();_,_,s=open_session(home)
    assert s and s.capture().status=="committed"
    selector=PurgeSelector(app_name="No matching app")
    prior=preview_purge(selector)
    epoch=authority_epoch(c)
    with sqlite3.connect(path) as w:w.execute("DROP TABLE part")
    captured=s.capture()
    assert captured.reason=="invalidation_committed" and coverage(c)==["unknown"]
    assert authority_epoch(c)==epoch
    current=preview_purge(selector)
    assert current.counts==prior.counts and current.revision!=prior.revision
    before=state(c)
    with pytest.raises(PurgeStale):
        commit_purge(prior)
    assert state(c)==before
    assert commit_purge(current).counts==current.counts and not coverage(c)


def test_graph_row_change_same_counts_and_clock_invalidates_preview(database):  # noqa: F811
    home,_,_=database;c=setup();_,_,s=open_session(home)
    assert s and s.capture().status=="committed"
    selector=PurgeSelector(app_name="No matching app")
    p=preview_purge(selector);epoch=authority_epoch(c)
    # Test-only silent graph drift, not a supported writer. Header unchanged.
    c.execute("UPDATE native_graph_node SET rev=? WHERE node=(SELECT node FROM native_graph_node LIMIT 1)",("a"*64,));c.commit()
    assert authority_epoch(c)==epoch
    fresh=preview_purge(selector)
    assert fresh.counts==p.counts and fresh.revision!=p.revision
    before=state(c)
    with pytest.raises(PurgeStale):
        commit_purge(p)
    assert state(c)==before


def test_scope_nonmatching_graph_preserved_but_pending_epoch_fenced(database):  # noqa: F811
    home,_,_=database;c=setup();_,_,s=open_session(home)
    assert s and s.capture().status=="committed"
    before=state(c);p=preview_purge(PurgeSelector(source="git_log"))
    counts=dict(p.counts);assert p.has_effect and counts["raw_events"]==counts["native_graph_partition"]==0
    assert commit_purge(p).counts==p.counts
    after=state(c)
    assert all(after[k]==before[k] for k in before if k!="native_graph_authority_clock")
    assert authority_epoch(c)==before["native_graph_authority_clock"][0][1]+1


def test_confirmed_purge_failure_rolls_back_graph_clock_and_raw(database,monkeypatch):  # noqa: F811
    home,_,_=database;c=setup();_,_,s=open_session(home)
    assert s and s.capture().status=="committed"
    p=preview_purge(PurgeSelector(source="ai_tools"))
    before=state(c)
    def fail(*args,**kwargs):
        assert c.in_transaction and not coverage(c)
        assert authority_epoch(c)>before["native_graph_authority_clock"][0][1]
        raise RuntimeError("synthetic post-effect failure")
    with monkeypatch.context() as m:
        m.setattr(memories,"delete_ids",fail)
        with pytest.raises(RuntimeError,match="synthetic post-effect"):
            commit_purge(p)
    assert state(c)==before
    assert commit_purge(p).counts==p.counts


def test_confirmation_rejects_invalid_graph_schema_seal(database):  # noqa: F811
    home,_,_=database;c=setup();_,_,s=open_session(home)
    assert s and s.capture().status=="committed"
    p=preview_purge(PurgeSelector(source="ai_tools"))
    c.execute("DROP TRIGGER native_graph_source_delete");c.commit()
    before=state(c)
    with pytest.raises(RuntimeError,match="Incomplete native graph schema"):
        commit_purge(p)
    assert state(c)==before
