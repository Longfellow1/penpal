"""Bounded actual selected projection parity; synthetic ordinary fixture."""
import sqlite3

import pytest

from penpal.sources.recorded_selected import acquire
from penpal.sources.recorded_relation_recorder import _schema
from penpal.store.recorded_relation_owner import RecordingRefused
from test_recorded_eligibility import corpus, SCHEMA, insert_partition  # noqa: F401


def locator(path):
    return f"opencode#0@{path}"


def test_actual_selected_projection_matches_ordinary_recipe(corpus):  # noqa: F811
    home, path, _, _=corpus
    got=acquire(home,locator(path),SCHEMA,"chosen","fixture")
    history=_schema(SCHEMA)[-1]
    with sqlite3.connect(path) as c:
        c.row_factory=sqlite3.Row
        exact=tuple(dict(r) for r in c.execute(
            f'SELECT * FROM ({history.query}) WHERE conversation_id=? ORDER BY created_at,message_id',
            ("chosen",)))
    assert got.rows==exact
    assert len(got.normalized())==2
    assert len(got.snapshot.rows)==4


def test_large_other_partition_not_read_and_selected_plan(corpus,monkeypatch):  # noqa: F811
    home,path,_,_=corpus
    with sqlite3.connect(path) as c:
        for i in range(1024):
            insert_partition(c,f"other-{i:04}",10)
        c.execute("UPDATE part SET data=? WHERE id='other-0000-p0'",("x"*1000000,))
    real=sqlite3.connect
    traced=[]
    def connect(*a,**kw):
        c=real(*a,**kw)
        if a and str(path) in str(a[0]):
            c.set_trace_callback(traced.append)
        return c
    monkeypatch.setattr(sqlite3,"connect",connect)
    got=acquire(home,locator(path),SCHEMA,"chosen","fixture")
    assert len(got.rows)==2
    assert not any("other-0000" in q for q in traced)
    assert any("INDEXED BY part_session_idx" in q and "'chosen'" in q for q in traced)


def test_overbound_selected_never_materializes(corpus):  # noqa: F811
    home,path,_,_=corpus
    with sqlite3.connect(path) as c:
        c.execute("UPDATE part SET data=? WHERE id='chosen-p0'",("x"*1000000,))
    with pytest.raises(RecordingRefused,match="field_bytes"):
        acquire(home,locator(path),SCHEMA,"chosen","fixture")
