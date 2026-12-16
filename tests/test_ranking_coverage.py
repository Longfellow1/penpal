"""R13: memories and events share one order by keyword coverage; one confirmed memory may lead."""
from penpal.mcp.tools import _merge_memory_hits
from penpal.search.engine import _coverage_order


def _mem(i, cov, confirmed=True):
    return {"id": f"mem_{i}", "kind": "memory", "confirmed": confirmed, "_cov": cov}


def test_loose_memories_do_not_crowd_out_a_full_match():
    memories = [_mem(i, 1 / 3) for i in range(6)]
    events = [{"id": "evt_1"}, {"id": "evt_2"}]
    out = _merge_memory_hits(memories, events, 10, [1.0, 1 / 3])
    assert [r["id"] for r in out][:3] == ["mem_0", "evt_1", "mem_1"]
    assert all("_cov" not in r for r in out)


def test_unconfirmed_memory_does_not_jump_the_queue():
    out = _merge_memory_hits([_mem(1, 0.5, confirmed=False)], [{"id": "evt_1"}], 10, [1.0])
    assert [r["id"] for r in out] == ["evt_1", "mem_1"]


def test_memories_keep_at_most_half_the_page():
    out = _merge_memory_hits([_mem(i, 1.0) for i in range(8)], [{"id": f"evt_{i}"} for i in range(8)], 10, [0.5] * 8)
    assert sum(r["id"].startswith("mem_") for r in out) == 5


def test_single_keyword_needs_no_coverage_order():
    assert _coverage_order(["one"], {"one": ["one"]}) == ("", [])
    sql, params = _coverage_order(["alpha", "beta"], {"alpha": ["alpha"], "beta": ["beta"]})
    assert sql.endswith("DESC, ") and params
