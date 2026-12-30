"""Actual manager/SQLite controls, no native capture or user data."""
from unittest.mock import patch
import pytest
from penpal.capture.manager import CaptureManager
from penpal.capture.normalizer import normalize_ax_text_event, normalize_clipboard_event
from penpal.config import Config
from penpal.store.db import get_conn
from penpal.store.repository import insert_raw_event

pytestmark=pytest.mark.usefixtures("own_db")

@pytest.fixture
def manager(monkeypatch):
    m=CaptureManager(Config())
    monkeypatch.setattr("penpal.capture.manager_events.is_user_present",lambda:True)
    monkeypatch.setattr(m,"_persist_storage_state",lambda:None)
    monkeypatch.setattr(m,"_write_runtime_record",lambda *a,**kw:None)
    m.DISK_FULL_PROBE_SEC=0
    return m

def ax(text="synthetic stable text",second=0,app="Notes"):
    return normalize_ax_text_event(text,app_name=app,window_title="fixture",
        ts_start=f"2026-01-01T00:00:{second:02d}+00:00")

def clip(text,second=0):
    return normalize_clipboard_event(text,app_name="Notes",
        ts_start=f"2026-01-01T00:00:{second:02d}+00:00")

def counts():
    conn=get_conn()
    return tuple(conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                 for t in ("raw_events","evidence"))

def fault():
    conn=get_conn()
    conn.execute("CREATE TRIGGER synthetic_abort BEFORE INSERT ON evidence BEGIN SELECT RAISE(ABORT,'synthetic'); END")
    conn.commit()

def recover():
    conn=get_conn()
    conn.execute("DROP TRIGGER synthetic_abort")
    conn.commit()

def test_actual_failed_evidence_retry_and_durable_duplicate(manager):
    fault()
    manager._process_event(ax())
    assert counts()==(0,0)
    assert not get_conn().in_transaction
    recover()
    manager._process_event(ax(second=1))
    assert counts()==(1,1)
    with patch("penpal.capture.manager_events.insert_raw_event",side_effect=AssertionError("duplicate writes")) as mocked:
        manager._process_event(ax(second=2))
        assert mocked.call_count==0
    assert counts()==(1,1)

@pytest.mark.parametrize("returned",[0,9999])
def test_fake_or_zero_row_not_canonical(manager,monkeypatch,returned):
    with monkeypatch.context() as m:
        m.setattr("penpal.capture.manager_events.insert_raw_event",lambda e:returned)
        manager._process_event(ax())
    assert counts()==(0,0)
    manager._process_event(ax(second=1))
    assert counts()==(1,1)

def test_conflict_wrong_context_not_canonical(manager):
    insert_raw_event(ax(app="Other"))
    manager._process_event(ax()) # legacy unique key source/time/hash collision
    assert counts()==(1,1)
    manager._process_event(ax(second=1))
    assert counts()==(2,2)

def test_existing_same_raw_but_missing_evidence_not_canonical(manager):
    row_id=insert_raw_event(ax())
    conn=get_conn(); conn.execute("DELETE FROM evidence WHERE event_id=?",(row_id,)); conn.commit()
    manager._process_event(ax())
    assert counts()==(1,0)
    manager._process_event(ax(second=1))
    assert counts()==(2,1)

def test_existing_exact_durable_row_can_seed_canonical(manager):
    # Ensure first record is created by the actual manager pipeline; a fresh
    # manager loses cache but can verify this same exact durable raw/evidence.
    manager._process_event(ax())
    manager._fusion=type(manager._fusion)()
    manager._process_event(ax())
    assert counts()==(1,1)
    with patch("penpal.capture.manager_events.insert_raw_event",side_effect=AssertionError("duplicate writes")) as mocked:
        manager._process_event(ax(second=1))
        assert mocked.call_count==0

def test_higher_priority_failed_replacement_preserves_old(manager):
    old="syntheticobservationcanonicalmaterialalphax"
    newer="syntheticobservationcanonicalmaterialalphay"
    manager._process_event(ax(old))
    assert counts()==(1,1)
    fault()
    manager._process_event(clip(newer,1))
    assert counts()==(1,1)
    assert manager._fusion._canonicals[0].event.source=="ax_text"
    recover()
    manager._process_event(clip(newer,2))
    assert counts()==(2,2)
    assert manager._fusion._canonicals[0].event.source=="clipboard"

def test_stale_plan_does_not_overwrite_concurrent_commit(manager):
    f=manager._fusion
    first=f.plan(ax("first")); second=f.plan(ax("second"))
    assert f.commit(second)
    assert not f.commit(first)
    assert f._canonicals[0].event.content_text=="second"

def independent_write(sql, args=()):
    import sqlite3
    from penpal.store.db import initialized_db_path
    conn=sqlite3.connect(initialized_db_path())
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(sql,args)
        conn.commit()
    finally:
        conn.close()

