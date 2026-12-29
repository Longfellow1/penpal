"""Actual watcher queue, manager, SQLite, and typed health; no native or user capture."""
import queue
import pytest
from penpal.capture.watchers.ax_text import AXTextWatcher, AXObservation, read_frontmost_ax_observation
from penpal.capture.manager import CaptureManager
from penpal.config import Config
from penpal.store.db import get_conn
from penpal.store.repository import set_state
from penpal.health.product_delivery import _watcher_failure_detail, evaluate_delivery_health
from penpal.runtime import RuntimeStatus, RuntimeState, watcher_recently_emitted
from penpal.foundation.runtime_values import Progress
from datetime import datetime, timezone

pytestmark=pytest.mark.usefixtures("own_db")

def observed(status="nonempty",app="Notes"):
    return AXObservation(status,{"text":"synthetic stable observation","app_name":app,
        "window_title":"fixture","process_name":"test.bundle"})

@pytest.fixture
def manager(monkeypatch):
    m=CaptureManager(Config())
    monkeypatch.setattr("penpal.capture.manager_events.is_user_present",lambda:True)
    monkeypatch.setattr(m,"_persist_storage_state",lambda:None)
    monkeypatch.setattr(m,"_write_runtime_record",lambda *a,**kw:None)
    m.DISK_FULL_PROBE_SEC=0
    return m

def count():
    conn=get_conn()
    return tuple(conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                 for t in ("raw_events","evidence"))

def attach_watcher(manager,reader):
    w=AXTextWatcher(manager._queue,text_reader=reader)
    manager._watchers["ax_text"]=w
    # Only synthetic runtime view, no thread or live watcher startup.
    w.is_running=lambda:True
    return w

def test_backpressure_and_single_authority(manager):
    calls=[]
    w=attach_watcher(manager,lambda:calls.append(1) or observed())
    for _ in range(1000):w._poll_once()
    assert len(calls)==1 and manager._queue.qsize()==1
    assert w.health()["emit_seq"]==1 and w.health()["durable_seq"]==0
    manager._drain_queue()
    assert count()==(1,1) and w.health()["durable_seq"]==1
    for _ in range(5):w._poll_once();manager._drain_queue()
    assert count()==(1,1) and w.health()["durable_seq"]==1
    assert w.health()["ax_delivery_status"]=="fusion_duplicate"

def test_queue_loss_does_not_mark_enqueue_and_retries():
    q=queue.Queue(1);q.put_nowait("full")
    w=AXTextWatcher(q,text_reader=observed)
    w._poll_once()
    assert w.health()["emit_seq"]==0 and w.health()["ax_delivery_status"]=="queue_loss"
    q.get_nowait();w._poll_once()
    assert w.health()["emit_seq"]==1 and w.health()["ax_delivery_status"]=="pending"

def test_real_storage_failure_no_precommit_hash_loss(manager):
    w=attach_watcher(manager,observed)
    c=get_conn()
    c.execute("CREATE TRIGGER fail_ax BEFORE INSERT ON evidence BEGIN SELECT RAISE(ABORT,'synthetic'); END");c.commit()
    w._poll_once();manager._drain_queue()
    assert count()==(0,0) and w.health()["ax_delivery_status"]=="storage_failed"
    assert w.health()["durable_seq"]==0
    c.execute("DROP TRIGGER fail_ax");c.commit()
    w._poll_once();manager._drain_queue()
    assert count()==(1,1) and w.health()["ax_delivery_status"]=="durable"

def test_policy_change_and_context_same_text(manager):
    app=["Notes"]
    w=attach_watcher(manager,lambda:observed(app=app[0]))
    set_state("status","paused")
    w._poll_once();manager._drain_queue()
    assert count()==(0,0) and w.health()["ax_delivery_status"]=="policy_denied"
    set_state("status","running")
    w._poll_once();manager._drain_queue()
    assert count()==(1,1)
    app[0]="Other"
    w._poll_once();manager._drain_queue()
    assert count()==(2,2)

def test_receipt_unknown_no_false_durable(manager,monkeypatch):
    w=attach_watcher(manager,observed)
    monkeypatch.setattr("penpal.capture.manager_events.insert_raw_event",lambda e:9999)
    w._poll_once();manager._drain_queue()
    assert w.health()["ax_delivery_status"]=="receipt_unknown" and w.health()["durable_seq"]==0
    component=manager._component_snapshot()["ax_text"]
    assert component.state=="idle" and _watcher_failure_detail(component)
    assert evaluate_delivery_health(runtime_status=RuntimeStatus(RuntimeState.RUNNING,components={"ax_text":component})).degraded

