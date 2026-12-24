"""Official schema-derived synthetic records, not a captured Codex rollout.

Pinned producer: openai/codex c38deaad741577294d6fc4769532ec6c3d07dc79,
protocol/src/{protocol,items}.rs and rollout/src/policy.rs.
Only structural fields exercised; source payloads deliberately omitted.
"""
import json
from dataclasses import replace

import pytest

from penpal.sources.recipes import catalog as c
from penpal.sources.recipes.native_status import (
    observe_native_status_header as H,
    observe_native_terminal_batch as B,
)


def rule(item_type, states):
    return dict(
        envelope_type="event_msg",
        event_type="item_completed",
        event_type_path="payload.type",
        item_type=item_type,
        item_type_path="payload.item.type",
        header_type="session_meta",
        header_id_path="payload.id",
        header_mode_path="payload.history_mode",
        header_mode="paginated",
        thread_id_path="payload.thread_id",
        turn_id_path="payload.turn_id",
        item_id_path="payload.item.id",
        status_path="payload.item.status",
        terminal_states=states,
    )


def manifest(rules):
    arr = "[" + ",".join(
        "{" + ",".join(f"{k}={json.dumps(v)}" for k, v in r.items()) + "}"
        for r in rules
    ) + "]"
    return """id="synthetic_status"
name="Synthetic structural status"
kind="agent"
[[history]]
format="jsonl"
glob="/synthetic/*.jsonl"
fields={role="role",content="text",created_at="timestamp"}
native_status_rules=""" + arr


RULES = [
    rule("CommandExecution", ["completed", "failed", "declined"]),
    rule("McpToolCall", ["completed", "failed"]),
]


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    p = tmp_path / "package"
    p.mkdir()
    (p / "synthetic_status.toml").write_text(manifest(RULES))
    monkeypatch.setattr(c, "get_default_catalog_dir", lambda: p)
    tool = c.load_catalog()[0]
    return tool, tool.history[0], object()


def header(mode="paginated", thread="thread1"):
    return json.dumps({"type": "session_meta", "payload": {
        "id": thread, "session_id": "root1", "history_mode": mode,
    }})


def event(item="a", status="completed", turn="turn1", thread="thread1",
          kind="CommandExecution", event_type="item_completed"):
    return json.dumps({"type": "event_msg", "payload": {
        "type": event_type, "thread_id": thread, "turn_id": turn,
        "item": {"type": kind, "id": item, "status": status,
                 "arguments": {"secret": "not observed"}, "result": "payload not observed"},
    }})


def head(bundle, raw=None, number=1):
    t, h, gen = bundle
    return H(t, h, header() if raw is None else raw,
             first_record_number=number, file_generation=gen)


def scan(bundle, *rows, hd=None, gen=None):
    t, h, token = bundle
    return B(t, h, rows, header=head(bundle) if hd is None else hd,
             file_generation=token if gen is None else gen)


def test_terminal_declarations(bundle):
    r = scan(bundle, event(), event("b", "failed", kind="McpToolCall"),
             event("c", "declined"), event("d", "in_progress"),
             event("e", "inProgress", kind="McpToolCall"))
    assert [(x.record_number, x.turn_id, x.item_id, x.declared_status) for x in r] == [
        (2, "turn1", "a", "completed"), (3, "turn1", "b", "failed"),
        (4, "turn1", "c", "declined"),
    ]
    assert not hasattr(r[0], "result") and not hasattr(r[0], "author")
    assert not hasattr(r[0], "effect")


@pytest.mark.parametrize("bad", [
    header("legacy"), header(None), '{"type":"session_meta","payload":{"id":"a"}}',
    '{"type":"session_meta","payload":{"history_mode":"paginated","id":"a","id":"b"}}',
    header(thread=None),
])
def test_unsupported_header(bundle, bad):
    assert head(bundle, bad) is None


def test_unknown_and_duplicates(bundle):
    assert scan(bundle, event("a"), event("a", "failed")) == ()
    assert scan(bundle, event("a"), event("a", "unknown")) == ()
    assert scan(bundle, event("a"), event("a", thread="fork")) == ()
    assert scan(bundle, event("a"), event("a", turn="other")) == ()
    assert scan(bundle, event(thread="other")) == ()
    assert scan(bundle, event(turn=None)) == ()
    assert scan(bundle, event(kind="Other"), event(event_type="item_started")) == ()
    assert scan(bundle, event("a"), event("a", kind="Other")) == ()
    assert scan(bundle, event(item=None)) is None
    assert scan(bundle, event(), "{bad") is None
    assert scan(bundle, event(), header()) is None
    assert scan(bundle, event(), gen=object()) is None
    assert head(bundle, number=2) is None


def test_bundled_attestation(bundle):
    t, h, g = bundle
    assert c.has_bundled_status_schema(t, h)
    assert not c.has_bundled_status_schema(t, replace(h))
    external = c.load_recipe_from_string(manifest(RULES))
    assert not c.has_bundled_status_schema(external, external.history[0])
    original = h.native_status_rules
    hd = head(bundle)
    h.native_status_rules = (replace(original[0], terminal_states=("fake",)),)
    assert not c.has_bundled_status_schema(t, h)
    assert scan(bundle, event(), hd=hd) is None
    h.native_status_rules = original


@pytest.mark.parametrize("key,value", [
    ("status_path", "payload.item.result.status"),
    ("item_id_path", "payload.arguments.id"),
    ("thread_id_path", "metadata.thread_id"),
    ("status_path", "payload.item.text"),
    ("terminal_states", ["completed", "completed"]),
    ("terminal_states", [True]),
])
def test_bad_manifest(key, value):
    with pytest.raises(ValueError):
        c.load_recipe_from_string(manifest([{**RULES[0], key: value}]))


def test_no_bundled_live_optin():
    assert not any(c.has_bundled_status_schema(t, h)
                   for t in c.load_catalog() for h in t.history)
