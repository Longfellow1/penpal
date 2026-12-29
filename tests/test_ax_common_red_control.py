from penpal.capture.watchers.ax_text import AXTextWatcher
from penpal.capture.manager import CaptureManager
from penpal.config import Config
from penpal.store.db import get_conn

def test_common_actual_precommit_hash_failure(own_db,monkeypatch):
    m=CaptureManager(Config())
    monkeypatch.setattr("penpal.capture.manager_events.is_user_present",lambda:True)
    monkeypatch.setattr(m,"_persist_storage_state",lambda:None)
    m.DISK_FULL_PROBE_SEC=0
    w=AXTextWatcher(m._queue,text_reader=lambda:{"text":"synthetic stable observation","app_name":"Notes","window_title":"fixture","process_name":"test.bundle"})
    c=get_conn()
    c.execute("CREATE TRIGGER fail_ax BEFORE INSERT ON evidence BEGIN SELECT RAISE(ABORT,'synthetic'); END");c.commit()
    m._process_event(w.capture_once())
    assert c.execute("SELECT count(*) FROM raw_events").fetchone()[0]==0
    c.execute("DROP TRIGGER fail_ax");c.commit()
    retry=w.capture_once()
    assert retry is not None, "precommit hash suppresses same material after actual rollback"
    m._process_event(retry)
    assert c.execute("SELECT count(*) FROM raw_events").fetchone()[0]==1