def test_read_status_health_and_durable_progress(manager):
    current=["empty"]
    w=attach_watcher(manager,lambda:observed(current[0]))
    w._poll_once()
    component=manager._component_snapshot()["ax_text"]
    assert component.state=="idle" and _watcher_failure_detail(component) is None
    current[0]="native_error";w._poll_once()
    assert _watcher_failure_detail(manager._component_snapshot()["ax_text"])
    current[0]="permission_denied";w._poll_once()
    assert manager._component_snapshot()["ax_text"].state=="missing_permission"
    current[0]="nonempty";w._poll_once()
    assert "persist.ax_text" not in manager._runtime_progress
    manager._drain_queue();component=manager._component_snapshot()["ax_text"]
    assert component.state=="running" and manager._runtime_progress["persist.ax_text"].seq==1
    assert "synthetic" not in str(w.health())

def test_permission_evidence_excludes_queue_admission():
    now=datetime.now(timezone.utc)
    state=RuntimeStatus(RuntimeState.RUNNING,progress={"emit.ax_text":Progress(1,now.isoformat())})
    assert not watcher_recently_emitted(state,"ax_text",now)
    state=RuntimeStatus(RuntimeState.RUNNING,progress={"persist.ax_text":Progress(1,now.isoformat())})
    assert watcher_recently_emitted(state,"ax_text",now)

def test_native_status_codes_using_actual_reader():
    from test_capture_ax_text import _FakeAppKit,_FakeApplicationServices
    class Native(_FakeApplicationServices):
        code=-25212
        @classmethod
        def AXUIElementCopyAttributeValue(cls,element,attribute,unused):
            if attribute in ("AXSelectedText","AXValue","AXTitle") and element=="focused":
                return cls.code,None
            return super().AXUIElementCopyAttributeValue(element,attribute,unused)
    for code,expected in [(-25212,"empty"),(-25205,"unsupported"),(-25211,"permission_denied"),(-25204,"native_error")]:
        Native.code=code
        assert read_frontmost_ax_observation(_FakeAppKit(),Native()).status==expected

def test_native_title_only_preserved_as_legacy_capture(manager):
    w=attach_watcher(manager,lambda:observed("title_only"))
    w._poll_once();manager._drain_queue()
    assert count()==(1,1) and w.health()["durable_seq"]==1
    component=manager._component_snapshot()["ax_text"]
    assert component.detail=="ax_read_title_only" and _watcher_failure_detail(component) is None

def test_common_capture_once_red_control(manager):
    w=attach_watcher(manager,lambda:observed().payload)
    c=get_conn()
    c.execute("CREATE TRIGGER fail_ax BEFORE INSERT ON evidence BEGIN SELECT RAISE(ABORT,'synthetic'); END");c.commit()
    first=w.capture_once();assert first is not None
    manager._process_event(first)
    assert count()==(0,0)
    c.execute("DROP TRIGGER fail_ax");c.commit()
    second=w.capture_once()
    assert second is not None
    manager._process_event(second)
    assert count()==(1,1)

def test_concurrent_native_poll_reserves_before_read(manager):
    import threading
    entered=threading.Event(); release=threading.Event(); calls=[]
    def reader():
        calls.append(1)
        if len(calls)==1:
            entered.set(); assert release.wait(2)
        return observed()
    w=attach_watcher(manager,reader)
    t=threading.Thread(target=w._poll_once); t.start()
    try:
        assert entered.wait(1)
        for _ in range(100):w._poll_once()
        assert len(calls)==1 and manager._queue.qsize()==0
    finally:
        release.set();t.join(2)
    assert manager._queue.qsize()==1 and w.health()["emit_seq"]==1

