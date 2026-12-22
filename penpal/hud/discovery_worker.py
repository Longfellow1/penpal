"""A disposable, bounded worker for broad HUD discovery, never the ingestion daemon."""
from dataclasses import asdict
import json
import os
import re
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time

from penpal.hud.candidate_discovery import ScanResult

_MAX_OUTPUT = 4 * 1024 * 1024
_AUTO_SECONDS = 60
_MAX_GROUP_RSS_KIB = 256 * 1024
_MAX_ROWS = 1000
_MANUAL_SECONDS = 120
_MIN_START_PCT = 45
_MIN_RUN_PCT = 40


def _memory_free_pct():
    try:
        data = subprocess.check_output(
            ["/usr/bin/memory_pressure", "-Q"], text=True, timeout=2,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"free percentage:\s*(\d+)%", data)
    return int(match[1]) if match else None


def discovery_fingerprint():
    from penpal.foundation.approval_store import ApprovalStore
    from penpal.utils.paths import get_config_path, get_data_dir
    states = []
    for path in (ApprovalStore().path, get_config_path(), get_data_dir() / "cleaning.toml"):
        try:
            info = path.stat()
            states.append((info.st_ino, info.st_mtime_ns, info.st_size))
        except OSError as exc:
            states.append((exc.errno,))
    return tuple(states)


def _wait_without_reaping(process):
    return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)


def _stop_owned(process):
    # The leader PID is still reserved because we observed it via WNOWAIT, never poll()/wait().
    # Kill the group even after the leader exits, then reap the leader.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def _group_rss(pid):
    try:
        data = subprocess.check_output(
            ["/bin/ps", "-axo", "pgid=,rss="], text=True, timeout=2,
            stderr=subprocess.DEVNULL,
        )
        return sum(int(rss) for pgid, rss in (line.split() for line in data.splitlines())
                   if int(pgid) == pid)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def discover_bounded(manual, cancelled, *, pressure=_memory_free_pct,
                     clock=time.monotonic, seconds=None, command=None):
    from penpal.hud.approval_window import PendingCandidateRow
    from penpal.sources.discoverers import CandidateSource

    pct = pressure()
    if cancelled() or pct is None or pct < _MIN_START_PCT:
        return ScanResult(state="deferred", detail="pressure")
    deadline = clock() + (seconds if seconds is not None else (_MANUAL_SECONDS if manual else _AUTO_SECONDS))
    if not hasattr(os, "waitid"):
        return ScanResult(state="deferred", detail="supervision")
    lease_read, lease_write = os.pipe()
    try:
        with tempfile.TemporaryFile() as output:
            argv = command or [sys.executable, "-m", "penpal.hud.discovery_worker",
                               str(os.getpid()), str(max(1, deadline - clock())), str(lease_read)]
            try:
                p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=output,
                                     stderr=subprocess.DEVNULL, start_new_session=True,
                                     pass_fds=(lease_read,))
            except OSError:
                return ScanResult(state="error", detail="start")
            try:
                while (exit_state := _wait_without_reaping(p)) is None:
                    if cancelled():
                        return ScanResult(state="deferred", detail="cancelled")
                    if clock() >= deadline:
                        return ScanResult(state="deferred", detail="deadline")
                    pct = pressure()
                    rss = _group_rss(p.pid)
                    if pct is None or pct < _MIN_RUN_PCT or rss is None or rss > _MAX_GROUP_RSS_KIB:
                        return ScanResult(state="deferred", detail="pressure")
                    if os.fstat(output.fileno()).st_size > _MAX_OUTPUT:
                        return ScanResult(state="deferred", detail="size")
                    time.sleep(min(0.25, max(0, deadline - clock())))
                if cancelled():
                    return ScanResult(state="deferred", detail="cancelled")
                if clock() >= deadline or os.fstat(output.fileno()).st_size > _MAX_OUTPUT:
                    return ScanResult(state="deferred", detail="budget")
                if exit_state.si_code != os.CLD_EXITED:
                    return ScanResult(state="deferred", detail="interrupted")
                if exit_state.si_status:
                    return ScanResult(state="error", detail="scan")
                output.seek(0)
                payload = json.loads(output.read(_MAX_OUTPUT + 1))
                if not payload.get("complete"):
                    return ScanResult(state="deferred", detail="partial")
                rows = tuple(PendingCandidateRow(x["candidate_id"], CandidateSource(**x["candidate"]))
                             for x in payload["rows"])
                return ScanResult(rows=rows)
            except (ValueError, TypeError, KeyError, OSError):
                return ScanResult(state="error", detail="result")
            finally:
                _stop_owned(p)
    finally:
        os.close(lease_read)
        os.close(lease_write)


def _watch_lease(parent, until, lease):
    while os.getppid() == parent and time.monotonic() < until:
        readable, _, _ = select.select([lease], [], [], 0.25)
        if readable and not os.read(lease, 1):
            break  # Parent exited or exec'ed even if its PID did not change.
    os.killpg(os.getpgrp(), signal.SIGKILL)


def _main():
    if len(sys.argv) != 4 or os.getpgrp() != os.getpid():
        raise SystemExit("Use the isolated discovery supervisor")
    parent, seconds, lease = int(sys.argv[1]), float(sys.argv[2]), int(sys.argv[3])
    os.set_inheritable(lease, False)
    until = time.monotonic() + min(seconds, _MANUAL_SECONDS)
    threading.Thread(target=_watch_lease, args=(parent, until, lease),
                     name="discovery-watchdog", daemon=True).start()
    from penpal.hud.approval_window import list_pending_candidates
    from penpal.sources.discovery_budget import IncompleteDiscovery, discovery_budget
    from penpal.sources.registry import discover_all
    os.nice(10)
    try:
        with discovery_budget(20_000):
            rows = list_pending_candidates(discover_all_fn=lambda: discover_all(strict=True),
                                           strict_approvals=True)
        if len(rows) > _MAX_ROWS:
            raise IncompleteDiscovery("too many candidates")
        print('{"complete":true,"rows":[', end="")
        for index, row in enumerate(rows):
            if index:
                print(",", end="")
            print(json.dumps(asdict(row), ensure_ascii=False), end="")
        print("]}")
    except IncompleteDiscovery:
        print('{"complete":false}')


if __name__ == "__main__":
    _main()