@pytest.mark.parametrize("change", [
    "DELETE FROM raw_events",
    "DELETE FROM evidence",
    "UPDATE evidence SET available=0",
    "UPDATE evidence SET content_hash='different'",
    "UPDATE raw_events SET bucket='personal'",
    "UPDATE raw_events SET provenance_observation_json=NULL",
    "UPDATE raw_events SET metadata_json='{\"changed\":true}'",
    "UPDATE raw_events SET app_name='Other'",
])
def test_current_receipt_after_independent_writer(manager,change):
    manager._process_event(ax())
    assert counts()==(1,1)
    independent_write(change)
    before=counts()
    manager._process_event(ax(second=1))
    assert counts()==(before[0]+1,before[1]+1)

def test_external_purge_then_higher_priority_never_copies_metadata(manager):
    import json
    old="syntheticobservationcanonicalmaterialalphax"
    newer="syntheticobservationcanonicalmaterialalphay"
    first=ax(old)
    first.metadata_json=json.dumps({"synthetic_old_only":"discarded"})
    manager._process_event(first)
    assert counts()==(1,1)
    independent_write("DELETE FROM raw_events")
    manager._process_event(clip(newer,1))
    assert counts()==(1,1)
    row=get_conn().execute("SELECT metadata_json FROM raw_events").fetchone()
    assert "synthetic_old_only" not in (row[0] or "")
    assert manager._fusion._canonicals[0].event.source=="clipboard"

def test_conflict_does_not_count_or_index_wrong_parent(manager):
    first=clip("synthetic clipboard text")
    first.app_name="Other"
    other_id=insert_raw_event(first)
    event=clip("synthetic clipboard text")
    manager._process_event(event)
    assert event.id is None
    assert manager._source_counts.get("clipboard",0)==0
    assert get_conn().execute("SELECT count(*) FROM search_docs WHERE ref_id=?",(str(other_id),)).fetchone()[0]==0
    manager._process_event(clip("synthetic clipboard text",1))
    assert manager._source_counts["clipboard"]==1

@pytest.mark.parametrize("returned",[0,9999])
def test_unconfirmed_raw_no_runtime_success_or_index(manager,monkeypatch,returned):
    with monkeypatch.context() as m:
        m.setattr("penpal.capture.manager_events.insert_raw_event",lambda e:returned)
        event=clip("synthetic clipboard text")
        manager._process_event(event)
    assert event.id is None
    assert manager._source_counts.get("clipboard",0)==0
    assert get_conn().execute("SELECT count(*) FROM search_docs").fetchone()[0]==0

def test_purge_between_match_and_commit_does_not_resurrect_old_metadata(manager,monkeypatch):
    import json
    from penpal.store.capture_receipts import persist_capture_with_prior
    old="syntheticobservationcanonicalmaterialalphax"
    newer="syntheticobservationcanonicalmaterialalphay"
    first=ax(old); first.metadata_json=json.dumps({"synthetic_old_only":"discarded"})
    manager._process_event(first)
    assert counts()==(1,1)
    def purge_at_seam(event,fallback,prior):
        assert "synthetic_old_only" in event.metadata_json
        independent_write("DELETE FROM raw_events WHERE id=?",(prior.row_id,))
        return persist_capture_with_prior(event,fallback,prior)
    monkeypatch.setattr("penpal.capture.manager_events.persist_capture_with_prior",purge_at_seam)
    second=clip(newer,1); second.metadata_json=json.dumps({"synthetic_new":"keep"})
    manager._process_event(second)
    assert counts()==(1,1)
    result=json.loads(get_conn().execute("SELECT metadata_json FROM raw_events").fetchone()[0])
    assert result=={"synthetic_new":"keep"}

def test_valid_prior_preserves_legacy_merge_metadata(manager):
    import json
    first=ax("syntheticobservationcanonicalmaterialalphax")
    first.metadata_json=json.dumps({"synthetic_old":"keep"})
    manager._process_event(first)
    second=clip("syntheticobservationcanonicalmaterialalphay",1)
    second.metadata_json=json.dumps({"synthetic_new":"keep"})
    manager._process_event(second)
    result=json.loads(get_conn().execute("SELECT metadata_json FROM raw_events WHERE source='clipboard'").fetchone()[0])
    assert result["synthetic_old"]=="keep" and result["synthetic_new"]=="keep"
    assert result["merge_reason"]=="replaced_lower_priority_duplicate"

def test_purge_after_committed_receipt_before_index_cannot_orphan_doc(manager,monkeypatch):
    from penpal.store.capture_receipts import insert_capture_doc_if_current
    def purge_at_index(doc,receipt):
        independent_write("DELETE FROM raw_events WHERE id=?",(receipt.row_id,))
        return insert_capture_doc_if_current(doc,receipt)
    monkeypatch.setattr("penpal.capture.manager_events.insert_capture_doc_if_current",purge_at_index)
    manager._process_event(clip("synthetic clipboard text"))
    assert counts()==(0,0)
    assert get_conn().execute("SELECT count(*) FROM search_docs").fetchone()[0]==0

def set_bucket_rule(bucket, scope="app", value="Notes"):
    import json
    from penpal.store.models import Policy
    from penpal.store.repository import insert_policy
    return insert_policy(Policy(scope, value, "bucket", config_json=json.dumps({"bucket":bucket})))

