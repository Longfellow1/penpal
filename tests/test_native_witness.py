import copy
import json
from dataclasses import replace

import pytest

from penpal.sources.recipes import catalog as c
from penpal.sources.recipes.engine import _RoleObservedRecord, _file_role_claim
from penpal.sources.recipes.native_witness import (
    NativeWitness,
    observe_native_header as H,
    observe_native_witness as W,
)

PI = """id="pi_fixture"
name="Synthetic Pi schema"
kind="agent"
[[history]]
format="jsonl"
glob="/synthetic/pi/*.jsonl"
fields={role="message.role",content="message.content",created_at="timestamp"}
declared_role_field="message.role"
declared_role_record_type="message"
native_witness_rules=[{kind="parent_reference",record_id_path="id",link_path="parentId",record_type_path="type",record_type="message",envelope_type="",header_type="session",header_id_path="id"}]
"""
CODEX = """id="codex_fixture"
name="Synthetic Codex shape only"
kind="agent"
[[history]]
format="jsonl"
glob="/synthetic/codex/*.jsonl"
fields={role="payload.role",content="payload.output",created_at="timestamp"}
native_witness_rules=[{kind="call_endpoint",record_id_path="payload.id",link_path="payload.call_id",record_type_path="payload.type",record_type="function_call",envelope_type="response_item",header_type="session_meta",header_id_path="payload.id"},{kind="result_endpoint",record_id_path="payload.id",link_path="payload.call_id",record_type_path="payload.type",record_type="function_call_output",envelope_type="response_item",header_type="session_meta",header_id_path="payload.id"}]
"""


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    p = tmp_path / "package"
    p.mkdir()
    (p / "pi_fixture.toml").write_text(PI)
    (p / "codex_fixture.toml").write_text(CODEX)
    monkeypatch.setattr(c, "get_default_catalog_dir", lambda: p)
    e = tmp_path / "external"
    e.mkdir()
    (e / "pi_fixture.toml").write_text(PI)
    u = tmp_path / "custom"
    u.mkdir()
    (u / "pi_fixture.toml").write_text(PI)
    b = {t.id: t for t in c.load_catalog()}
    x = c.load_catalog(e)[0]
    y = {t.id: t for t in c.load_combined_catalog(user_dir=u)}["pi_fixture"]
    return b["pi_fixture"], b["codex_fixture"], x, y


def raw(x):
    return x if isinstance(x, str) else json.dumps(x)


def test_loader(bundle):
    p, d, x, y = bundle
    h = p.history[0]
    dh = d.history[0]
    assert c.has_bundled_role_schema(p, h) and c.has_bundled_relation_schema(p, h)
    assert not c.has_bundled_role_schema(d, dh) and c.has_bundled_relation_schema(d, dh)
    assert not c.has_bundled_relation_schema(x, x.history[0])
    assert y.user_recipe and not c.has_bundled_relation_schema(y, y.history[0])
    assert not c.has_bundled_relation_schema(p, replace(h))
    orig = h.native_witness_rules
    h.native_witness_rules = (replace(orig[0], link_path="id"),)
    assert not c.has_bundled_relation_schema(p, h) and not c.has_bundled_role_schema(
        p, h
    )
    h.native_witness_rules = orig
    assert c.has_bundled_relation_schema(p, h)
    assert (
        _file_role_claim(
            p,
            h,
            _RoleObservedRecord({"type": "message", "message": {"role": "user"}}, True),
            "user",
        )
        == "user"
    )


@pytest.mark.parametrize(
    "bad",
    [
        PI.replace('link_path="parentId"', 'link_path="message.content"'),
        PI.replace('record_id_path="id"', 'record_id_path="parentId"'),
        PI.replace('record_id_path="id"', 'record_id_path="metadata.id"'),
        PI.replace('format="jsonl"', 'format="json"'),
        PI.replace('link_path="parentId"', 'link_path="call_id"'),
        PI.replace('header_id_path="id"', 'header_id_path="parentId"'),
    ],
)
def test_bad_manifest(bad):
    with pytest.raises(ValueError):
        c.load_recipe_from_string(bad)


def test_pi_endpoint(bundle):
    p, d, x, y = bundle
    h = p.history[0]
    f = object()
    g = object()

    def head(obj, token=f, n=1):
        return H(p, h, raw(obj), first_record_number=n, file_generation=token)

    phead = head({"type": "session", "id": "s1"})
    assert phead

    def obs(obj, token=f):
        return W(p, h, raw(obj), header=phead, file_generation=token)

    a = obs({"type": "message", "id": "a1", "parentId": None})
    b = obs({"type": "message", "id": "a2", "parentId": "a1"})
    assert (
        a
        and b
        and a.declared_link_id is None
        and b.declared_link_id == a.native_record_id
    )
    assert a != b and phead != head({"type": "session", "id": "s1"}, g)
    for token in (None, "not opaque", 1):
        assert head({"type": "session", "id": "s1"}, token) is None
    for n in (False, True, 2, 0):
        assert head({"type": "session", "id": "s1"}, n=n) is None
    for bad in (
        '{"type":"session","id":"a","id":"b"}',
        '{"type":"session","id":NaN}',
        '{"type":"session","id":"x","nested":{"a":1,"a":2}}',
        '{"type":"session","id":"x\ufffd"}',
        '{"type":"session","id":"x"}' + " " * 262144,
    ):
        assert head(bad) is None
    assert obs({"type": "message", "id": "a2", "parentId": "a1"}, g) is None
    for bad in (
        {"type": "message", "id": "a2"},
        {"type": "message", "id": "a2", "parentId": "a2"},
        {"type": "message", "id": "x" * 129, "parentId": "a1"},
        {"type": "other", "id": "a2", "parentId": "a1"},
        {"type": "message", "id": "a2", "metadata": {"parentId": "a1"}},
        '{"type":"message","id":"a2","id":"a3","parentId":"a1"}',
    ):
        assert obs(bad) is None
    for t in (x, y):
        assert (
            H(
                t,
                t.history[0],
                raw({"type": "session", "id": "s1"}),
                first_record_number=1,
                file_generation=f,
            )
            is None
        )
    assert (
        H(
            p,
            replace(h),
            raw({"type": "session", "id": "s1"}),
            first_record_number=1,
            file_generation=f,
        )
        is None
    )
    orig = h.native_witness_rules
    h.native_witness_rules = (replace(orig[0], link_path="id"),)
    assert obs({"type": "message", "id": "a2", "parentId": "a1"}) is None
    h.native_witness_rules = orig


def test_codex_endpoint_only(bundle):
    p, d, x, y = bundle
    h = d.history[0]
    f = object()
    head = H(
        d,
        h,
        raw({"type": "session_meta", "payload": {"id": "thread1"}}),
        first_record_number=1,
        file_generation=f,
    )
    assert head

    def obs(obj):
        return W(d, h, raw(obj), header=head, file_generation=f)

    for kind in ("function_call", "function_call_output"):
        r = {
            "type": "response_item",
            "payload": {"type": kind, "id": "item1", "call_id": "call_1"},
        }
        w = obs(r)
        assert w and w.declared_link_id == "call_1"
        for missing in ("id", "call_id"):
            broken = copy.deepcopy(r)
            del broken["payload"][missing]
            assert obs(broken) is None
        r["type"] = "other"
        assert obs(r) is None
    assert not hasattr(NativeWitness, "pair")


def test_no_shipped_manifest_opts_in():
    for tool in c.load_catalog():
        for history in tool.history:
            assert not c.has_bundled_relation_schema(tool, history)
