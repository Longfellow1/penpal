"""Disposable descriptor publication and source-authority boundary tests."""
from dataclasses import replace

import pytest
import test_native_status as status_test
import test_native_witness as witness_test

from penpal.sources.recipes.native_reader import (
    NativeSnapshotReader,
    NativeSnapshotUnknown,
    NativeSourceScope,
)

bundle = status_test.bundle
witness_bundle = witness_test.bundle


def _raw(*rows):
    return ("\n".join(rows) + "\n").encode()


def _file(tmp_path):
    p = tmp_path / "rollout.jsonl"
    p.write_bytes(_raw(status_test.header(), status_test.event()))
    return p


def test_snapshot_publication(tmp_path, bundle):
    t, h, _ = bundle
    scope = NativeSourceScope(17, "partition-A", "acl-1")
    p = _file(tmp_path)
    calls = []

    def authorize(fd, identity):
        assert fd == f.fileno()
        assert identity.native_thread_id == "thread1"
        calls.append(identity)
        return scope

    with p.open("rb") as f, NativeSnapshotReader(f.fileno(), t, h, authority=authorize) as r:
        pub = r.publish()
        assert pub.scope == scope and pub.snapshot is calls[0]
        assert pub.terminals[0].declared_status == "completed"
        assert pub.witnesses == ()
        assert len(calls) >= 3


@pytest.mark.parametrize("kind", ["revoke", "partition", "source", "revision", "append", "schema", "disable"])
def test_scope_or_schema_changed_at_publication(tmp_path, bundle, kind):
    t, h, _ = bundle
    p = _file(tmp_path)
    scope = NativeSourceScope(17, "partition-A", "acl-1")
    calls = 0

    def authorize(fd, identity):
        nonlocal calls
        calls += 1
        if calls >= 3:  # last revalidation, after parsing
            if kind == "revoke":
                return None
            if kind == "partition":
                return replace(scope, partition="B")
            if kind == "source":
                return replace(scope, source_id=18)
            if kind == "revision":
                return replace(scope, authorization_revision="acl-2")
            if kind == "append":
                with p.open("ab") as out:
                    out.write(_raw(status_test.event("b")))
            elif kind == "schema":
                h.native_status_rules = ()
            elif kind == "disable":
                t.enabled = False
        return scope

    with p.open("rb") as f, NativeSnapshotReader(f.fileno(), t, h, authority=authorize) as r:
        with pytest.raises(NativeSnapshotUnknown):
            r.publish()
        assert not r.is_current()


@pytest.mark.parametrize("kind", ["schema", "disabled", "removed", "user"])
def test_unbound_current_detects_schema_change(tmp_path, bundle, kind):
    t, h, _ = bundle
    p = _file(tmp_path)
    with p.open("rb") as f, NativeSnapshotReader(f.fileno(), t, h) as r:
        assert r.terminal_statuses()
        if kind == "schema":
            h.native_status_rules = (replace(h.native_status_rules[0], terminal_states=("other",)),)
        elif kind == "disabled":
            t.enabled = False
        elif kind == "removed":
            t.history = []
        else:
            t.user_recipe = True
        assert not r.is_current()


def test_no_authority_no_publication(tmp_path, bundle):
    t, h, _ = bundle
    p = _file(tmp_path)
    with p.open("rb") as f, NativeSnapshotReader(f.fileno(), t, h) as r:
        assert r.terminal_statuses()  # internal raw declaration is not authority
        with pytest.raises(NativeSnapshotUnknown):
            r.publish()


def test_witness_full_batch_bound(tmp_path, witness_bundle):
    t, _, _, _ = witness_bundle
    h = t.history[0]
    p = tmp_path / "native.jsonl"
    p.write_bytes(_raw('{"type":"session","id":"s1"}', *[
        '{"type":"message","id":"a","parentId":null}' for _ in range(1025)
    ]))
    scope = NativeSourceScope(1, "partition", "revision")
    with p.open("rb") as f, NativeSnapshotReader(
        f.fileno(), t, h, authority=lambda fd, identity: scope,
    ) as r:
        with pytest.raises(NativeSnapshotUnknown):
            r.publish()  # no prefix publication
        assert not r.is_current()


def test_witness_publication(tmp_path, witness_bundle):
    t, _, _, _ = witness_bundle
    h = t.history[0]
    p = tmp_path / "native.jsonl"
    p.write_bytes(_raw('{"type":"session","id":"s1"}',
                       '{"type":"message","id":"a","parentId":null}',
                       '{"type":"message","id":"b","parentId":"a"}'))
    scope = NativeSourceScope(1, "partition", "revision")
    with p.open("rb") as f, NativeSnapshotReader(
        f.fileno(), t, h, authority=lambda fd, identity: scope,
    ) as r:
        assert r.read_next_witness().record_number == 2
        pub = r.publish()
        assert [x.record_number for x in pub.witnesses] == [2, 3]
        assert pub.witnesses[1].witness.declared_link_id == "a"
        assert pub.terminals == ()
