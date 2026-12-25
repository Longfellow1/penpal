"""Actual disposable descriptor/file tests; no live source."""
import os

import pytest

from penpal.sources.recipes.native_reader import NativeSnapshotReader, NativeSnapshotUnknown
import test_native_status as status_test
import test_native_witness as witness_test

bundle = status_test.bundle
witness_bundle = witness_test.bundle
event = status_test.event
header = status_test.header


def content(*rows):
    return ("\n".join(rows) + "\n").encode()


def test_reader_status(tmp_path, bundle):
    t, h, _ = bundle
    p = tmp_path / "native.jsonl"
    p.write_bytes(content(header(), event(), event("b", "failed")))
    with p.open("rb") as f, NativeSnapshotReader(f.fileno(), t, h) as r:
        f.seek(4)
        assert [(x.record_number, x.declared_status) for x in r.terminal_statuses()] == [
            (2, "completed"), (3, "failed"),
        ]
        assert f.tell() == 4
        assert r.is_current()
    assert not r.is_current()


@pytest.mark.parametrize("mutation", ["append", "rewrite", "truncate", "replace", "descriptor"])
def test_snapshot_mutation(tmp_path, bundle, mutation):
    t, h, _ = bundle
    p = tmp_path / "native.jsonl"
    p.write_bytes(content(header(), event()))
    with p.open("rb") as f, NativeSnapshotReader(f.fileno(), t, h) as r:
        assert r.terminal_statuses()
        if mutation == "append":
            with p.open("ab") as out:
                out.write(content(event("b")))
        elif mutation == "rewrite":
            p.write_bytes(content(header(), event("b")))
        elif mutation == "truncate":
            p.write_bytes(content(header()))
        elif mutation == "replace":
            replacement = tmp_path / "replacement"
            replacement.write_bytes(content(header(), event("b")))
            replacement.replace(p)
        else:
            replacement = tmp_path / "replacement"
            replacement.write_bytes(content(header(), event("b")))
            with replacement.open("rb") as other:
                os.dup2(other.fileno(), f.fileno())
        assert not r.is_current()
        with pytest.raises(NativeSnapshotUnknown):
            r.terminal_statuses()
    with p.open("rb") as f, NativeSnapshotReader(f.fileno(), t, h) as new:
        assert new.is_current()
        assert new.terminal_statuses() is not None


@pytest.mark.parametrize("bad", [
    b"\xff\n" + content(header()),
    content(header()).rstrip(b"\n"),
    b" " * 262144 + b"\n" + content(header()),
    b"\n" + content(header()),
    content(header("legacy"), event()),
])
def test_actual_first_header(tmp_path, bundle, bad):
    t, h, _ = bundle
    p = tmp_path / "native.jsonl"
    p.write_bytes(bad)
    with p.open("rb") as f, pytest.raises(NativeSnapshotUnknown):
        NativeSnapshotReader(f.fileno(), t, h)


@pytest.mark.parametrize("suffix", [
    b"\xff\n",
    b" " * 262144 + b"\n",
    content(event()).rstrip(b"\n"),
    content(*[event(str(i)) for i in range(1025)]),
    (b" " * 200000 + b"\n") * 11,
])
def test_batch_abstains_not_prefix(tmp_path, bundle, suffix):
    t, h, _ = bundle
    p = tmp_path / "native.jsonl"
    p.write_bytes(content(header(), event()) + suffix)
    with p.open("rb") as f, NativeSnapshotReader(f.fileno(), t, h) as r:
        with pytest.raises(NativeSnapshotUnknown):
            r.terminal_statuses()
        assert not r.is_current()


def test_witness_reader(tmp_path, witness_bundle):
    t, _, _, _ = witness_bundle
    h = t.history[0]
    p = tmp_path / "native.jsonl"
    p.write_bytes(content('{"type":"session","id":"s1"}',
                          '{"type":"message","id":"a","parentId":null}',
                          '{"type":"message","id":"b","parentId":"a"}',
                          '{"type":"other"}'))
    with p.open("rb") as f, NativeSnapshotReader(f.fileno(), t, h) as r:
        a = r.read_next_witness()
        b = r.read_next_witness()
        unsupported = r.read_next_witness()
        assert (a.record_number, b.record_number, unsupported.record_number) == (2, 3, 4)
        assert b.witness.declared_link_id == a.witness.native_record_id
        assert a.witness.header is b.witness.header
        assert unsupported.witness is None
        assert r.read_next_witness() is None
        with p.open("ab") as out:
            out.write(content('{"type":"message","id":"c","parentId":"b"}'))
        with pytest.raises(NativeSnapshotUnknown):
            r.read_next_witness()
        assert not r.is_current()