def change_bucket_rule(row, bucket):
    import json
    independent_write("UPDATE policies SET config_json=? WHERE id=?",(json.dumps({"bucket":bucket}),row))

def row_buckets():
    return [r[0] for r in get_conn().execute("SELECT bucket FROM raw_events ORDER BY id")]

def test_same_content_policy_flip_no_cross_bucket_suppression(manager):
    rule=set_bucket_rule("Private")
    manager._process_event(ax())
    change_bucket_rule(rule,"Work")
    manager._process_event(ax(second=1))
    assert row_buckets()==["Private","Work"]

def test_same_bucket_positive_duplicate_without_persistence(manager):
    set_bucket_rule("Work")
    manager._process_event(ax())
    manager._process_event(ax(second=1))
    assert row_buckets()==["Work"]

def test_policy_flip_higher_priority_no_inherited_metadata(manager):
    import json
    rule=set_bucket_rule("Private")
    first=ax("syntheticobservationcanonicalmaterialalphax")
    first.metadata_json=json.dumps({"synthetic_old_private":"drop"})
    manager._process_event(first)
    change_bucket_rule(rule,"Work")
    second=clip("syntheticobservationcanonicalmaterialalphay",1)
    second.metadata_json=json.dumps({"synthetic_new":"keep"})
    manager._process_event(second)
    assert row_buckets()==["Private","Work"]
    row=json.loads(get_conn().execute("SELECT metadata_json FROM raw_events WHERE source='clipboard'").fetchone()[0])
    assert row=={"synthetic_new":"keep"}

def test_bucket_flip_between_match_and_write_falls_back(manager,monkeypatch):
    import json
    from penpal.store.capture_receipts import persist_capture_with_prior
    rule=set_bucket_rule("Private")
    first=ax("syntheticobservationcanonicalmaterialalphax")
    first.metadata_json=json.dumps({"synthetic_old_private":"drop"})
    manager._process_event(first)
    def policy_flip(event,fallback,prior):
        assert "synthetic_old_private" in event.metadata_json
        # independent writer changes the map only; old raw remains Private.
        change_bucket_rule(rule,"Work")
        return persist_capture_with_prior(event,fallback,prior)
    monkeypatch.setattr("penpal.capture.manager_events.persist_capture_with_prior",policy_flip)
    second=clip("syntheticobservationcanonicalmaterialalphay",1)
    second.metadata_json=json.dumps({"synthetic_new":"keep"})
    manager._process_event(second)
    assert row_buckets()==["Private","Work"]
    row=json.loads(get_conn().execute("SELECT metadata_json FROM raw_events WHERE source='clipboard'").fetchone()[0])
    assert row=={"synthetic_new":"keep"}

def test_same_title_browser_switch_site_not_cross_bucket_dedup(manager):
    from penpal.capture.normalizer import normalize_browser_url_event
    def browser_url(url,second):
        insert_raw_event(normalize_browser_url_event(url,"fixture","Google Chrome",
             f"2026-01-01T00:00:{second:02d}+00:00"))
    browser_url("https://mybank.example",0)
    manager._process_event(ax(second=1,app="Google Chrome"))
    browser_url("https://github.com",2)
    manager._process_event(ax(second=3,app="Google Chrome"))
    assert [r[0] for r in get_conn().execute("SELECT bucket FROM raw_events WHERE source='ax_text' ORDER BY id")]==["Financial","Work"]

def test_cached_event_detached_from_caller(manager,monkeypatch):
    monkeypatch.setattr(manager._policy,"apply",lambda event:event)
    event=ax()
    manager._process_event(event)
    event.content_text="synthetic modified caller alias"
    assert manager._fusion._canonicals[0].event.content_text=="synthetic stable text"
    manager._process_event(ax(second=1))
    assert counts()==(1,1)

def test_inherited_project_bucket_flip_falls_back_even_when_original_matches(manager):
    import json
    set_bucket_rule("Work")
    rule=set_bucket_rule("Work","project","synthetic_old")
    first=ax("syntheticobservationcanonicalmaterialalphax")
    first.metadata_json=json.dumps({"project":"synthetic_old","synthetic_old_private":"drop"})
    manager._process_event(first)
    change_bucket_rule(rule,"Private")
    second=clip("syntheticobservationcanonicalmaterialalphay",1)
    second.metadata_json=json.dumps({"synthetic_new":"keep"})
    manager._process_event(second)
    # Original now matches old Work, but inherited project would reclassify merged result Private.
    assert row_buckets()==["Work","Work"]
    row=json.loads(get_conn().execute("SELECT metadata_json FROM raw_events WHERE source='clipboard'").fetchone()[0])
    assert row=={"synthetic_new":"keep"}

def test_cross_bucket_candidate_not_evicted_by_other_bucket(manager):
    rule=set_bucket_rule("Private")
    manager._process_event(clip("synthetic stable text"))
    change_bucket_rule(rule,"Work")
    manager._process_event(clip("synthetic stable text",1))
    change_bucket_rule(rule,"Private")
    manager._process_event(clip("synthetic stable text",2))
    assert row_buckets()==["Private","Work"]
