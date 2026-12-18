"""How much memory a Penpal process holds, and when that is too much.

On macOS the figure is the process's physical footprint, the number Activity Monitor shows in its
Memory column, read with ``proc_pid_rusage``. Elsewhere (Linux CI) it is the resident set from /proc.

The daemon samples itself once a minute. Above ``MEMORY_WARN_MB`` the status (HUD, doctor) says so and
names Penpal; above ``MEMORY_RESTART_MB`` the daemon restarts itself in place, so a leak costs a restart
instead of a slow Mac that nobody can trace back to Penpal.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic

# A healthy daemon stays well under 300 MB. These leave room for a large first import.
MEMORY_WARN_MB = 800
MEMORY_RESTART_MB = 1536
# How long a self-restart stays visible in the status after it happened.
MEMORY_RESTART_NOTICE_SEC = 24 * 3600

_RUSAGE_INFO_V2 = 2
_MB = 1024 * 1024


class _RusageInfoV2(ctypes.Structure):
    _fields_ = [("ri_uuid", ctypes.c_uint8 * 16)] + [
        (name, ctypes.c_uint64)
        for name in (
            "ri_user_time", "ri_system_time", "ri_pkg_idle_wkups", "ri_interrupt_wkups", "ri_pageins",
            "ri_wired_size", "ri_resident_size", "ri_phys_footprint", "ri_proc_start_abstime",
            "ri_proc_exit_abstime", "ri_child_user_time", "ri_child_system_time", "ri_child_pkg_idle_wkups",
            "ri_child_interrupt_wkups", "ri_child_pageins", "ri_child_elapsed_abstime",
            "ri_diskio_bytesread", "ri_diskio_byteswritten",
        )
    ]


def _macos_footprint_bytes(pid: int) -> int | None:
    path = ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib"
    try:
        libproc = ctypes.CDLL(path, use_errno=True)
        proc_pid_rusage = libproc.proc_pid_rusage
    except (OSError, AttributeError):
        return None
    proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    proc_pid_rusage.restype = ctypes.c_int
    info = _RusageInfoV2()
    if proc_pid_rusage(pid, _RUSAGE_INFO_V2, ctypes.byref(info)) != 0:
        return None
    return int(info.ri_phys_footprint or info.ri_resident_size) or None


def _proc_statm_bytes(pid: int) -> int | None:
    try:
        fields = Path(f"/proc/{pid}/statm").read_text().split()
        return int(fields[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        return None


def resident_mb(pid: int | None = None) -> int | None:
    """Memory held by `pid` (default: this process) in MB, or None when it cannot be read."""
    pid = os.getpid() if pid is None else pid
    value = _macos_footprint_bytes(pid) if sys.platform == "darwin" else _proc_statm_bytes(pid)
    return None if value is None else max(1, round(value / _MB))


def over_restart_limit(mb: int | None, limit_mb: int = MEMORY_RESTART_MB) -> bool:
    return mb is not None and mb >= limit_mb


def over_warn_limit(mb: int | None, limit_mb: int = MEMORY_WARN_MB) -> bool:
    return mb is not None and mb >= limit_mb


# A restart the guard made within this window counts as recent: the guard will not restart again,
# so a daemon whose baseline is simply large cannot fall into a restart loop.
MEMORY_RESTART_COOLDOWN_SEC = 3600
MEMORY_SAMPLE_INTERVAL_SEC = 60.0
# Consecutive samples over the limit before restarting, so one spike is not enough.
MEMORY_RESTART_SAMPLES = 2


class MemoryGuard:
    """Samples the daemon's memory once per interval and says when to restart.

    ``check`` returns the MB figure when a restart is due, otherwise None. ``last_mb`` holds the
    latest sample for the runtime record.
    """

    def __init__(
        self,
        sampler: Callable[[], int | None] = resident_mb,
        *,
        interval_sec: float = MEMORY_SAMPLE_INTERVAL_SEC,
        limit_mb: int = MEMORY_RESTART_MB,
        restarted_at: str | None = None,
        wall_now: datetime | None = None,
        monotonic_now: float | None = None,
    ) -> None:
        self._sampler = sampler
        self._interval = interval_sec
        self._limit = limit_mb
        age = seconds_since(restarted_at, wall_now)
        self._hold_until = None
        if age is not None and 0 <= age < MEMORY_RESTART_COOLDOWN_SEC:
            # Read wall time only once. A clock change after startup must not move this deadline.
            start = monotonic() if monotonic_now is None else monotonic_now
            self._hold_until = start + MEMORY_RESTART_COOLDOWN_SEC - age
        self._next_at: float | None = None
        self._over = 0
        self.last_mb: int | None = None

    def check(self, now_mono: float) -> int | None:
        if self._next_at is not None and now_mono < self._next_at:
            return None
        self._next_at = now_mono + self._interval
        mb = self._sampler()
        self.last_mb = mb
        if self._hold_until is not None and now_mono < self._hold_until:
            self._over = 0
            return None
        if not over_restart_limit(mb, self._limit):
            self._over = 0
            return None
        self._over += 1
        if self._over < MEMORY_RESTART_SAMPLES:
            return None
        return mb


def restart_note_path() -> Path:
    from penpal.utils.paths import get_run_dir

    return get_run_dir() / "memory-restart.json"


def write_restart_note(mb: int, at: datetime | None = None) -> None:
    """Left by the daemon just before a memory restart; the next daemon puts it in its record."""
    path = restart_note_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    when = (at or datetime.now(timezone.utc)).isoformat()
    path.write_text(json.dumps({"at": when, "mb": int(mb)}), encoding="utf-8")


def take_restart_note() -> tuple[str, int] | None:
    """Read and remove the note. Returns (ISO time, MB) or None."""
    path = restart_note_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, ValueError):
        raw = None
    path.unlink(missing_ok=True)
    if not isinstance(raw, dict):
        return None
    at, mb = raw.get("at"), raw.get("mb")
    if not isinstance(at, str) or not isinstance(mb, int) or isinstance(mb, bool) or mb <= 0:
        return None
    return at, mb


def seconds_since(iso_time: str | None, now: datetime | None = None) -> float | None:
    if not iso_time:
        return None
    try:
        then = datetime.fromisoformat(iso_time)
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return ((now or datetime.now(timezone.utc)) - then).total_seconds()


def restarted_recently(iso_time: str | None, now: datetime | None = None) -> bool:
    age = seconds_since(iso_time, now)
    return age is not None and 0 <= age < MEMORY_RESTART_COOLDOWN_SEC


# All `penpal mcp serve` processes together. Eight healthy hosts stay well under this.
MCP_MEMORY_WARN_MB = 1600
_MCP_SERVE = re.compile(r"\bpenpal\b.*\bmcp\s+serve\b")


def penpal_mcp_pids(ps_output: str | None = None) -> list[int]:
    """PIDs of this user's `penpal mcp serve` processes (one per connected AI tool session)."""
    if ps_output is None:
        try:
            ps_output = subprocess.run(
                ["ps", "-x", "-o", "pid=,command="], capture_output=True, text=True, timeout=5, check=False,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return []
    pids: list[int] = []
    for line in ps_output.splitlines():
        head, _, command = line.strip().partition(" ")
        if head.isdecimal() and _MCP_SERVE.search(command) and int(head) != os.getpid():
            pids.append(int(head))
    return pids


def mcp_memory(pids: list[int] | None = None,
               reader: Callable[[int], int | None] = resident_mb) -> tuple[int, int]:
    """(process count, total MB) for the `penpal mcp serve` processes."""
    pids = penpal_mcp_pids() if pids is None else pids
    figures = [mb for mb in (reader(pid) for pid in pids) if mb]
    return len(pids), sum(figures)