def test_stop_restart_blocked_native_read_does_not_reenter_or_enqueue_stale():
    import threading
    entered=threading.Event(); release=threading.Event(); calls=[]
    def reader():
        calls.append(1)
        if len(calls)==1:
            entered.set(); assert release.wait(3)
            return observed(app="Old")
        return observed(app="New")
    q=queue.Queue()
    w=AXTextWatcher(q,text_reader=reader,poll_interval_sec=.01,
        min_poll_interval_sec=.01,max_reads_per_sec=100)
    w.STOP_JOIN_TIMEOUT_SEC=.01
    w.start()
    old=w._thread
    old_join=old.join
    # Also exercise the legacy actual stop timeout branch in the baseline,
    # without a five-second test wait.
    old.join=lambda timeout=None:old_join(.01 if timeout==5 else timeout)
    try:
        assert entered.wait(1)
        w.stop();assert old.is_alive()
        w.start()
        # Explicit competing polls while old native call remains blocked.
        for _ in range(100):w._poll_once()
        assert calls==[1] and q.empty()
        release.set(); old.join(2); assert not old.is_alive()
        item=q.get(timeout=2)
        assert item.event.app_name=="New"
        assert len(calls)==2
        assert q.empty()
    finally:
        release.set();w.stop()

def test_stale_ack_cannot_confirm_or_clear_new_generation():
    q=queue.Queue();w=AXTextWatcher(q,text_reader=observed)
    w._poll_once();old=q.get_nowait()
    w.stop()
    w._poll_once();assert q.empty()
    old.acknowledge("durable") # frees old slot but not current generation proof
    assert w.health()["durable_seq"]==0
    w._poll_once();new=q.get_nowait()
    old.acknowledge("durable")
    assert w.health()["ax_delivery_status"]=="pending"
    new.acknowledge("durable")
    assert w.health()["durable_seq"]==1 and w.health()["body_durable_seq"]==1

def test_policy_metadata_only_body_permission_proof_not_running(manager):
    w=attach_watcher(manager,observed)
    w._poll_once();manager._drain_queue()
    assert manager._component_snapshot()["ax_text"].state=="running"
    assert "persist.ax_text" in manager._runtime_progress
    set_state("status","paused")
    w._poll_once();manager._drain_queue()
    set_state("status","running")
    state=manager._component_snapshot()["ax_text"]
    assert state.state=="idle" and state.detail=="ax_delivery_policy_denied"
    assert _watcher_failure_detail(state) is None
    manager._policy._policies=[dict(scope_type="source",scope_value="ax_text",mode="metadata-only")]
    w._poll_once();manager._drain_queue()
    state=manager._component_snapshot()["ax_text"]
    assert state.state=="idle" and state.detail=="ax_delivery_metadata_only"
    assert _watcher_failure_detail(state) is None

def test_title_only_durable_not_body_permission_evidence(manager):
    w=attach_watcher(manager,lambda:observed("title_only"))
    w._poll_once();manager._drain_queue()
    manager._component_snapshot()
    assert "persist.ax_text" not in manager._runtime_progress
    assert manager._runtime_progress["persist_title.ax_text"].seq==1
    assert w.health()["durable_seq"]==1 and w.health()["body_durable_seq"]==0

def test_legacy_wrapper_never_returns_stale_or_failed_body():
    from penpal.capture.watchers.ax_text import read_frontmost_ax_text
    from test_capture_ax_text import _FakeAppKit,_FakeApplicationServices,_FakeApp
    class Denied(_FakeApplicationServices):
        @staticmethod
        def AXUIElementCopyAttributeValue(element,attribute,unused):
            if attribute=="AXTitle" and element=="window":
                return -25211,None
            return _FakeApplicationServices.AXUIElementCopyAttributeValue(element,attribute,unused)
    assert read_frontmost_ax_text(_FakeAppKit(),Denied()) is None
    assert read_frontmost_ax_observation(_FakeAppKit(),Denied()).payload["text"]==""
    class Other(_FakeApp):
        def processIdentifier(self): return 456
    class Workspace:
        def __init__(self):self.calls=0
        def frontmostApplication(self):
            self.calls+=1
            return _FakeApp() if self.calls==1 else Other()
    class AppKit:
        class NSWorkspace:
            @staticmethod
            def sharedWorkspace():return Workspace()
    assert read_frontmost_ax_text(AppKit(),_FakeApplicationServices()) is None
    assert read_frontmost_ax_observation(AppKit(),_FakeApplicationServices()).payload["text"]==""

def test_runtime_epoch_revokes_old_body_proof(manager):
    w=attach_watcher(manager,observed)
    w._poll_once();manager._drain_queue();manager._component_snapshot()
    assert "persist.ax_text" in manager._runtime_progress
    w.stop()
    component=manager._component_snapshot()["ax_text"]
    assert component.state=="idle"
    assert "persist.ax_text" not in manager._runtime_progress
