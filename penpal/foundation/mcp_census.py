"""Positive, bounded MCP leaf telemetry. Registration is observability, never process authority.

Keep the legacy command-line memory summary separate until the census contract is adopted
by its consumers. A registered subtotal is not the total for all possible MCP clients.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
import ctypes
import ctypes.util
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
import uuid

from penpal.foundation.process_memory import _RusageInfoV2, _RUSAGE_INFO_V2
from penpal.utils.paths import get_data_dir

MAX_RECORD_BYTES = 2048
MAX_ENTRIES = 256
MAX_PRUNE = 8
MAX_SAMPLE_BYTES = 128 * 1024
HISTORY_CAP = 4 * 1024 * 1024
_NAME_RE = re.compile(r"[0-9a-f]{64}\.json\Z")
_BOOT_RE = re.compile(r"[0-9a-f]{64}\Z")
_BIRTH_RE = re.compile(r"[0-9]{1,32}\Z")
_HOUSEKEEPING = {".lock", "samples.jsonl", "samples.jsonl.1"}
_boot_cache: str | None = None


@dataclass(frozen=True)
class NativeSample:
    state: str  # ok / gone / unreadable
    birth: str | None = None
    footprint: int | None = None
    rss: int | None = None


def boot_token() -> str | None:
    global _boot_cache
    if _boot_cache is not None:
        return _boot_cache
    try:
        if sys.platform == "darwin":
            raw = subprocess.check_output(
                ["/usr/sbin/sysctl", "-n", "kern.boottime"], timeout=1
            ).decode("ascii")
            match = re.search(r"sec\s*=\s*(\d+)\s*,\s*usec\s*=\s*(\d+)", raw)
            if not match:
                return None
            raw = ":".join(match.groups())
        elif sys.platform.startswith("linux"):
            raw = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        else:
            return None
        if raw:
            _boot_cache = hashlib.sha256((sys.platform + ":" + raw).encode()).hexdigest()
        return _boot_cache
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


@lru_cache(maxsize=1)
def _rusage():
    try:
        lib = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib", use_errno=True)
        call = lib.proc_pid_rusage
        call.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        call.restype = ctypes.c_int
        return call
    except (OSError, AttributeError):
        return None


def native_sample(pid: int) -> NativeSample:
    if sys.platform == "darwin":
        call = _rusage()
        if call is None:
            return NativeSample("unreadable")
        info = _RusageInfoV2()
        ctypes.set_errno(0)
        if call(pid, _RUSAGE_INFO_V2, ctypes.byref(info)) != 0:
            return NativeSample("gone" if ctypes.get_errno() == errno.ESRCH else "unreadable")
        if not info.ri_proc_start_abstime:
            return NativeSample("unreadable")
        return NativeSample("ok", str(info.ri_proc_start_abstime),
                            int(info.ri_phys_footprint) or None, int(info.ri_resident_size) or None)
    if not sys.platform.startswith("linux"):
        return NativeSample("unreadable")
    try:
        root = Path(f"/proc/{pid}")
        fields = (root / "stat").read_text().rsplit(")", 1)[1].split()
        if fields[0] == "Z":
            return NativeSample("gone")
        birth = fields[19]  # stat field 22; comm may contain spaces and ')'
        if not _BIRTH_RE.fullmatch(birth):
            return NativeSample("unreadable")
        try:
            rss = int((root / "statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, IndexError):
            rss = None
        return NativeSample("ok", birth, None, rss if rss and rss > 0 else None)
    except FileNotFoundError:
        return NativeSample("gone")
    except (OSError, ValueError, IndexError):
        return NativeSample("unreadable")


def _safe_int(value, lo=0, hi=2**63-1):
    return type(value) is int and lo <= value <= hi


def _registry(data_dir: Path, *, create: bool) -> int:
    path = data_dir / "mcp-runtime"
    if create:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    s = os.fstat(fd)
    if s.st_uid != os.getuid() or stat.S_IMODE(s.st_mode) != 0o700:
        os.close(fd)
        raise PermissionError("unsafe MCP registry")
    return fd


def _safe_file(s, max_bytes=None) -> bool:
    return (stat.S_ISREG(s.st_mode) and s.st_uid == os.getuid() and s.st_nlink == 1
            and stat.S_IMODE(s.st_mode) == 0o600
            and (max_bytes is None or s.st_size <= max_bytes))


@contextmanager
def _mutation_lock(fd: int):
    lock = os.open(".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=fd)
    try:
        if not _safe_file(os.fstat(lock)):
            raise PermissionError("unsafe MCP registry lock")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(lock)


def _reject_duplicates(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _record_name(r):
    key = f"{r['boot']}:{r['pid']}:{r['birth']}".encode("ascii")
    return hashlib.sha256(key).hexdigest() + ".json"


def _read_record(fd: int, name: str) -> dict:
    if not _NAME_RE.fullmatch(name):
        raise ValueError("bad record name")
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as stream:
        if not _safe_file(os.fstat(stream.fileno()), MAX_RECORD_BYTES):
            raise ValueError("unsafe record")
        raw = stream.read(MAX_RECORD_BYTES + 1)
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("oversized record")
    r = json.loads(raw, object_pairs_hook=_reject_duplicates)
    fields = {"v", "pid", "birth", "boot", "generation", "nonce", "entered_ns"}
    if (type(r) is not dict or set(r) != fields or type(r["v"]) is not int or r["v"] != 1
            or not _safe_int(r["pid"], 1, 2**31-1) or not _safe_int(r["generation"], 0, 2**31-1)
            or not _safe_int(r["entered_ns"], 1)):
        raise ValueError("invalid record")
    if (not isinstance(r["birth"], str) or not _BIRTH_RE.fullmatch(r["birth"])
            or not isinstance(r["boot"], str) or not _BOOT_RE.fullmatch(r["boot"])
            or not isinstance(r["nonce"], str) or not re.fullmatch(r"[0-9a-f]{32}", r["nonce"])):
        raise ValueError("invalid identity")
    if _record_name(r) != name:
        raise ValueError("misbound record")
    return r


@dataclass
class Registration:
    fd: int
    name: str
    record: dict

    def close(self):
        if self.fd < 0:
            return
        fd, self.fd = self.fd, -1
        try:
            with _mutation_lock(fd):
                if _read_record(fd, self.name) == self.record:
                    os.unlink(self.name, dir_fd=fd)
        except (OSError, ValueError):
            pass
        finally:
            os.close(fd)


def register_mcp_leaf(generation: int, *, data_dir: Path | None = None,
                      probe=native_sample, boot_reader=boot_token) -> Registration | None:
    if not _safe_int(generation, 0, 2**31-1):
        return None
    fd = -1
    try:
        pid, boot = os.getpid(), boot_reader()
        a, b = probe(pid), probe(pid)
        if (not isinstance(boot, str) or not _BOOT_RE.fullmatch(boot) or a.state != "ok"
                or b.state != "ok" or a.birth != b.birth
                or not isinstance(a.birth, str) or not _BIRTH_RE.fullmatch(a.birth)):
            return None
        record = {"v": 1, "pid": pid, "birth": a.birth, "boot": boot, "generation": generation,
                  "nonce": uuid.uuid4().hex, "entered_ns": time.time_ns()}
        raw = json.dumps(record, separators=(",", ":")).encode()
        if len(raw) > MAX_RECORD_BYTES:
            return None
        fd = _registry(data_dir or get_data_dir(), create=True)
        name = _record_name(record)
        with _mutation_lock(fd):
            # One deterministic identity file per leaf. Same-birth exec replaces it,
            # and an older handle cannot unlink the new incarnation.
            tmp = "." + name + "." + record["nonce"] + ".tmp"
            try:
                with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                       0o600, dir_fd=fd), "wb") as stream:
                    stream.write(raw)
                os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
            finally:
                try:
                    os.unlink(tmp, dir_fd=fd)
                except FileNotFoundError:
                    pass
        handle = Registration(fd, name, record)
        fd = -1
        return handle
    except (OSError, ValueError, AttributeError, NotImplementedError):
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def _prune_stale(fd, records, boot, probe):
    """Remove only bounded identity metadata with positively rechecked staleness."""
    try:
        with _mutation_lock(fd):
            for name, r in records[:MAX_PRUNE]:
                try:
                    if _read_record(fd, name) != r:
                        continue
                    if r["boot"] == boot:
                        a, b = probe(r["pid"]), probe(r["pid"])
                        def stale(s):
                            return s.state == "gone" or (s.state == "ok" and s.birth != r["birth"])
                        if not (stale(a) and stale(b)):
                            continue
                    os.unlink(name, dir_fd=fd)
                except (OSError, ValueError, AttributeError):
                    continue
    except OSError:
        return


def _scan_registry(fd):
    """One bounded inventory snapshot under the same lock as registration mutation."""
    records, unknown = [], []
    status = "ok"
    with _mutation_lock(fd):
        with os.scandir(fd) as entries:
            for ix, entry in enumerate(entries):
                if ix >= MAX_ENTRIES:
                    status = "entry_cap"
                    break
                try:
                    if entry.name in _HOUSEKEEPING:
                        if not _safe_file(entry.stat(follow_symlinks=False)):
                            raise ValueError("unsafe housekeeping")
                        continue
                    records.append((entry.name, _read_record(fd, entry.name)))
                except (OSError, ValueError):
                    unknown.append({"state": "unreadable_record"})
    return sorted(records, key=lambda item: item[0]), unknown, status


def sample_registered_mcp(data_dir: Path | None = None, *, probe=native_sample,
                          boot_reader=boot_token, prune_stale=False) -> dict:
    """Point-sample of registered identities only; no inference about unregistered hosts."""
    observations, records, stale_records = [], [], []
    inventory_complete = True
    boot = boot_reader()
    status = "ok"
    if not isinstance(boot, str) or not _BOOT_RE.fullmatch(boot):
        boot = None
        inventory_complete, status = False, "boot_identity_unknown"
    fd = -1
    try:
        fd = _registry(data_dir or get_data_dir(), create=False)
        records, bad_records, scan_status = _scan_registry(fd)
        observations.extend(bad_records)
        if scan_status != "ok":
            inventory_complete, status = False, scan_status
        if bad_records:
            inventory_complete = False
        for name, r in sorted(records, key=lambda item: item[0]):
            row = {"identity": name[:-5], "pid": r["pid"], "generation": r["generation"]}
            try:
                if not boot:
                    observations.append(dict(row, state="unreadable"))
                    continue
                if r["boot"] != boot:
                    observations.append(dict(row, state="stale"))
                    stale_records.append((name, r))
                    continue
                before = probe(r["pid"])
                if before.state == "gone" or (before.state == "ok" and before.birth != r["birth"]):
                    observations.append(dict(row, state="stale"))
                    stale_records.append((name, r))
                    continue
                if before.state != "ok":
                    observations.append(dict(row, state="unreadable"))
                    continue
                mid, after = probe(r["pid"]), probe(r["pid"])
                if any(s.state == "gone" or (s.state == "ok" and s.birth != r["birth"]) for s in (mid, after)):
                    observations.append(dict(row, state="changed_during_read"))
                    continue
                if any(s.state != "ok" for s in (mid, after)):
                    observations.append(dict(row, state="unreadable"))
                    continue
                # If same-PID exec replaced the registration during the read, it is
                # a different generation; do not attribute this sample to the old.
                if _read_record(fd, name) != r:
                    observations.append(dict(row, state="changed_during_read"))
                    continue
                if _safe_int(mid.footprint, 1):
                    observations.append(dict(row, state="footprint", bytes=mid.footprint))
                elif _safe_int(mid.rss, 1):
                    observations.append(dict(row, state="rss", bytes=mid.rss))
                else:
                    observations.append(dict(row, state="alive_unmeasured"))
            except (OSError, ValueError, AttributeError):
                observations.append(dict(row, state="unreadable"))
        if inventory_complete:
            try:
                later, later_bad, later_status = _scan_registry(fd)
                if later != records or later_bad or later_status != "ok":
                    inventory_complete, status = False, "registry_changed_during_sample"
            except BlockingIOError:
                inventory_complete, status = False, "registry_busy_during_recheck"
        if prune_stale and boot:
            _prune_stale(fd, stale_records, boot, probe)
    except BlockingIOError:
        inventory_complete, status = False, "registry_busy"
    except FileNotFoundError:
        inventory_complete, status = False, "not_instrumented"
    except (OSError, ValueError, AttributeError, NotImplementedError):
        inventory_complete, status = False, "registry_unavailable"
    finally:
        if fd >= 0:
            os.close(fd)
    footprint = [r for r in observations if r["state"] == "footprint"]
    rss = [r for r in observations if r["state"] == "rss"]
    unknown = sum(r["state"] not in ("footprint", "rss", "stale") for r in observations)
    completed = inventory_complete and boot is not None and not unknown and not rss
    return {
        "status": status, "inventory_complete": inventory_complete,
        "registered_identity_count": len(records),
        "verified_alive_count": len(footprint) + len(rss) + sum(r["state"] == "alive_unmeasured" for r in observations),
        "measured_footprint_count": len(footprint), "measured_footprint_bytes": sum(r["bytes"] for r in footprint),
        "measured_rss_count": len(rss), "measured_rss_only_bytes": sum(r["bytes"] for r in rss),
        "unknown_count": unknown, "stale_count": sum(r["state"] == "stale" for r in observations),
        "registered_footprint_complete": completed, "all_mcp_exact": False,
        "observations": observations,
    }


def append_census_sample(payload: dict, data_dir: Path | None = None) -> bool:
    """Bounded metadata-only history; rotate only the two owned telemetry filenames."""
    raw = (json.dumps(payload, separators=(",", ":"), allow_nan=False) + "\n").encode()
    if len(raw) > MAX_SAMPLE_BYTES:
        return False
    fd = -1
    try:
        fd = _registry(data_dir or get_data_dir(), create=True)
        with _mutation_lock(fd):
            target = "samples.jsonl"
            try:
                s = os.stat(target, dir_fd=fd, follow_symlinks=False)
                if not _safe_file(s):
                    return False
                if s.st_size + len(raw) > HISTORY_CAP:
                    backup = target + ".1"
                    try:
                        if not _safe_file(os.stat(backup, dir_fd=fd, follow_symlinks=False)):
                            return False
                    except FileNotFoundError:
                        pass
                    os.replace(target, backup, src_dir_fd=fd, dst_dir_fd=fd)
            except FileNotFoundError:
                pass
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(target, flags, 0o600, dir_fd=fd), "ab") as stream:
                if not _safe_file(os.fstat(stream.fileno())):
                    return False
                stream.write(raw)
            return True
    except (OSError, ValueError, NotImplementedError):
        return False
    finally:
        if fd >= 0:
            os.close(fd)


def latest_census_sample(data_dir: Path | None = None) -> dict | None:
    """Read only a bounded tail, not the historical time series, for doctor output."""
    fd = -1
    try:
        fd = _registry(data_dir or get_data_dir(), create=False)
        with os.fdopen(os.open("samples.jsonl", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                               dir_fd=fd), "rb") as stream:
            s = os.fstat(stream.fileno())
            if not _safe_file(s, HISTORY_CAP):
                return None
            stream.seek(max(0, s.st_size - MAX_SAMPLE_BYTES - 1))
            tail = stream.read(MAX_SAMPLE_BYTES + 1).splitlines()
            if not tail:
                return None
            item = json.loads(tail[-1], object_pairs_hook=_reject_duplicates)
            return item if type(item) is dict else None
    except (OSError, ValueError, NotImplementedError):
        return None
    finally:
        if fd >= 0:
            os.close(fd)
