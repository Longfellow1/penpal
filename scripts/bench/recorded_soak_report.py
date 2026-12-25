"""Independent exact two-arm artifact gate; no paired timing across hosts."""
from __future__ import annotations
import json
import hashlib
import math
import statistics
from pathlib import Path
from collections import Counter
import sys

MIB=1024**2


def one(root,name):
    matches=list(root.rglob(name))
    assert len(matches)==1,(name,len(matches))
    return matches[0]


def read(path):
    return json.loads(path.read_text())


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def oracle(minute):
    active=minute<180 or 210<=minute<235
    unrelated=16 if (minute<60 or 120<=minute<180 or 210<=minute<235) else (
        64 if 60<=minute<120 and minute%4==0 else 0)
    pair=active and minute%5==0
    rounds=3 if active else int(minute%5==0)
    return unrelated,pair,rounds


def validate_bursts(origin,duration,active_ranges,bursts):
    """Every due absolute 5s point is present once, in its original deadline."""
    due=[origin+5*k for k in range(1,duration//5) if any(a<=origin+5*k<z for a,z in active_ranges)]
    assert len(bursts)==len(due)
    for sample,nominal in zip(bursts,due,strict=True):
        assert abs(sample["nominal"]-nominal)<1e-5 and abs(sample["deadline"]-nominal-5)<1e-5
        assert nominal<=sample["start"]<=sample["ended"]<=sample["deadline"]
    return len(due)


def validate_cycle(calls,arm,rounds):
    cycle=["search_context","get_evidence","get_evidence","get_timeline"]+(["get_event_evidence_preview"] if arm=="C" else [])
    assert [c["tool"] for c in calls]==cycle*rounds


def load(root,arm):
    root=Path(root)
    worker=read(one(root,"worker.json"))
    monitor=read(one(root,"monitor.json"))
    result=read(one(root,"result.json"))
    assert result["status"]=="native_arm_passed" and result["arm"]==arm
    assert result["isolated_workspace_removed"] and result["duration"]==14400
    assert worker["arm"]==arm and worker["elapsed"]>=14400
    assert worker["source_records"]==131362 and worker["accepted"]==worker["submitted"]==3362
    assert worker["forgotten"]==1 and worker["final"]["counts"]["material"]==worker["final"]["counts"]["evidence"]==131361
    assert worker["controls"]["prefix_179"]==130952
    assert worker["final"]["soak_fts"]==3361 and worker["common"]==2488
    assert worker["maxrss_bytes"]<=1024*MIB
    assert worker["preview"]==(622 if arm=="C" else 0)
    assert worker["preview_positive"]==(540 if arm=="C" else 0)
    assert worker["preview_unknown"]==(82 if arm=="C" else 0)
    assert worker["controls"]["forget"]["backup_cleanup_complete"]
    assert monitor["native"] and monitor["status"]=="passed" and not monitor["failures"] and not monitor["misses"]
    assert monitor["minutes"]==240 and monitor["sampled"]==monitor["complete"] and monitor["known_generations"]==3
    assert monitor["peak_sampled_physical"] is not None and monitor["peak_sampled_physical"]<=1536*MIB
    assert monitor["observed_io_write"] is not None and monitor["observed_io_write"]<=4096*MIB
    assert monitor["peak_workspace"]<=2048*MIB

    windows=rows(one(root,"windows.jsonl"));calls=rows(one(root,"calls.jsonl"))
    samples=rows(one(root,"samples.jsonl"));life=rows(one(root,"lifecycle.jsonl"))
    assert len(windows)==240
    origin=windows[0]["nominal"]
    total=0
    per_minute=Counter((c["minute"],c["kind"]) for c in calls)
    for index,w in enumerate(windows):
        u,p,n=oracle(index)
        assert w["minute"]==w["index"]==index and w["unrelated"]==u and w["pair"]==p and w["rounds"]==n
        assert abs(w["nominal"]-(origin+index*60))<1e-5 and abs(w["deadline"]-w["nominal"]-60)<1e-5
        assert w["nominal"]<=w["started"]<=w["finished"]<w["deadline"]
        total+=u+2*p
        assert w["submitted"]==w["accepted"]==total and w["forgotten"]==int(index>=180)
        assert per_minute[index,"common"]==n*4 and per_minute[index,"preview"]==(n if arm=="C" else 0)
        normal=[c for c in calls if c["minute"]==index and c["kind"] in ("common","preview")]
        validate_cycle(normal,arm,n)
        for c in normal:
            if c["kind"]=="common":
                assert c["expected"] in c["cited"]
                if c["tool"]=="get_evidence":
                    assert c["status"] in ("ok","not_resolvable","source_unavailable")
                else:
                    assert c["status"]=="ok"
            else:
                assert c["status"]=="ok"
                if index<180 and n==3:
                    assert c["proof_state"]=="recorded_source_declaration" and c["relation_ids"]==[c["expected"]]
                else:
                    assert c["proof_state"]=="unknown" and not c["relation_ids"] and c["expected"] is None
    assert total==3362
    assert all(c["ok"] and 0<c["seconds"]<=5 and c["bytes"]>0 for c in calls)
    preview=[c["seconds"] for c in calls if c["kind"]=="preview"]
    p95=sorted(preview)[math.ceil(.95*len(preview))-1] if preview else None
    assert p95==worker["preview_p95_seconds"] and (p95 is None or p95<=2)
    controls=[c for c in calls if c["kind"]=="control"]
    assert len(controls)==worker["control_calls"]==(9 if arm=="C" else 6)
    expected=[(-1,"get_evidence","read")]
    if arm=="C":
        expected.append((-1,"get_event_evidence_preview","unknown"))
    expected += [(120,"get_evidence","read"),(150,"get_evidence","permission_denied"),(150,"get_evidence","read")]
    if arm=="C":
        expected.append((179,"get_event_evidence_preview","known"))
    expected.append((180,"get_evidence","not_found"))
    if arm=="C":
        expected.append((180,"get_event_evidence_preview","not_found"))
    expected.append((180,"get_evidence","read"))
    for c,(minute,tool,outcome) in zip(controls,expected,strict=True):
        assert (c["minute"],c["tool"])==(minute,tool)
        if outcome=="read":
            assert c["status"] in ("ok","not_resolvable","source_unavailable") and c["expected"] in c["cited"]
        elif outcome=="known":
            assert c["status"]=="ok" and c["proof_state"]=="recorded_source_declaration" and c["relation_ids"]==[c["expected"]]
        elif outcome=="unknown":
            assert c["status"]=="ok" and c["proof_state"]=="unknown" and not c["relation_ids"]
        else:
            assert c["status"]==outcome and not c["cited"] and not c["relation_ids"]
    assert len(samples)==monitor["sampled"] and all(s["complete"] for s in samples)
    minutes=[s for s in samples if s["kind"]=="minute"]
    assert len(minutes)==240 and sum(s["kind"]=="final" for s in samples)==1
    for i,s in enumerate(minutes):
        assert s["minute"]==s["index"]==i and abs(s["nominal"]-origin-i*60)<1e-5
        assert abs(s["deadline"]-s["nominal"]-5)<1e-5 and s["start"]>=s["nominal"]
    # Independently reconstruct every due 5s sample from actual active
    # transition timestamps, rather than trust the monitor's self-count.
    transitions=[e for e in life if e["event"]=="active"]
    assert len(transitions)==480
    active_ranges=[]
    for i in range(240):
        a,z=transitions[2*i:2*i+2]
        u,p,n=oracle(i)
        expected_active=i<180 or 210<=i<235 or bool(n) or i==180
        assert a["index"]==a["minute"]==z["index"]==z["minute"]==i
        assert a["edge"]=="start" and z["edge"]=="end" and a["active"]==expected_active and z["active"] is False
        assert windows[i]["nominal"]<=a["changed_at"]<=z["changed_at"]<=windows[i]["deadline"]
        if expected_active:
            active_ranges.append((a["changed_at"],z["changed_at"]))
    bursts=[s for s in samples if s["kind"]=="burst"]
    assert validate_bursts(origin,14400,active_ranges,bursts)==monitor["bursts"]
    assert not [e for e in life if e["event"]=="burst_missed"]
    assert all(s["registry_before"] and s["registry_after"] and s["group_pre"]==s["group_post"]==s["group_recheck"] for s in samples)
    assert all(s["physical"]==sum(p["physical"] for p in s["process_rows"]) for s in samples)
    assert all(s["rss"]==sum(p["rss"] for p in s["process_rows"]) for s in samples)
    assert all(p["birth"]==p["birth_after"] and p["state_after"]=="ok" and p["rss"]<=1024*MIB and p["disk_read"] is not None and p["disk_write"] is not None
               for s in samples for p in s["process_rows"])
    assert all(0<=s["ended"]-s["start"]<=5 and (s["deadline"] is None or s["ended"]<=s["deadline"]) for s in samples)
    assert all(s["bytes_workspace"]<=2048*MIB and s["disk_components"]["source"]>0 and s["disk_components"]["db"]>0 for s in samples)
    after_forget=[s for s in samples if s.get("reason")=="after_forget"]
    assert len(after_forget)==1 and after_forget[0]["disk_components"]["backups"]==0
    quiet=[s for s in samples if s["kind"]=="quiescent" and s["matched"]]
    assert len({s["minute"] for s in quiet})==len(quiet)
    for i,(early,late,scope,generation) in enumerate(((range(10,20),range(50,60),range(10,60),0),
                                                     (range(155,165),range(165,175),range(155,180),2))):
        values={s["minute"]:s["physical"] for s in quiet if s["generation"]==generation}
        assert all(k in values for k in (*early,*late))
        a=statistics.median(values[k] for k in early);b=statistics.median(values[k] for k in late)
        limit=a+max(128*MIB,.2*a)
        keys=[k for k in scope if k in values]
        slope=statistics.median((values[j]-values[k])/(j-k) for k in keys for j in keys if j>k) if len(keys)>=30 else None
        expected=monitor["trends"][i]
        assert (a,b,limit,slope,len(keys))==(expected["early"],expected["late"],expected["median_limit"],expected["slope_bytes_per_minute"],expected["slope_points"])
        assert b<=limit and (slope is None or slope<=MIB)
    assert max(s["physical"] for s in samples)==monitor["peak_sampled_physical"]
    registered={e["generation"]:e for e in life if e["event"]=="registered"}
    assert set(registered)=={0,1,2}
    hello=[e for e in life if e["event"]=="worker_hello"]
    assert len(hello)==1
    for sample in samples:
        server=registered[sample["generation"]]
        assert hello[0]["boot"]==server["boot"]==sample["boot"]
        assert hashlib.sha256(f'{server["boot"]}:{server["pid"]}:{server["birth"]}'.encode("ascii")).hexdigest()==server["identity"]
        ids={(p["pid"],p["birth"]) for p in sample["process_rows"]}
        assert (server["pid"],server["birth"]) in ids and (hello[0]["pid"],hello[0]["birth"]) in ids
    exits=[e for e in life if e["event"]=="after_close"]
    assert len(exits)==3 and all(e["status"]=="gone_or_replaced" and any(a["pid_absent"] or a["identity_replaced"] for a in e["attempts"]) for e in exits)
    starts=[e for e in life if e["event"]=="start"]
    ends=[e for e in life if e["event"]=="finish"]
    assert len(starts)==len(ends)==1 and starts[0]["duration"]==14400 and ends[0]["actual"]>=14400
    # Verify same-identity native I/O deltas from the raw observations, never
    # fill unknown samples or bridge a new PID/birth. Setup/after-finish omitted.
    last = {}
    seen = Counter()
    total_r = total_w = 0
    deltas = []
    timed = [s for s in samples if starts[0]["origin"]<=s["start"]<=ends[0]["monotonic"]]
    # The first real full sample is minute0, after the independently observed T0.
    for sample in timed:
        dr=dw=0
        for proc in sample["process_rows"]:
            identity=(proc["pid"],proc["birth"])
            now=(proc["disk_read"],proc["disk_write"])
            seen[identity]+=1
            if identity in last:
                delta=(now[0]-last[identity][0],now[1]-last[identity][1])
                assert min(delta)>=0
                dr+=delta[0];dw+=delta[1]
            last[identity]=now
        total_r+=dr;total_w+=dw
        deltas.append((sample["ended"],dw))
        if sample["ended"]-starts[0]["origin"]>=900:
            assert sum(w for timestamp,w in deltas if sample["ended"]-900<timestamp<=sample["ended"])<=900*MIB
    assert seen and all(n>=2 for n in seen.values()), "unpaired native I/O identity"
    assert total_r==monitor["observed_io_read"] and total_w==monitor["observed_io_write"]
    assert len(timed)==monitor["io_points"]
    ident=one(root,"identity.txt").read_text().splitlines()
    comparable=[line for line in ident if line.startswith(("head=","tree=","hw.model","hw.memsize","ProductVersion:","BuildVersion:","Python "))]
    return worker,monitor,comparable,one(root,"dependencies.txt").read_text()


def main():
    assert len(sys.argv)==3
    a,ma,ia,da=load(sys.argv[1],"B")
    b,mb,ib,db=load(sys.argv[2],"C")
    assert ia==ib and da==db,"independent runner/dependency identity differs"
    assert set(b["tools"])==set(a["tools"])|{"get_event_evidence_preview"}
    for phase in ("initial","final"):
        for key in ("counts","logical_sha","cursor","soak_fts_sha","soak_fts"):
            assert a[phase][key]==b[phase][key],(phase,key)
    print(json.dumps({"status":"both_native_arms_passed","elapsed_B":a["elapsed"],"elapsed_C":b["elapsed"],
                      "canonical_parity":"same logical locator/row/content hashes/FTS/cursor",
                      "physical_peak_B":ma["peak_sampled_physical"],"physical_peak_C":mb["peak_sampled_physical"],
                      "scope":"independent hosted runners; no paired speed comparison, D not run, no user Mac/data/release"},indent=2))


if __name__=="__main__":
    main()
