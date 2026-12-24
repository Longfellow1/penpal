"""Actual SDK stdio ingress handoff regression, with deterministic receive-side scheduling.

The test-only hook delays delivery from the zero-capacity transport stream to
_ReadStream; the production stdin/SDK/re-exec/stdout path is otherwise intact.
No actual high memory allocation.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from test_mcp_runtime_reload import _JsonRpcClient, _environment, _grant, _read_json_line, _stop_process

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = r"""
import json, os, time
from pathlib import Path
import anyio
from anyio.streams.memory import MemoryObjectReceiveStream
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCRequest, JSONRPCNotification
from mcp.server.session import ServerSession
from penpal.foundation import process_memory as pm
from penpal.mcp import transport
root=Path(os.environ["INGRESS_TEST_DIR"])
mode=os.environ["INGRESS_TEST_MODE"]
gen=int(json.loads(os.environ.get("PENPAL_MCP_SESSION_HANDOFF","{}")).get("generation",0))
def event(name, **kw):
    with (root/"events").open("a") as f:
        f.write(json.dumps(dict(name=name,generation=gen,pid=os.getpid(),mono=time.monotonic(),**kw))+"\n")
event("boot")
def sampler():
    val=int((root/"sample").read_text());event("sample",mb=val)
    return val
transport.MemoryGuard=lambda *,restarted_at=None: pm.MemoryGuard(sampler=sampler,interval_sec=.10,restarted_at=restarted_at)
original_receive=MemoryObjectReceiveStream.receive
paused=False
def target(message):
    if mode=="malformed":return isinstance(message,Exception)
    if not isinstance(message,SessionMessage):return False
    r=message.message.root
    if mode=="notification":
        return isinstance(r,JSONRPCNotification) and r.method=="notifications/progress"
    return isinstance(r,JSONRPCRequest) and r.id==9001
async def delayed_receive(self):
    global paused
    frame=await original_receive(self)
    if gen==0 and not paused and target(frame):
        paused=True;event("frame_handed_off_before_tracking")
        with anyio.fail_after(10):
            while not (root/"release").exists():
                await anyio.sleep(.025)
        event("frame_released")
    return frame
MemoryObjectReceiveStream.receive=delayed_receive
original_notification=ServerSession._received_notification
async def observed_notification(self,notification):
    if notification.root.method=="notifications/progress":
        event("notification_delivered")
    return await original_notification(self,notification)
ServerSession._received_notification=observed_notification
original_handle=ServerSession._handle_incoming
async def observed_handle(self,req):
    if isinstance(req,Exception):event("malformed_delivered")
    return await original_handle(self,req)
ServerSession._handle_incoming=observed_handle
from penpal.cli import main
main(args=["mcp","serve"])
"""


def _events(directory: Path) -> list[dict]:
    try:
        return [json.loads(line) for line in (directory / "events").read_text().splitlines()]
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _wait(directory, predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate(_events(directory))
        if result:
            return result
        time.sleep(.025)
    raise AssertionError(f"event timeout: {_events(directory)[-12:]}")


def _set_sample(directory, value):
    temporary = directory / "sample.tmp"
    temporary.write_text(str(value))
    temporary.replace(directory / "sample")


def _write(process, payloads):
    process.stdin.write(b"".join(
        (json.dumps(p).encode() if isinstance(p, dict) else p) + b"\n" for p in payloads
    ))
    process.stdin.flush()


def _responses(process, ids, timeout=12):
    seen = {}
    end = time.monotonic() + timeout
    while set(seen) != set(ids):
        message = _read_json_line(process.stdout.fileno(), end - time.monotonic())
        if "id" not in message:
            continue
        ident = message["id"]
        assert ident in ids and ident not in seen, message
        assert "result" in message, message
        seen[ident] = message
    return seen


@pytest.mark.parametrize("mode", ["request", "request", "buffered", "notification", "malformed"],
                         ids=["request-seam", "request-repeat", "buffered", "notification", "malformed"])
def test_real_stdio_reload_waits_for_ingress_frame(tmp_path, mode):
    home = tmp_path / "home"
    token = _grant(home)
    _set_sample(tmp_path, 128)
    env = _environment(home, ROOT / "penpal", token)
    env.update(INGRESS_TEST_DIR=str(tmp_path), INGRESS_TEST_MODE=mode)
    stderr = (tmp_path / "server.stderr").open("wb")
    process = subprocess.Popen(
        [sys.executable, "-B", "-c", WRAPPER], cwd=home,
        env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
    )
    stderr.close()
    client = _JsonRpcClient(process)
    try:
        initialized, _ = client.request("initialize", {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "ingress-test", "version": "1"},
        })
        assert "result" in initialized
        client.notify("notifications/initialized")
        listing, _ = client.request("tools/list")
        assert "result" in listing
        ping = {"jsonrpc": "2.0", "id": 9001, "method": "ping"}
        second = {**ping, "id": 9002}
        if mode == "request":
            payloads, ids = [ping], [9001]
        elif mode == "buffered":
            payloads, ids = [ping, second], [9001, 9002]
        elif mode == "notification":
            payloads, ids = [{"jsonrpc": "2.0", "method": "notifications/progress",
                              "params": {"progressToken": "t", "progress": 1}}], []
        else:
            payloads, ids = [b"{malformed-json"], []
        _write(process, payloads)
        marker = _wait(tmp_path, lambda es: next(
            (e for e in es if e["name"] == "frame_handed_off_before_tracking"), None))
        _set_sample(tmp_path, 1536)
        if mode != "buffered":
            # A single frame left sender's raw buffer, receiver is paused before
            # _ReadStream. Two high samples are observed, so an unsafe gate re-execs.
            _wait(tmp_path, lambda es: sum(e["name"] == "sample" and e["mb"] == 1536
                       and e["mono"] > marker["mono"] for e in es) >= 2, timeout=6)
        time.sleep(.25)
        assert "reload generation=1" not in (tmp_path / "server.stderr").read_text(), (
            "exec occurred while ingress frame was still pending SDK delivery"
        )
        (tmp_path / "release").touch()
        if ids:
            _responses(process, ids)
        elif mode == "notification":
            _wait(tmp_path, lambda es: any(e["name"] == "notification_delivered" for e in es))
        else:
            _wait(tmp_path, lambda es: any(e["name"] == "malformed_delivered" for e in es))
        restarted = _wait(tmp_path, lambda es: next(
            (e for e in es if e["name"] == "boot" and e["generation"] == 1), None))
        assert restarted["pid"] == process.pid
        reply, messages = client.request("ping")
        assert "result" in reply
        assert not any(m.get("id") in ids for m in messages), "pre-exec request replayed"
        assert not any(str(m.get("id", "")).startswith("penpal-handoff-") for m in messages)
        assert sum(e["name"] == "boot" for e in _events(tmp_path)) == 2
    finally:
        _stop_process(process)
