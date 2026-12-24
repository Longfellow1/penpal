"""Actual scanner+isolated persisted capture policy; synthetic public schema bytes."""
import json
from datetime import datetime, timezone

import pytest
from test_native_structure_catalog import PIN, wire

from penpal.capture.capture_control import set_source_enabled
from penpal.sources.plugins.codex_cli import CodexCliSource
from penpal.sources.recipes import native_capture as gate
from penpal.store.db import get_conn
from penpal.store.repository import set_state

pytestmark = pytest.mark.usefixtures("own_db")


@pytest.fixture
def rollout(tmp_path):
    root = tmp_path / "sessions"
    root.mkdir()
    p = root / "rollout-fixture.jsonl"
    rows = [json.loads(x) for x in wire().splitlines()]
    rows[0]["payload"]["cli_version"] = "0.0.0"
    p.write_bytes(b"".join(json.dumps(x).encode() + b"\n" for x in rows))
    set_state("status", "running")
    set_state("sources_onboarded", json.dumps({"via": "fixture"}))
    return root, p


def scan(root, sink=None, version="0.0.0"):
    s = CodexCliSource(sessions_root=root, archived_sessions_root=root / "absent",
                       use_cursor=True, native_fixture_observer=sink,
                       native_fixture_producer=(PIN, version) if sink is not None else None)
    now = datetime.now(timezone.utc)
    return list(s.read(s.discover()[0], now, now))


def test_real_scanner_binding(rollout):
    root, p = rollout
    seen = []
    assert scan(root, seen.append) == []  # existing scanner still skips tool events
    assert len(seen) == 1
    pub = seen[0]
    row = get_conn().execute("SELECT id, type, locator FROM sources").fetchone()
    assert (pub.scope.source_id, pub.scope.adapter, str(root)) == tuple(row)
    assert pub.scope.partition == p.name
    assert [(x.item_id, x.declared_status) for x in pub.terminals] == [
        ("call-1", "completed"), ("call-2", "failed")]
    assert get_conn().execute("SELECT count(*) FROM raw_events").fetchone()[0] == 0
    assert get_conn().execute("SELECT count(*) FROM evidence").fetchone()[0] == 0


def test_default_off(rollout, monkeypatch):
    root, _ = rollout
    calls = []
    monkeypatch.setattr(gate, "observe_fixture_descriptor", lambda **kw: calls.append(kw))
    assert scan(root) == []
    assert not calls


@pytest.mark.parametrize("change", ["disabled", "paused", "no_onboard", "wrong_version"])
def test_existing_policy_denies(rollout, change):
    root, _ = rollout
    if change == "disabled":
        set_source_enabled("codex_cli", False)
    elif change == "paused":
        set_state("status", "paused")
    elif change == "no_onboard":
        set_state("sources_onboarded", "")
    seen = []
    assert scan(root, seen.append, version="other" if change == "wrong_version" else "0.0.0") == []
    assert not seen


def test_policy_change_before_publication(rollout, monkeypatch):
    root, _ = rollout
    old = gate.source_writes_allowed
    calls = 0

    def revoke(adapter):
        nonlocal calls
        calls += 1
        if calls == 4:
            set_source_enabled(adapter, False)
        return old(adapter)

    monkeypatch.setattr(gate, "source_writes_allowed", revoke)
    seen = []
    assert scan(root, seen.append) == []
    assert calls >= 4 and not seen


def test_invalid_descriptor_and_partition(rollout):
    root, p = rollout
    scan(root)
    source_id = get_conn().execute("SELECT id FROM sources").fetchone()[0]
    other = root / "other.jsonl"
    other.write_bytes(p.read_bytes())
    seen = []
    with other.open("rb") as f:
        gate.observe_fixture_descriptor(
            fd=f.fileno(), source_id=source_id, adapter="codex_cli", root=root,
            path=p, partition=p.name, schema_id="paginated-turn-status",
            producer_commit=PIN, fixture_version="0.0.0", consumer=seen.append)
    with p.open("rb") as f:
        gate.observe_fixture_descriptor(
            fd=f.fileno(), source_id=source_id, adapter="codex_cli", root=root,
            path=p, partition="wrong", schema_id="paginated-turn-status",
            producer_commit=PIN, fixture_version="0.0.0", consumer=seen.append)
    assert not seen
