"""Positive MCP leaf registration, bounded samples and real shared stdio entrypoints."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from penpal.foundation import mcp_census as c

BOOT = "a" * 64
A = c.NativeSample("ok", "11", 4, 8)
B = c.NativeSample("ok", "12", 9, 10)


def boot():
    return BOOT


def probe(_):
    return A


def test_register_replace_and_old_close(tmp_path):
    a = c.register_mcp_leaf(1, data_dir=tmp_path, probe=probe, boot_reader=boot)
    assert a is not None
    path = tmp_path / "mcp-runtime" / a.name
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    b = c.register_mcp_leaf(2, data_dir=tmp_path, probe=probe, boot_reader=boot)
    assert b is not None and a.name == b.name and a.record != b.record
    a.close()
    sample = c.sample_registered_mcp(tmp_path, probe=probe, boot_reader=boot)
    assert sample["verified_alive_count"] == sample["measured_footprint_count"] == 1
    assert sample["measured_footprint_bytes"] == 4
    assert sample["registered_footprint_complete"] and not sample["all_mcp_exact"]
    assert sample["observations"][0]["generation"] == 2
    b.close()
    b.close()
    assert not path.exists()
    empty = c.sample_registered_mcp(tmp_path, probe=probe, boot_reader=boot)
    assert empty["registered_identity_count"] == 0 and not empty["all_mcp_exact"]


def test_pid_reuse_changed_and_missing_measurement(tmp_path):
    r = c.register_mcp_leaf(0, data_dir=tmp_path, probe=probe, boot_reader=boot)
    assert r is not None
    seq = iter([A, A, B])
    out = c.sample_registered_mcp(tmp_path, probe=lambda _:next(seq), boot_reader=boot)
    assert out["observations"][0]["state"] == "changed_during_read"
    assert out["measured_footprint_count"] == 0 and not out["registered_footprint_complete"]
    out = c.sample_registered_mcp(tmp_path, probe=lambda _:c.NativeSample("unreadable"), boot_reader=boot)
    assert out["unknown_count"] == 1 and not out["registered_footprint_complete"]
    out = c.sample_registered_mcp(tmp_path, probe=lambda _:c.NativeSample("ok","11",None,8), boot_reader=boot)
    assert out["measured_footprint_count"] == 0 and out["measured_rss_only_bytes"] == 8
    assert not out["registered_footprint_complete"]
    out = c.sample_registered_mcp(tmp_path, probe=lambda _:c.NativeSample("gone"), boot_reader=boot, prune_stale=True)
    assert out["stale_count"] == 1 and out["verified_alive_count"] == 0
    assert not (tmp_path/"mcp-runtime"/r.name).exists()
    r.close()


def test_strict_registry_and_scan_cap(tmp_path, monkeypatch):
    empty = c.sample_registered_mcp(tmp_path, probe=probe, boot_reader=boot)
    assert empty["status"] == "not_instrumented" and not empty["inventory_complete"]
    a = c.register_mcp_leaf(0, data_dir=tmp_path, probe=probe, boot_reader=boot)
    assert a is not None
    path = tmp_path / "mcp-runtime" / a.name
    path.write_text(json.dumps(a.record)[:-1] + ',"v":1}')
    out = c.sample_registered_mcp(tmp_path, probe=probe, boot_reader=boot)
    assert out["unknown_count"] == 1 and not out["registered_footprint_complete"]
    path.write_text(json.dumps({**a.record, "v":True}))
    assert c.sample_registered_mcp(tmp_path, probe=probe, boot_reader=boot)["unknown_count"] == 1
    path.write_text(json.dumps(a.record))
    out = c.sample_registered_mcp(tmp_path, probe=probe, boot_reader=lambda:None)
    assert out["status"] == "boot_identity_unknown" and not out["inventory_complete"]
    (path.parent/"unexpected").symlink_to(path)
    out = c.sample_registered_mcp(tmp_path, probe=probe, boot_reader=boot)
    assert out["unknown_count"] and not out["inventory_complete"]
    monkeypatch.setattr(c, "MAX_ENTRIES", 1)
    out = c.sample_registered_mcp(tmp_path, probe=probe, boot_reader=boot)
    assert out["status"] == "entry_cap" and not out["all_mcp_exact"]
    a.close()


def test_lock_contention_and_bounded_history(tmp_path, monkeypatch):
    a = c.register_mcp_leaf(0, data_dir=tmp_path, probe=probe, boot_reader=boot)
    assert a is not None
    with c._mutation_lock(a.fd):
        assert c.register_mcp_leaf(1, data_dir=tmp_path, probe=probe, boot_reader=boot) is None
    a.close()
    monkeypatch.setattr(c, "HISTORY_CAP", 100)
    for i in range(4):
        assert c.append_census_sample({"index":i,"payload":"x"*32}, tmp_path)
    latest = c.latest_census_sample(tmp_path)
    assert latest["index"] == 3
    history = tmp_path/"mcp-runtime"/"samples.jsonl"
    backup = history.with_name("samples.jsonl.1")
    assert backup.is_file() and history.stat().st_size <= 100 and backup.stat().st_size <= 100
    history.unlink()
    history.symlink_to(backup)
    before = backup.read_bytes()
    assert not c.append_census_sample({"index":4},tmp_path)
    assert backup.read_bytes() == before
    history.unlink()
    os.link(backup, history)
    assert not c.append_census_sample({"index":5},tmp_path)
    assert backup.read_bytes() == before


def test_actual_legacy_and_console_entrypoint_register_leaf():
    home = Path.home()
    (home / ".cursor").mkdir()
    subprocess.run([sys.executable, "-m", "penpal", "connect", "--auto"],
                   text=True, capture_output=True, check=True)
    cfg = json.loads((home / ".cursor" / "mcp.json").read_text())
    env = {**os.environ, **cfg["mcpServers"]["penpal"]["env"]}
    params_a = StdioServerParameters(command=sys.executable, args=["-m", "penpal", "mcp", "serve"], env=env)
    params_b = StdioServerParameters(command=sys.executable,
        args=["-c", "from penpal.cli import mcp_serve_main; mcp_serve_main()"], env=env)

    async def run():
        async with stdio_client(params_a) as (r1,w1):
            async with ClientSession(r1,w1) as a:
                await a.initialize()
                async with stdio_client(params_b) as (r2,w2):
                    async with ClientSession(r2,w2) as b:
                        await b.initialize()
                        assert (await a.list_tools()).tools and (await b.list_tools()).tools
                        s = c.sample_registered_mcp()
                        assert s["registered_identity_count"] == s["verified_alive_count"] == 2
                        assert s["measured_footprint_count"]+s["measured_rss_count"] == 2
                        assert len({row["pid"] for row in s["observations"]}) == 2
                        assert not s["all_mcp_exact"]
        s = c.sample_registered_mcp(prune_stale=True)
        assert s["verified_alive_count"] == 0

    asyncio.run(asyncio.wait_for(run(), 20))


def test_registration_change_during_sample_is_partial(tmp_path):
    first = c.register_mcp_leaf(0, data_dir=tmp_path, probe=probe, boot_reader=boot)
    assert first is not None
    newer = []
    def changing(_):
        if not newer:
            newer.append(c.register_mcp_leaf(1, data_dir=tmp_path, probe=probe, boot_reader=boot))
        return A
    result = c.sample_registered_mcp(tmp_path, probe=changing, boot_reader=boot)
    assert newer[0] is not None
    assert result['status'] == 'registry_changed_during_sample'
    assert not result['inventory_complete'] and not result['registered_footprint_complete']
    assert result['measured_footprint_count'] == 0
    first.close()
    newer[0].close()


def test_optional_census_import_failure_does_not_block_stdio_or_doctor(monkeypatch):
    from penpal.cli import doctor as doctor_cli
    from penpal.mcp import transport
    monkeypatch.setitem(sys.modules, 'penpal.foundation.mcp_census', None)
    monkeypatch.delenv(transport._HANDOFF_ENV, raising=False)
    monkeypatch.setattr(transport, 'loaded_identity', lambda _: object())
    called = []
    monkeypatch.setattr(transport.anyio, 'run', lambda *args: called.append(args))
    transport.serve_stdio(object(), config=object(), parent_pid=1)
    assert len(called) == 1
    assert doctor_cli._mcp_census_note().startswith('unknown')
