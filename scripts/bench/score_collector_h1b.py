"""Recompute scoped logical parity and failure controls from frozen fixture output."""
import json
import sys


def normalized(value):
    if isinstance(value, dict):
        return {k: normalized(v) for k, v in value.items() if k not in {"inode", "mtime"}}
    if isinstance(value, list):
        return [normalized(v) for v in value]
    return value


def main(path):
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    fields = backoffs = 0
    expected = {"clean": [4, 6, 6], "fault": [3, 4], "dedup": [3, 5, 5], "conflict": [3], "disabled": [0]}
    for case, counts in expected.items():
        a, b = data[case + "-A"], data[case + "-B"]
        assert len(a["phases"]) == len(b["phases"]) == len(counts)
        for left, right, size in zip(a["phases"], b["phases"], counts):
            assert left["name"] == right["name"]
            x, y = normalized(left["snapshot"]), normalized(right["snapshot"])
            assert x == y and len(x["raw"]) == size
            assert left["extra"] == right["extra"]
            fields += len(x)
            backoffs += 1
    assert fields == 60 and backoffs == 10
    first = data["clean-B"]["phases"][0]["snapshot"]
    assert [r[0] for r in first["source_cursors"]] == [1, 2, 3]
    assert {r[1] for r in first["raw"]} == {3}
    assert first["source_cursors"][0][1].startswith("workbuddy#0@")
    assert first["source_cursors"][1][1].startswith("workbuddy#1@")
    checkpoints = data["clean-B"]["sessions"]
    assert [[c["observations"] for c in s["checkpoints"]] for s in checkpoints] == [[2, 2], [1, 1], [0, 0]]
    for session in checkpoints:
        assert session["completed"] and not session["failed"]
        assert [c["cursor_source_id"] for c in session["checkpoints"]] == [1, 2]
        assert len({c["slot"]["material_locator"] for c in session["checkpoints"]}) == 1
    duplicate = data["dedup-B"]["phases"][0]["snapshot"]
    assert json.loads(next(r[8] for r in duplicate["raw"] if r[2] == "same:record-1"))["dedup_count"] == 2
    for case in ("fault", "conflict"):
        phase = data[case + "-B"]["phases"][0]
        assert phase["snapshot"]["window"] is None
        assert all(c[2] is None and c[3] == "persist failed; cursor not advanced" for c in phase["snapshot"]["source_cursors"][:2])
        assert data[case + "-B"]["sessions"][0]["failed"]
    assert data["conflict-B"]["phases"][0]["extra"]["material_conflict_attempts"] == {"ai_tools": 1}
    assert data["fault-B"]["phases"][0]["extra"]["material_conflict_attempts"] == {}
    assert not data["conflict-B"]["phases"][0]["snapshot"]["fts"]["mismatchmarker"]
    cap = data["cap-B"]
    assert cap["sessions"] == [{"refusal": "fixture byte/file cap"}]
    snap = cap["phases"][0]["snapshot"]
    assert not snap["raw"] and not snap["evidence"] and not snap["source_cursors"] and snap["window"] is None
    assert not any(snap["fts"].values())
    print("60/60 snapshot field comparisons; 10/10 backoff observations; scoped controls pass")


if __name__ == "__main__":
    main(sys.argv[1])
