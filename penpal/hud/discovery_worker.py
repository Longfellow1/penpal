"""A disposable, bounded worker for broad HUD discovery, never the ingestion daemon."""
from dataclasses import asdict
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time

from penpal.hud.candidate_discovery import ScanResult

_MAX_OUTPUT = 4 * 1024 * 1024
_AUTO_SECONDS = 60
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


def _stop_owned(process):
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    # Do not advertise a completed/cancelled generation before its process is reaped.
    process.wait()


def discover_bounded(manual, cancelled, *, pressure=_memory_free_pct,
                     clock=time.monotonic, seconds=None, command=None):
    from penpal.hud.approval_window import PendingCandidateRow
    from penpal.sources.discoverers import CandidateSource

    pct = pressure()
    if cancelled() or pct is None or pct < _MIN_START_PCT:
        return ScanResult(state="deferred", detail="pressure")
    deadline = clock() + (seconds if seconds is not None else (_MANUAL_SECONDS if manual else _AUTO_SECONDS))
    argv = command or [sys.executable, "-m", "penpal.hud.discovery_worker",
                       str(os.getpid()), str(max(1, deadline - clock()))]
    with tempfile.TemporaryFile() as output:
        try:
            p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=output,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            return ScanResult(state="error", detail="start")
        try:
            while p.poll() is None:
                if cancelled():
                    return ScanResult(state="deferred", detail="cancelled")
                if clock() >= deadline:
                    return ScanResult(state="deferred", detail="deadline")
                pct = pressure()
                if pct is None or pct < _MIN_RUN_PCT:
                    return ScanResult(state="deferred", detail="pressure")
                if os.fstat(output.fileno()).st_size > _MAX_OUTPUT:
                    return ScanResult(state="deferred", detail="size")
                try:
                    p.wait(timeout=min(1, max(0, deadline - clock())))
                except subprocess.TimeoutExpired:
                    pass
            if cancelled():
                return ScanResult(state="deferred", detail="cancelled")
            if p.returncode:
                return ScanResult(state="error", detail="scan")
            if clock() > deadline or os.fstat(output.fileno()).st_size > _MAX_OUTPUT:
                return ScanResult(state="deferred", detail="budget")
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


def _main():
    if len(sys.argv) != 3 or os.getpgrp() != os.getpid():
        raise SystemExit("Use the isolated discovery supervisor")
    parent, seconds = int(sys.argv[1]), float(sys.argv[2])
    until = time.monotonic() + min(seconds, _MANUAL_SECONDS)
    def watch_parent():
        while os.getppid() == parent and time.monotonic() < until:
            time.sleep(0.25)
        os.killpg(os.getpgrp(), signal.SIGKILL)
    threading.Thread(target=watch_parent, name="discovery-watchdog", daemon=True).start()
    from penpal.hud.approval_window import list_pending_candidates
    from penpal.sources.registry import discover_all
    os.nice(10)
    rows = list_pending_candidates(discover_all_fn=lambda: discover_all(strict=True))
    print(json.dumps({"complete": True, "rows": [asdict(row) for row in rows]}, ensure_ascii=False))


if __name__ == "__main__":
    _main()
