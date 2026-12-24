"""`penpal mcp serve` restarts itself in place when it holds too much memory.

Each MCP host (Claude, Codex, agy, WorkBuddy…) keeps its own `penpal mcp serve` alive for its whole
session, so one Mac can run eight of them for hours. A server that grows must hand its session to a
fresh process (the same exec + handoff used for upgrades) instead of growing until the Mac swaps.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import anyio
import pytest

from penpal.foundation import process_memory as pm
from penpal.mcp import transport


class _Watcher:
    def check(self):
        return False

    def seconds_until_check(self):
        return 0.05


class _Exec(Exception):
    pass


@pytest.fixture
def pipe():
    read_fd, write_fd = os.pipe()
    yield read_fd, write_fd
    for fd in (read_fd, write_fd):
        try:
            os.close(fd)
        except OSError:
            pass


@pytest.fixture
def exec_calls(monkeypatch):
    calls = []

    def fake_exec(executable=None, argv=None):
        calls.append(json.loads(os.environ[transport._HANDOFF_ENV]))
        raise _Exec()

    monkeypatch.setattr(transport, "exec_self", fake_exec)
    monkeypatch.setattr(transport, "current_exec_command", lambda: ("penpal", ["penpal", "mcp", "serve"]))
    monkeypatch.delenv(transport._HANDOFF_ENV, raising=False)
    yield calls
    # _exec_with_handoff sets this for the next process; it must not reach later tests' servers.
    os.environ.pop(transport._HANDOFF_ENV, None)


def _stdin(read_fd, samples, *, restarted_recently=False):
    values = iter(samples)
    guard = pm.MemoryGuard(sampler=lambda: next(values, samples[-1]), interval_sec=0,
                           restarted_at=datetime.now(timezone.utc).isoformat() if restarted_recently else None)
    tracker = transport._RequestTracker()
    stdin = transport._IdentityAwareStdin(_Watcher(), tracker, {"generation": 3}, memory_guard=guard)
    stdin.fd = read_fd
    return stdin, tracker


async def _next_line(stdin):
    with anyio.fail_after(3):
        return await stdin.__anext__()


def test_server_over_the_limit_execs_with_its_session(pipe, exec_calls):
    read_fd, write_fd = pipe
    stdin, _ = _stdin(read_fd, [pm.MEMORY_RESTART_MB + 100])
    with pytest.raises(_Exec):
        anyio.run(_next_line, stdin)
    state = exec_calls[0]
    assert state["generation"] == 4
    assert state["memory_restarted_mb"] == pm.MEMORY_RESTART_MB + 100
    assert pm.restarted_recently(state["memory_restarted_at"])


def test_server_waits_for_in_flight_requests_before_restarting(pipe, exec_calls):
    read_fd, write_fd = pipe
    stdin, tracker = _stdin(read_fd, [pm.MEMORY_RESTART_MB + 100])
    tracker.admit_request(7)
    os.write(write_fd, b'{"jsonrpc":"2.0","id":8,"method":"ping"}\n')
    assert anyio.run(_next_line, stdin).startswith('{"jsonrpc"')
    assert exec_calls == []


def test_server_under_the_limit_keeps_serving(pipe, exec_calls):
    read_fd, write_fd = pipe
    stdin, _ = _stdin(read_fd, [200])
    os.write(write_fd, b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
    assert anyio.run(_next_line, stdin).startswith('{"jsonrpc"')
    assert exec_calls == []


def test_server_restarted_for_memory_recently_does_not_loop(pipe, exec_calls):
    read_fd, write_fd = pipe
    stdin, _ = _stdin(read_fd, [pm.MEMORY_RESTART_MB + 100], restarted_recently=True)
    os.write(write_fd, b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')

    async def read_after_samples():
        await anyio.sleep(0.3)  # several guard samples, all over the limit
        return await _next_line(stdin)

    assert anyio.run(read_after_samples).startswith('{"jsonrpc"')
    assert exec_calls == []
