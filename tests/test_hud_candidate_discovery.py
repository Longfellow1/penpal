from dataclasses import dataclass
import sys
from penpal.hud.candidate_discovery import CandidateDiscovery, ScanResult

@dataclass
class Row:
    candidate_id: str

class Harness:
    now = 0
    fingerprint = 0

    def __init__(self):
        self.jobs = []
        self.updates = []
        def submit(key, task, callback):
            self.jobs.append((key, task, callback))
            return True
        self.service = CandidateDiscovery(
            submit, lambda *_: ScanResult((Row("new"),)),
            lambda: self.updates.append(self.service.state),
            clock=lambda: self.now, fingerprint=lambda: self.fingerprint,
        )

def test_startup_ttl_auto_and_manual_share_one_scan():
    h = Harness()
    h.service.poll()
    assert h.service.state == "unknown" and h.jobs == []
    h.now = 30
    h.service.poll()
    h.service.poll()
    assert h.service.state == "pending" and not h.service.request() and len(h.jobs) == 1
    _, job, callback = h.jobs[0]
    callback(job())
    assert h.service.state == "fresh" and len(h.service.rows) == 1
    h.now = 629
    h.service.poll()
    assert len(h.jobs) == 1
    h.now = 630
    h.service.poll()
    assert len(h.jobs) == 2

def test_invalidation_and_late_completion_do_not_publish_stale_results():
    h = Harness()
    assert h.service.request()
    _, _, old = h.jobs[0]
    h.service.invalidate()
    assert not h.service.request()
    old(ScanResult((Row("old"),)))
    assert len(h.jobs) == 2 and h.service.rows == () and h.service.last_success is None
    _, job, new = h.jobs[1]
    new(job())
    old(ScanResult((Row("old"),)))
    assert h.service.rows == (Row("new"),)

def test_error_partial_pressure_keep_old_data_without_freshness():
    h = Harness()
    h.service.request()
    h.jobs[-1][2](ScanResult((Row("old"),)))
    for state in ("deferred", "error"):
        h.now += 5
        h.service.request()
        h.jobs[-1][2](ScanResult((Row("new"),),state=state,detail="partial"))
        assert h.service.state == state and h.service.rows == (Row("old"),)
        assert h.service.last_success == 0
    h.now = 20
    h.service.request()
    h.jobs[-1][2](ScanResult((Row("new"),)))
    assert h.service.last_success == 20 and h.service.rows == (Row("new"),)

def test_external_configuration_change_invalidates_running_scan():
    h = Harness()
    h.service.request()
    h.fingerprint = 1
    h.jobs[-1][2](ScanResult((Row("old"),)))
    assert h.service.state == "unknown" and not h.service.rows

def test_bounded_worker_skips_and_reaps_a_slow_child(tmp_path):
    from penpal.hud.discovery_worker import discover_bounded
    never = lambda: False
    denied = discover_bounded(False, never, pressure=lambda: 11, command=["nonexistent"])
    assert denied.state == "deferred" and denied.detail == "pressure"
    pid_file = tmp_path / "pid"
    command = [sys.executable, "-c", "import os,time,sys; open(sys.argv[1],'w').write(str(os.getpid())); time.sleep(30)", str(pid_file)]
    timed = discover_bounded(False, never, pressure=lambda: 70, command=command, seconds=1)
    assert timed.state == "deferred" and timed.detail == "deadline"
    import os
    try:
        os.kill(int(pid_file.read_text()),0)
    except ProcessLookupError:
        pass
    else:
        raise AssertionError("child still alive after deadline")

if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and name != "test_bounded_worker_skips_and_reaps_a_slow_child":
            fn()
    print("4 coordinator checks passed")
