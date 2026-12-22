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

def test_fresh_triage_preserves_other_rows_without_scan(tmp_path):
    from penpal.foundation.approval_store import ApprovalStore
    from penpal.hud.approval_window import ApprovalDataController, PendingCandidateRow
    from penpal.sources.discoverers import CandidateSource
    store = ApprovalStore(tmp_path / "approvals.json")
    rows = tuple(PendingCandidateRow(store.candidate_id(c), c) for c in [
        CandidateSource("jsonl", "/synthetic/a", "a", "test"),
        CandidateSource("jsonl", "/synthetic/b", "b", "test"),
    ])
    h = Harness()
    h.service._fingerprint = lambda: (store.path.stat().st_mtime_ns if store.path.exists() else None, "config")
    h.service._inputs = h.service._fingerprint()
    h.service.request()
    h.jobs[0][2](ScanResult(rows))
    data = ApprovalDataController(approval_store=store)
    data.apply((list(h.service.rows), None))
    assert data.approve_at(0)
    assert h.service.reconcile_decisions(lambda: store.decided_ids(strict=True))
    assert h.service.state == "fresh" and h.service.rows == rows[1:]
    assert data.reject_at(0)
    assert h.service.reconcile_decisions(lambda: store.decided_ids(strict=True))
    assert h.service.state == "fresh" and not h.service.rows
    assert store.decided_ids() == {r.candidate_id for r in rows}
    assert len(h.jobs) == 1 and h.service.last_success == 0


def test_external_rejection_survives_stale_hud_click(tmp_path):
    import pytest
    from penpal.foundation.approval_store import ApprovalConflict, ApprovalStore
    from penpal.hud.approval_window import ApprovalDataController, PendingCandidateRow
    from penpal.sources.discoverers import CandidateSource
    path = tmp_path / "approvals.json"
    store = ApprovalStore(path)
    row = CandidateSource("jsonl", "/synthetic/a", "a", "test")
    candidate = PendingCandidateRow(store.candidate_id(row), row)
    data = ApprovalDataController(approval_store=store)
    data.apply(([candidate], None))
    ApprovalStore(path).reject(row)
    with pytest.raises(ApprovalConflict):
        data.approve_at(0)
    assert store.status(candidate.candidate_id) == "rejected"
    path.write_text("malformed")
    with pytest.raises(ValueError):
        store.decided_ids(strict=True)
    with pytest.raises(ValueError):
        data.approve_at(0)
    assert path.read_text() == "malformed"


def test_walk_budget_and_missing_accessible_root_not_fresh(tmp_path):
    import pytest
    from penpal.sources.discovery_budget import IncompleteDiscovery, discovery_budget, walk
    (tmp_path / "visible").write_text("fixture")
    with pytest.raises(IncompleteDiscovery), discovery_budget(0):
        list(walk(tmp_path))
    with pytest.raises(IncompleteDiscovery), discovery_budget(10):
        list(walk(tmp_path / "was-visible"))
    with discovery_budget(10):
        assert len(list(walk(tmp_path))) == 1


def test_native_worker_json_roundtrip_and_bad_approval(tmp_path, monkeypatch):
    import os
    from penpal.hud.discovery_worker import discover_bounded
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PENPAL_ISOLATED", "1")
    monkeypatch.setenv("PENPAL_APPROVAL_PATH", str(home / "approvals.json"))
    monkeypatch.setenv("PYTHONPATH", os.path.abspath(".") + os.pathsep + os.environ.get("PYTHONPATH", ""))
    monkeypatch.chdir(home)
    result = discover_bounded(True, lambda: False, pressure=lambda: 70, seconds=8)
    assert result.state == "fresh" and result.rows == ()
    (home / "approvals.json").write_text("malformed")
    result = discover_bounded(True, lambda: False, pressure=lambda: 70, seconds=8)
    assert result.state == "error" and not result.rows

def test_sqlite_cutoff_is_incomplete_not_fresh(tmp_path, monkeypatch):
    import pytest
    from penpal.sources.discovery_budget import IncompleteDiscovery, discovery_budget
    from penpal.sources.discoverers import sqlite as discover_sqlite
    (tmp_path / "a.db").touch()
    monkeypatch.setattr(discover_sqlite.time, "monotonic", lambda: 1)
    with pytest.raises(IncompleteDiscovery), discovery_budget(10):
        list(discover_sqlite._iter_sqlite_paths(tmp_path, max_depth=5, deadline=0))


def test_lease_closes_when_parent_execs_at_same_pid():
    import subprocess
    outer = r"""
import os, subprocess, sys, time
r,w=os.pipe()
child="import os,time,sys; from penpal.hud.discovery_worker import _watch_lease; print('ready',flush=True); _watch_lease(int(sys.argv[1]),time.monotonic()+30,int(sys.argv[2]))"
p=subprocess.Popen([sys.executable,"-c",child,str(os.getpid()),str(r)],stdout=subprocess.PIPE,text=True,start_new_session=True,pass_fds=(r,))
assert p.stdout.readline().strip()=="ready"
os.close(r)
os.execv(sys.executable,[sys.executable,"-c", "import os,time; assert os.getpid()=="+str(os.getpid())+"; time.sleep(.8); pid="+str(p.pid)+"; _,state=os.waitpid(pid,os.WNOHANG); assert os.waitstatus_to_exitcode(state)==-9"])
"""
    subprocess.run([sys.executable, "-c", outer], timeout=6, check=True)

def test_exited_leader_does_not_leave_running_descendant(tmp_path):
    import time
    from penpal.hud.discovery_worker import discover_bounded
    marker = tmp_path / "descendant-survived"
    program = "import time,sys; time.sleep(1.5); open(sys.argv[1], 'w').write('alive')"
    leader = (
        "import subprocess,sys; "
        "subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2]]); "
        "print('{\"complete\":true,\"rows\":[]}', flush=True)"
    )
    result = discover_bounded(False, lambda: False, pressure=lambda: 70, seconds=5,
                              command=[sys.executable, "-c", leader, program, str(marker)])
    assert result.state == "fresh"
    time.sleep(1.6)
    assert not marker.exists()
