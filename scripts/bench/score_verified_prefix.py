"""Score final independent-process fixture observations."""
import json
import sys
from pathlib import Path


def norm(x):
    if isinstance(x,dict):
        return {k:norm(v) for k,v in x.items() if k not in ("inode","mtime")}
    if isinstance(x,list):
        return [norm(v) for v in x]
    return x


def main(folder):
    folder=Path(folder)
    def load(name):
        return [json.loads(x) for x in (folder/(name+".jsonl")).read_text().splitlines()]
    clean=load("clean-clean-first")[-1]
    base=clean["snapshot"]
    assert clean["outcome"]=="published_verified_fixture_prefix"
    assert sorted(clean["dispositions"].values())==["dedup:workbuddy:project/session.jsonl:1","filtered","survivor","survivor"]
    assert len(clean["raw_lines"])==4 and len(clean["committed"])==2
    assert norm(load("clean-reference")[-1]["snapshot"])==norm(base)
    assert len(base["raw"])==len(base["evidence"])==2
    noop=load("clean-noop")
    assert noop[0]["pid"]!=clean["pid"] and noop[-1]["raw_lines"]==noop[-1]["committed"]=={}
    assert norm(noop[-1]["snapshot"])==norm(base)
    partial=load("partial-partial-first")
    restart=load("partial-partial-restart")
    assert partial[0]["preflight"]==restart[0]["preflight"] and partial[0]["pid"]!=restart[0]["pid"]
    assert partial[-1]["outcome"]=="held_read_or_material_failure"
    assert len(partial[-1]["snapshot"]["raw"])==1 and partial[-1]["snapshot"]["window"] is None
    assert len(restart[0]["snapshot"]["raw"])==1 and restart[0]["snapshot"]["window"] is None
    assert restart[-1]["outcome"]=="published_verified_fixture_prefix"
    assert norm(restart[-1]["snapshot"])==norm(base)
    crash=load("crash-crash-first")
    recovery=load("crash-crash-restart")
    assert len(crash)==1 and crash[0]["pid"]!=recovery[0]["pid"] and crash[0]["preflight"]==recovery[0]["preflight"]
    assert len(recovery[0]["snapshot"]["raw"])==1 and recovery[0]["snapshot"]["window"] is None
    assert recovery[-1]["outcome"]=="published_verified_fixture_prefix"
    final=recovery[-1]["snapshot"]
    assert {k for k in base if norm(base[k])!=norm(final[k])}=={"raw"}
    for a,b in zip(base["raw"],final["raw"],strict=True):
        assert a[:8]==b[:8] and a[9:]==b[9:]
        ma,mb=json.loads(a[8]),json.loads(b[8])
        ma["entities"].pop("named_entities",None)
        mb["entities"].pop("named_entities",None)
        assert ma==mb
    assert json.loads(base["raw"][0][8])["entities"].get("named_entities") and not json.loads(final["raw"][0][8])["entities"].get("named_entities")
    for case,n in (("missing",1),("mismatch",2),("unknown",2)):
        res=load(case+"-"+case+"-first")[-1]
        assert res["outcome"].startswith("held")
        assert res["snapshot"]["window"] is None and all(r[2] is None for r in res["snapshot"]["source_cursors"])
        assert len(res["snapshot"]["raw"])==len(res["snapshot"]["evidence"])==n
        if case=="missing":
            assert res["snapshot"]["fts"]["all"]==[2] and [r[0] for r in res["snapshot"]["raw"]]==[2]
        if case=="mismatch":
            assert any(r[4]=="tampered-fixture" for r in res["snapshot"]["evidence"])
    for name in ("policy","inputchange"):
        first=load("partial-"+name+"-first")
        retry=load("partial-"+name+"-restart")
        assert retry[0]["pid"]!=first[0]["pid"] and retry[0]["refusal"]=="fixture restart input/policy/mapping mismatch"
        assert norm(retry[0]["snapshot"])==norm(first[-1]["snapshot"])
    print("clean parity 6/6; no-op and graceful restart 12/12; abrupt recovery 5/6 full fields, one derived named-entity gap; 5 refusal/hold controls")


if __name__=="__main__":
    main(sys.argv[1])
