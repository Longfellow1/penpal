"""Pinned upstream Codex c38deaad741577294d6fc4769532ec6c3d07dc79
schema-derived synthetic wire bytes, not actual user or producer recordings."""
import json
import os
from dataclasses import replace

import pytest

from penpal.sources.recipes import catalog as c
from penpal.sources.recipes.native_reader import (
    NativePartitionRequest, NativeSnapshotReader, NativeSnapshotUnknown,
    NativeSourceScope, publish_native_structure,
)

THREAD = "01900000-0000-7000-8000-000000000001"
TURN = "01900000-0000-7000-8000-000000000002"
PIN = "c38deaad741577294d6fc4769532ec6c3d07dc79"


def wire(mode="paginated", thread=THREAD):
    rows = [{"type": "session_meta", "payload": {
        "id": THREAD, "session_id": THREAD, "history_mode": mode}}]
    for i, status in enumerate(("completed", "failed"), 1):
        rows.append({"type": "event_msg", "payload": {
            "type": "item_completed", "thread_id": thread, "turn_id": TURN,
            "completed_at_ms": 1798070401000 + i,
            "item": {"type": "McpToolCall", "id": f"call-{i}", "server": "fixture",
                     "tool": "fixture", "arguments": {}, "status": status}}})
    return b"".join(json.dumps({"timestamp": "2026-12-24T00:00:00Z", **r}).encode() + b"\n"
                    for r in rows)


@pytest.fixture
def source(tmp_path):
    t = next(t for t in c.load_catalog() if t.id == "codex_cli")
    p = tmp_path / "rollout-fixture.jsonl"
    p.write_bytes(wire())
    request = NativePartitionRequest(17, p.name, "codex_cli", "paginated-turn-status")

    # Test-only grant tied to actual descriptor identity; not a production resolver.
    def authority(fd, snapshot):
        st, actual = p.stat(), os.fstat(fd)
        if (st.st_dev, st.st_ino) != (actual.st_dev, actual.st_ino):
            return None
        if snapshot.native_thread_id != THREAD:
            return None
        return NativeSourceScope(17, p.name, "fixture-grant", "codex_cli", "paginated-turn-status")

    return t, p, request, authority


def test_packaged_structure(source):
    t, p, request, authority = source
    assert t.history == [] and len(t.native_structures) == 1
    schema = t.native_structures[0]
    assert schema.producer_commit == PIN and c.has_bundled_status_schema(t, schema)
    assert not hasattr(schema, "fields") and not hasattr(schema, "glob")
    with p.open("rb") as f:
        f.seek(9)
        pub = publish_native_structure(f.fileno(), t, request, authority=authority)
        assert f.tell() == 9
        assert [(s.record_number, s.turn_id, s.item_id, s.declared_status) for s in pub.terminals] == [
            (2, TURN, "call-1", "completed"), (3, TURN, "call-2", "failed")]
        assert pub.snapshot.native_thread_id == THREAD and not pub.witnesses
        assert not any(hasattr(pub.terminals[0], x) for x in ("arguments", "result", "effect"))


@pytest.mark.parametrize("field,value", [
    ("adapter", "other"), ("schema_id", "other"), ("partition", "other"),
    ("source_id", 18), ("source_id", True),
])
def test_wrong_binding(source, field, value):
    t, p, request, authority = source
    with p.open("rb") as f, pytest.raises(NativeSnapshotUnknown):
        publish_native_structure(f.fileno(), t, replace(request, **{field: value}), authority=authority)


def test_wrong_descriptor(source, tmp_path):
    t, p, request, authority = source
    other = tmp_path / "other.jsonl"
    other.write_bytes(p.read_bytes())
    with other.open("rb") as f, pytest.raises(NativeSnapshotUnknown):
        publish_native_structure(f.fileno(), t, request, authority=authority)


def test_legacy_header(source):
    t, p, request, authority = source
    p.write_bytes(wire("legacy"))
    with p.open("rb") as f, pytest.raises(NativeSnapshotUnknown):
        publish_native_structure(f.fileno(), t, request, authority=authority)


def test_wrong_thread(source):
    t, p, request, authority = source
    p.write_bytes(wire(thread="other"))
    with p.open("rb") as f:
        assert not publish_native_structure(f.fileno(), t, request, authority=authority).terminals


def test_external_unbound(source):
    t, p, request, authority = source
    ext = c.load_recipe(c.get_default_catalog_dir() / "codex_cli.toml")
    assert not c.has_bundled_status_schema(ext, ext.native_structures[0])
    with p.open("rb") as f:
        with pytest.raises(NativeSnapshotUnknown):
            publish_native_structure(f.fileno(), ext, request, authority=authority)
        with pytest.raises(NativeSnapshotUnknown):
            NativeSnapshotReader(f.fileno(), t, t.native_structures[0])


def test_manifest_validation():
    manifest = (c.get_default_catalog_dir() / "codex_cli.toml").read_text()
    for bad in (manifest.replace('adapter = "codex_cli"', 'adapter = ""'),
                manifest.replace("producer_commit =", "content ="),
                manifest.replace(PIN, "main")):
        with pytest.raises(ValueError):
            c.load_recipe_from_string(bad)
