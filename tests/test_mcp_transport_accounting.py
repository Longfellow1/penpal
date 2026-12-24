"""Transport accounting invariants at raw input, SDK admission, and actual flush."""
import json
import os

import anyio
import pytest
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCMessage

from penpal.mcp import transport


class Watcher:
    def check(self):
        return False

    def seconds_until_check(self):
        return .05


def test_raw_frames_and_final_eof_tail_are_counted_individually():
    tracker = transport._RequestTracker()
    stdin = transport._IdentityAwareStdin(Watcher(), tracker, {})
    read, write = os.pipe()
    stdin.fd = read
    try:
        os.write(write, b'first\nsecond\nfinal-no-newline')
        os.close(write)

        async def check():
            assert await stdin.__anext__() == 'first\n'
            assert tracker.pending_frames == 1
            assert await stdin.__anext__() == 'second\n'
            assert tracker.pending_frames == 2
            assert await stdin.__anext__() == 'final-no-newline'
            assert tracker.pending_frames == 3
            assert not tracker.quiescent
            with pytest.raises(StopAsyncIteration):
                await stdin.__anext__()

        anyio.run(check)
        for _ in range(3):
            tracker.consume_frame()
        assert tracker.quiescent
        with pytest.raises(RuntimeError, match='underflow'):
            tracker.consume_frame()
    finally:
        os.close(read)


def test_duplicate_ids_and_outbound_request_collision_only_resolve_on_response_flush():
    tracker = transport._RequestTracker()
    tracker.admit_request(7)
    tracker.admit_request(7)
    tracker.admit_request("7")
    tracker.pending_writes += 1
    tracker.flush_write({"jsonrpc": "2.0", "id": 7, "method": "ping"})
    assert tracker.in_flight == {7: 2, "7": 1}
    tracker.pending_writes += 1
    tracker.flush_write({"jsonrpc": "2.0", "id": 7, "result": {}})
    assert tracker.in_flight == {7: 1, "7": 1}
    tracker.pending_writes += 1
    tracker.flush_write({"jsonrpc": "2.0", "id": "7", "error": {"code": -1}})
    assert tracker.in_flight == {7: 1}
    tracker.pending_writes += 1
    tracker.flush_write({"jsonrpc": "2.0", "id": 7, "result": {}})
    assert tracker.quiescent


def test_outbound_barrier_stays_until_stream_flush_returns():
    tracker = transport._RequestTracker()
    tracker.admit_request(9)

    async def check():
        entered, release, sending, delivered = (anyio.Event() for _ in range(4))

        class Upstream:
            async def send(self, message):
                sending.set()
                await delivered.wait()

        class Sink:
            async def write(self, value):
                return len(value)

            async def flush(self):
                entered.set()
                await release.wait()

        frame = SessionMessage(JSONRPCMessage.model_validate({
            "jsonrpc": "2.0", "id": 9, "result": {},
        }))
        writer = transport._WriteStream(Upstream(), tracker)
        stdout = object.__new__(transport._FlushAwareStdout)
        stdout.tracker = tracker
        stdout.stream = Sink()
        stdout._last_write = ""
        async with anyio.create_task_group() as tg:
            tg.start_soon(writer.send, frame)
            await sending.wait()
            assert tracker.pending_writes == 1
            assert not tracker.quiescent
            delivered.set()
        assert tracker.pending_writes == 1
        await stdout.write(json.dumps({"jsonrpc": "2.0", "id": 9, "result": {}}))
        async with anyio.create_task_group() as tg:
            tg.start_soon(stdout.flush)
            await entered.wait()
            assert tracker.in_flight == {9: 1}
            assert tracker.pending_writes == 1
            assert not tracker.quiescent
            release.set()
        assert tracker.quiescent

    anyio.run(check)


def test_handoff_pending_covers_synthetic_initialize_and_tools_changed_flush():
    tracker = transport._RequestTracker()
    tracker.replaying_handoff = True

    class Empty:
        async def __aiter__(self):
            if False:
                yield None

    class Sink:
        async def send(self, message):
            assert message.message.root.method == "notifications/tools/list_changed"

    async def check():
        stream = transport._ReadStream(Empty(), tracker, transport._WriteStream(Sink(), tracker),
                                       {}, "penpal-handoff-test", True)
        iterator = stream.__aiter__()
        first = await iterator.__anext__()
        assert first.message.root.method == "initialize"
        assert tracker.replaying_handoff and not tracker.quiescent
        second = await iterator.__anext__()
        assert second.message.root.method == "notifications/initialized"
        assert tracker.replaying_handoff and not tracker.quiescent
        with pytest.raises(StopAsyncIteration):
            await iterator.__anext__()
        assert not tracker.replaying_handoff and tracker.pending_writes == 1
        assert not tracker.quiescent
        tracker.flush_write({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
        assert tracker.quiescent

    anyio.run(check)
