"""Penpal must notice when it holds too much memory, say so by name, and restart itself.

The user saw a slow Mac and had no way to tell Penpal was the cause. These tests pin the three
outputs of the memory guard: the daemon's own sample in the runtime record, the status issue that
names Penpal, and the in-place self-restart that is visible afterwards.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from penpal import __version__
from penpal.foundation import process_memory as pm
from penpal.foundation.runtime_identity import RuntimeIdentity
from penpal.foundation.runtime_record import Component, Progress, RuntimeRecord, read_record, write_record
from penpal.runtime import RuntimeState, evaluate
from penpal.store.migrations import SCHEMA_VERSION
import importlib

EVALUATOR = importlib.import_module("penpal.runtime.evaluate")
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
START = "Wed Dec 16 08:00:00 2026"
PID = 4242


@pytest.fixture(autouse=True)
def temporary_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    return home


def _record(**extra) -> RuntimeRecord:
    return RuntimeRecord(
        generation="g1", pid=PID, process_start_time=START, version=__version__,
        code_fingerprint="code", config_fingerprint="config", database_schema_version=SCHEMA_VERSION,
        started_at=(NOW - timedelta(hours=1)).isoformat(), written_at=NOW.isoformat(),
        progress={"core_loop": Progress(5, NOW.isoformat())},
        components={"storage": Component("running")}, **extra,
    )


def _evaluate(record, monkeypatch):
    monkeypatch.setattr(EVALUATOR, "process_start_time", lambda _pid: START)
    identity = RuntimeIdentity("code", __version__, "config", SCHEMA_VERSION, SCHEMA_VERSION)
    return evaluate(
        now=NOW, record_reader=lambda: record,
        launchd_probe=lambda: {"loaded": True, "pid": PID, "last_exit": None},
        identity_reader=lambda: identity, paused_reader=lambda: False,
        wake_time_reader=lambda: None, hud_record_reader=lambda: None,
    )


# --- runtime record carries the daemon's own memory figures -------------------------------------

def test_record_round_trips_memory_fields(tmp_path):
    path = tmp_path / "daemon.json"
    record = _record(resident_mb=912, memory_restarted_at=NOW.isoformat(), memory_restarted_mb=1610)
    write_record(record, path)
    assert read_record(path) == record


def test_record_without_memory_fields_still_reads(tmp_path):
    path = tmp_path / "daemon.json"
    write_record(_record(), path)
    raw = json.loads(path.read_text())
    for key in ("resident_mb", "memory_restarted_at", "memory_restarted_mb"):
        raw.pop(key, None)
    path.write_text(json.dumps(raw))
    loaded = read_record(path)
    assert loaded is not None
    assert (loaded.resident_mb, loaded.memory_restarted_at, loaded.memory_restarted_mb) == (0, "", 0)


def test_record_with_garbage_memory_fields_keeps_the_rest(tmp_path):
    path = tmp_path / "daemon.json"
    write_record(_record(), path)
    raw = json.loads(path.read_text())
    raw.update(resident_mb="lots", memory_restarted_at=7, memory_restarted_mb=-3)
    path.write_text(json.dumps(raw))
    loaded = read_record(path)
    assert loaded is not None and loaded.pid == PID
    assert (loaded.resident_mb, loaded.memory_restarted_at, loaded.memory_restarted_mb) == (0, "", 0)


# --- the status names Penpal when it holds too much memory ---------------------------------------

def test_high_memory_is_a_named_warning_but_not_a_new_state(monkeypatch):
    status = _evaluate(_record(resident_mb=pm.MEMORY_WARN_MB + 100), monkeypatch)
    assert status.state is RuntimeState.RUNNING
    issue = next(i for i in status.issues if i.code == "memory.high")
    assert issue.severity == "warning"
    assert "Penpal" in issue.message_zh and str(pm.MEMORY_WARN_MB + 100) in issue.message_zh
    assert "Penpal" in issue.message_en and issue.fix_command == "penpal restart"


def test_normal_memory_raises_nothing(monkeypatch):
    status = _evaluate(_record(resident_mb=180), monkeypatch)
    assert not [i for i in status.issues if i.component == "memory"]


def test_recent_self_restart_is_reported(monkeypatch):
    status = _evaluate(_record(resident_mb=150, memory_restarted_at=(NOW - timedelta(hours=2)).isoformat(),
                               memory_restarted_mb=1700), monkeypatch)
    issue = next(i for i in status.issues if i.code == "memory.restarted")
    assert "1700" in issue.message_zh and "Penpal" in issue.message_zh


def test_old_self_restart_is_not_reported(monkeypatch):
    old = (NOW - timedelta(seconds=pm.MEMORY_RESTART_NOTICE_SEC + 60)).isoformat()
    status = _evaluate(_record(resident_mb=150, memory_restarted_at=old, memory_restarted_mb=1700), monkeypatch)
    assert not [i for i in status.issues if i.code == "memory.restarted"]


def test_high_memory_shows_in_the_menu_bar_panel_with_a_restart(monkeypatch):
    from penpal.hud import viewmodel
    from penpal.services.repair import is_fixable_in_hud

    status = _evaluate(_record(resident_mb=1200), monkeypatch)
    snap = viewmodel.Snapshot.__new__(viewmodel.Snapshot)
    for name, value in (("read_error", None), ("runtime_status", status), ("perm_issues", []), ("sources", [])):
        object.__setattr__(snap, name, value)
    rows = viewmodel.alerts(snap)
    assert any("1200" in str(row) and tone == "amber" for tone, row in rows)
    assert is_fixable_in_hud("memory.high")
    assert not is_fixable_in_hud("memory.restarted")


# --- the guard decides when to restart -----------------------------------------------------------

def _guard(samples, **kw):
    values = iter(samples)
    return pm.MemoryGuard(sampler=lambda: next(values), **kw)


def test_guard_samples_once_per_interval():
    calls = []
    guard = pm.MemoryGuard(sampler=lambda: calls.append(1) or 100, interval_sec=60)
    for t in (0, 10, 59, 60, 61):
        guard.check(t)
    assert len(calls) == 2
    assert guard.last_mb == 100


def test_guard_restarts_after_two_samples_over_the_limit():
    limit = pm.MEMORY_RESTART_MB
    guard = _guard([limit + 10, limit + 20], interval_sec=1)
    assert guard.check(0) is None          # one spike is not enough
    assert guard.check(1) == limit + 20


def test_guard_forgets_a_spike_that_went_away():
    limit = pm.MEMORY_RESTART_MB
    guard = _guard([limit + 10, 300, limit + 10], interval_sec=1)
    assert [guard.check(t) for t in (0, 1, 2)] == [None, None, None]


def test_guard_does_not_restart_again_soon_after_a_memory_restart():
    limit = pm.MEMORY_RESTART_MB
    guard = _guard([limit + 10] * 4, interval_sec=1, restarted_at=NOW.isoformat(), wall_now=NOW, monotonic_now=0)
    assert [guard.check(t) for t in range(4)] == [None] * 4


def test_guard_ignores_unreadable_samples():
    guard = _guard([None, None], interval_sec=1)
    assert guard.check(0) is None and guard.check(1) is None and guard.last_mb is None


# --- the restart leaves a note the next process picks up -----------------------------------------

def test_restart_note_round_trip_is_consumed_once():
    pm.write_restart_note(1700, at=NOW)
    note = pm.take_restart_note()
    assert note == (NOW.isoformat(), 1700)
    assert pm.take_restart_note() is None


def test_unreadable_restart_note_is_dropped():
    path = pm.restart_note_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json")
    assert pm.take_restart_note() is None
    assert not path.exists()


def test_restarted_recently_reads_the_previous_note_time():
    assert pm.restarted_recently(None, now=NOW) is False
    assert pm.restarted_recently((NOW - timedelta(minutes=10)).isoformat(), now=NOW) is True
    assert pm.restarted_recently((NOW - timedelta(hours=2)).isoformat(), now=NOW) is False


def test_resident_mb_reads_this_process():
    mb = pm.resident_mb()
    assert mb is None or 1 <= mb < 100_000
    assert pm.resident_mb(os.getpid()) is not None or mb is None


# --- the daemon loop wiring ----------------------------------------------------------------------

class _FakeManager:
    def __init__(self):
        self.mb = None

    def set_resident_mb(self, mb):
        self.mb = mb


def test_daemon_check_feeds_the_record_and_leaves_a_note_before_restarting():
    from penpal import app

    limit = pm.MEMORY_RESTART_MB
    manager = _FakeManager()
    guard = _guard([400, limit + 5, limit + 50], interval_sec=1)
    assert app._check_memory(guard, manager, 0) is None and manager.mb == 400
    assert app._check_memory(guard, manager, 1) is None and manager.mb == limit + 5
    assert pm.take_restart_note() is None
    assert app._check_memory(guard, manager, 2) == limit + 50
    note = pm.take_restart_note()
    assert note is not None and note[1] == limit + 50


def test_new_daemon_record_carries_the_restart_note(tmp_path):
    from penpal.capture import manager_runtime

    pm.write_restart_note(1700, at=NOW)

    class _Manager:
        def __init__(self):
            self._runtime_progress = {}
            self._runtime_identity = RuntimeIdentity("code", __version__, "config", SCHEMA_VERSION, SCHEMA_VERSION)
            self._runtime_record = None
            self.config = None
            self.written = []

        def _write_runtime_record(self, force=False):
            self.written.append(self._runtime_record)

    manager = _Manager()
    manager_runtime.initialize_runtime_record(manager, NOW.isoformat())
    assert manager._runtime_record.memory_restarted_at == NOW.isoformat()
    assert manager._runtime_record.memory_restarted_mb == 1700
    assert pm.take_restart_note() is None


# --- MCP servers: one per connected AI tool session ----------------------------------------------

PS = """  101 /opt/homebrew/bin/python3 /opt/homebrew/bin/penpal mcp serve
  102 /Users/me/.local/bin/penpal mcp serve --client codex
  103 /opt/homebrew/bin/penpal serve
  104 vim penpal-notes.md
  105 node /Users/me/mcp/other-server serve
