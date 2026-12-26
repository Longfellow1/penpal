"""Recompute H1b checkpoint ordinary parity and intentional safety deltas."""
import json
from pathlib import Path
import sys


def norm(value):
    if isinstance(value, dict):
        return {k: norm(v) for k, v in value.items() if k not in {"mtime", "inode"}}
    if isinstance(value, list):
        return [norm(v) for v in value]
    return value


def load(folder, case):
    return json.loads((folder / (case + ".json")).read_text())


def cursors(phase):
    return phase["snapshot"]["source_cursors"]


def line(phase, slot):
    value=cursors(phase)[slot][2]
    return None if value is None else next(iter(value["files"].values()))["line"]


def offset(phase, slot):
    value=cursors(phase)[slot][2]
    return None if value is None else next(iter(value["files"].values()))["offset"]


def main(folder):
    folder=Path(folder)
    counts={"clean":[4,6,6],"fault":[3,4],"dedup":[3,5,5],"conflict":[3],"disabled":[0],"cursor_fault":[4,4],"stale":[4]}
    ab=ac=protected=0
    for case, expected in counts.items():
        data=load(folder,case)
        a,b,c=[data[m]["phases"] for m in "ABC"]
        assert len(a)==len(b)==len(c)==len(expected)
        for i,(pa,pb,pc,size) in enumerate(zip(a,b,c,expected)):
            assert pa["name"]==pb["name"]==pc["name"]
            x,y,z=[norm(p["snapshot"]) for p in (pa,pb,pc)]
            assert x==y and len(z["raw"])==size
            assert pa["extra"]==pb["extra"]==pc["extra"]
            ab+=len(x)
            if case in {"cursor_fault","stale"} and i==0:
                assert {k for k in x if x[k]!=z[k]}=={"source_cursors","window"}
                protected+=4
            else:
                assert x==z
                ac+=len(x)
        for phase in c:
            if phase["snapshot"]["raw"]:
                assert [r[0] for r in cursors(phase)]==[1,2,3]
                assert {r[1] for r in phase["snapshot"]["raw"]}=={3}
    assert (ab,ac,protected)==(78,66,8)
    cf=load(folder,"cursor_fault")
    for m in "AB":
        p=cf[m]["phases"][0]
        assert line(p,0)==2 and line(p,1) is None and p["snapshot"]["window"]
    p=cf["C"]["phases"][0]
    assert line(p,0) is None and line(p,1) is None and p["snapshot"]["window"] is None
    assert cf["C"]["sessions"][0]["outcome"]=="held_checkpoint_error"
    assert cf["C"]["sessions"][1]["outcome"]=="published_cursor_group"
    p=cf["C"]["phases"][1]
    assert line(p,0)==line(p,1)==2 and len(p["snapshot"]["raw"])==4
    stale=load(folder,"stale")
    for m in "AB":
        p=stale[m]["phases"][0]
        assert line(p,0)==2 and offset(p,0)==416 and p["snapshot"]["window"]
    p=stale["C"]["phases"][0]
    assert line(p,0)==3 and offset(p,0)==627 and line(p,1) is None and p["snapshot"]["window"] is None
    assert stale["C"]["sessions"][0]["outcome"]=="held_expected_cursor_changed"
    first=load(folder,"first-failure")
    assert [x[0] for x in first["run-clean-C"]["phases"][0]["snapshot"]["source_cursors"]]==[1,3,5]
    assert first["run-stale-C"]["sessions"][0]["outcome"]=="held_expected_cursor_changed"
    for name in ("run-cursor_fault-B","run-stale-B"):
        p=first[name]["phases"][0]
        assert line(p,0)==2 and p["snapshot"]["window"]
    print("A/B 78/78; A/C ordinary 66/66; safety invariant 8/8; cursor/window holds and first rejected candidate verified")


if __name__=="__main__":
    main(sys.argv[1])
