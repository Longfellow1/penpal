"""Score actual durable projection counterexample and commit/retry controls."""
import json
from pathlib import Path
import sys


def norm(x):
    if isinstance(x, dict):
        return {k:norm(v) for k,v in x.items() if k not in ("inode","mtime")}
    if isinstance(x,list):
        return [norm(v) for v in x]
    return x


def main(folder):
    p=Path(folder)
    a,b,f,c,t=[json.loads((p/(name+".json")).read_text()) for name in ("twin_a","twin_b","fault","conflict","transaction")]
    assert all(i!=j for i,j in zip(a["fixture_file_sha"],b["fixture_file_sha"],strict=True))
    fields=0
    for x,y in zip(a["phases"],b["phases"],strict=True):
        assert x["name"]==y["name"] and x["extra"]==y["extra"]
        assert norm(x["snapshot"])==norm(y["snapshot"])
        assert len(x["snapshot"]["raw"])==len(x["snapshot"]["evidence"])==2
        assert x["snapshot"]["window"]
        fields+=len(x["snapshot"])
    assert fields==12
    digests=[]
    for x in (a,b):
        acc=[r for r in x["trace"] if r["kind"]=="accept" and r["phase"]=="initial"]
        dedup=[r for r in x["trace"] if r["kind"]=="dedup" and r["phase"]=="initial"][0]
        dropped=[r["event"] for r in acc if not r["accepted"]]
        assert len(acc)==4 and len(dropped)==1
        assert len(dedup["inputs"])==3 and len(dedup["survivors"])==2
        refs={e["ref"] for e in dedup["survivors"]}
        losers=[e for e in dedup["inputs"] if e["ref"] not in refs]
        assert len(losers)==1 and any(e["dedup"]==2 for e in dedup["survivors"])
        receipts=[r for r in x["trace"] if r["kind"]=="persist"]
        assert len(receipts)==2 and all(r["durable_material"] and len(r["durable_evidence"])==1 for r in receipts)
        digests.append((dropped[0]["text_sha"],losers[0]["text_sha"]))
    assert all(x!=y for x,y in zip(*digests))
    assert f["phases"][0]["snapshot"]["window"] is None and f["phases"][1]["snapshot"]["window"]
    assert [len(p["snapshot"]["raw"]) for p in f["phases"]]==[1,2]
    assert f["phases"][0]["snapshot"]["raw"][0]==f["phases"][1]["snapshot"]["raw"][0]
    assert [r.get("row") for r in f["trace"] if r["kind"]=="persist"]==[1,None,1,2]
    assert len(f["phases"][1]["snapshot"]["evidence"])==2
    assert [r.get("error") for r in c["trace"] if r["kind"]=="persist"].count("SourceMaterialConflict")==2
    for ph in c["phases"]:
        assert ph["snapshot"]["window"] is None and len(ph["snapshot"]["raw"])==2
        assert all(r[2] is None for r in ph["snapshot"]["source_cursors"])
    assert c["phases"][0]["snapshot"]["raw"]==c["phases"][1]["snapshot"]["raw"]
    pending,rolled,commit,replay,conflict=t["trace"]
    assert pending["status"]=="new_exact" and pending["identity"]
    assert pending["outside"]==rolled["outside"]==dict(raw=None,evidence=[],fts=[])
    assert commit["status"]=="new_exact" and commit["identity"]
    assert commit["outside"]["raw"] and len(commit["outside"]["evidence"])==1 and commit["outside"]["fts"]==[[commit["identity"]["event_id"]]]
    assert replay["status"]=="existing_exact" and replay["identity"] is None
    assert conflict["status"]=="mismatch" and conflict["identity"] is None and conflict["row"]==0
    assert commit["outside"]==replay["outside"]==conflict["outside"]
    print("12/12 indistinguishable logical fields; discarded digests differ; fault, conflict, rollback/replay controls passed; durable per-input mapping unsupported")


if __name__=="__main__":
    main(sys.argv[1])