"""


def test_finds_only_penpal_mcp_servers():
    assert pm.penpal_mcp_pids(PS) == [101, 102]


def test_mcp_memory_sums_readable_processes():
    figures = {101: 900, 102: None, 103: 50}
    assert pm.mcp_memory([101, 102], reader=figures.get) == (2, 900)


def test_many_heavy_mcp_servers_are_named_in_the_status(monkeypatch):
    status = _evaluate(_record(resident_mb=150, mcp_processes=8, mcp_resident_mb=pm.MCP_MEMORY_WARN_MB + 400),
                       monkeypatch)
    issue = next(i for i in status.issues if i.code == "memory.mcp_high")
    assert "8" in issue.message_zh and "penpal mcp serve" in issue.message_zh
    assert str(pm.MCP_MEMORY_WARN_MB + 400) in issue.message_zh


def test_light_mcp_servers_raise_nothing(monkeypatch):
    status = _evaluate(_record(resident_mb=150, mcp_processes=8, mcp_resident_mb=640), monkeypatch)
    assert not [i for i in status.issues if i.component == "memory"]


def test_daemon_records_mcp_memory(monkeypatch):
    from penpal import app

    monkeypatch.setattr(app, "mcp_memory", lambda: (3, 450))
    manager = type("M", (), {"set_mcp_memory": lambda self, n, mb: setattr(self, "got", (n, mb))})()
    app._sample_mcp_memory(manager, pm.MemoryGuard(sampler=lambda: 100))
    assert manager.got == (3, 450)


def test_guard_rearms_after_restart_cooldown():
    limit = pm.MEMORY_RESTART_MB
    previous = NOW - timedelta(minutes=50)
    guard = _guard([limit + 10] * 4, interval_sec=1, restarted_at=previous.isoformat(),
                   wall_now=NOW, monotonic_now=100)
    assert guard.check(100) is None
    assert guard.check(699) is None
    assert guard.check(700) is None
    assert guard.check(701) == limit + 10


def test_daemon_identity_reload_preserves_memory_restart_cooldown():
    from penpal.capture import manager_runtime

    restart_at = NOW - timedelta(minutes=50)
    pm.write_restart_note(1700, at=restart_at)

    class Manager:
        _runtime_identity = RuntimeIdentity("code", __version__, "config", SCHEMA_VERSION, SCHEMA_VERSION)

        def __init__(self):
            self._runtime_progress = {}

        def _write_runtime_record(self, force=False):
            write_record(self._runtime_record)

    first = Manager()
    manager_runtime.initialize_runtime_record(first, restart_at.isoformat())
    assert not pm.restart_note_path().exists()  # the original memory restart note was consumed

    reloaded = Manager()
    manager_runtime.initialize_runtime_record(reloaded, NOW.isoformat())
    record = reloaded._runtime_record
    assert record.generation != first._runtime_record.generation
    assert (record.memory_restarted_at, record.memory_restarted_mb) == (restart_at.isoformat(), 1700)
    guard = _guard([1700] * 4, interval_sec=1, restarted_at=record.memory_restarted_at,
                   wall_now=NOW, monotonic_now=100)
    assert [guard.check(t) for t in (100, 699, 700, 701)] == [None, None, None, 1700]


    # A later memory restart still takes precedence over the saved runtime record.
    second_restart_at = NOW + timedelta(minutes=15)
    pm.write_restart_note(1800, at=second_restart_at)
    latest = Manager()
    manager_runtime.initialize_runtime_record(latest, second_restart_at.isoformat())
    assert (latest._runtime_record.memory_restarted_at, latest._runtime_record.memory_restarted_mb) == (
        second_restart_at.isoformat(), 1800,
    )
