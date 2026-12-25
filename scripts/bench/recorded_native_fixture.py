"""Installed-package, invented-source, bounded paired resource smoke.

Run in a new disposable GitHub runner workspace. No real capture, launchd,
native TCC permission request, daemon, actual user source or actual account.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import platform
import pwd
import resource
import shutil
import signal
import sqlite3
import statistics
import subprocess
import sys
import time
import tempfile
from pathlib import Path
from contextlib import contextmanager



@contextmanager
def isolated_workspace():
    """Create one private, canonical fixture root outside the real account home.

    Runner temp can be a descendant of /Users/runner; HOME override alone
    does not (and must not) bypass Penpal's real-home isolation guard.
    """
    real_home=Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    base=Path("/private/tmp" if sys.platform=="darwin" else "/tmp").resolve(strict=True)
    if not base.is_dir() or base.is_relative_to(real_home):
        raise RuntimeError("verified temporary workspace outside real account home unavailable")
    with tempfile.TemporaryDirectory(prefix="penpal-native-",dir=base) as name:
        root=Path(name).resolve(strict=True)
        st=root.stat()
        if (not root.is_relative_to(base) or root.is_relative_to(real_home)
                or st.st_uid!=os.getuid() or st.st_mode & 0o077):
            raise RuntimeError("private isolated fixture workspace unavailable")
        yield root


def print_log_tail(path):
    # Print only the bounded tail of the synthetic child log. Full synthetic
    # log stays in the explicit CI artifacts, outside the isolated workspace.
    with path.open("rb") as f:
        size=f.seek(0,os.SEEK_END)
        f.seek(max(0,size-8192))
        print(f.read(8192).decode("utf-8",errors="replace"),file=sys.stderr)


def staged_tests(python,old_python,tests):
    """Run the copied test tree, HOME and pytest temp outside real account home."""
    with isolated_workspace() as root:
        copied=root/"installed-tests"
        shutil.copytree(tests,copied)
        tmp=root/"tmp";tmp.mkdir()
        home=root/"bootstrap-home";home.mkdir()
        env={k:v for k,v in os.environ.items() if k!="PYTHONPATH"}
        env.update(HOME=str(home),TMPDIR=str(tmp),TMP=str(tmp),TEMP=str(tmp),
                   PENPAL_ISOLATED="1",PENPAL_RUNTIME_DISABLE_LAUNCHD_PROBE="1",
                   M511_OLD_PYTHON=str(old_python))
        command=[str(python),"-m","pytest","-q","--basetemp",str(root/"pytest"),
                 "test_recorded_named_entity.py","test_recorded_cutover.py","test_recorded_cohort.py",
                 "test_recorded_integrated_stage.py","test_recorded_eligibility.py",
                 "test_recorded_corroboration.py","test_recorded_observer.py",
                 "test_recorded_selected.py","test_recorded_pilot.py","test_recorded_compatibility.py",
                 "test_recorded_lifecycle.py","test_recorded_lifecycle_observer.py","test_recorded_lifecycle_preview.py"]
        if sys.platform=="darwin":
            command=["/usr/bin/time","-l",*command]
        child=subprocess.Popen(command,cwd=copied,env=env,start_new_session=True)
        try:
            if child.wait(timeout=270):
                raise subprocess.CalledProcessError(child.returncode,command)
        finally:
            if child.poll() is None:
                os.killpg(child.pid,signal.SIGTERM)
                try:child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid,signal.SIGKILL);child.wait()

def fixture(root: Path):
    root.mkdir()
    home=root/"home";home.mkdir()
    source=home/".local/share/opencode/opencode.db"
    source.parent.mkdir(parents=True)
    with sqlite3.connect(source) as c:
        c.executescript("""
        CREATE TABLE session(id TEXT PRIMARY KEY,directory TEXT NOT NULL);
        CREATE TABLE message(id TEXT PRIMARY KEY,session_id TEXT NOT NULL,time_created INTEGER NOT NULL,time_updated INTEGER NOT NULL,data TEXT NOT NULL);
        CREATE TABLE part(id TEXT PRIMARY KEY,message_id TEXT NOT NULL,session_id TEXT NOT NULL,time_created INTEGER NOT NULL,time_updated INTEGER NOT NULL,data TEXT NOT NULL);
        CREATE INDEX message_session_time_created_id_idx ON message(session_id,time_created,id);
        CREATE INDEX part_session_idx ON part(session_id);
        """)
        for partition in ("a","b"):
            c.execute("INSERT INTO session VALUES(?,?)",(partition,"/invented/"+partition))
        for j in range(24):
            partition="a" if j%2==0 else "b"
            stamp=1770000000000+j
            mid=f"m{j}"
            c.execute("INSERT INTO message VALUES(?,?,?,?,?)",(mid,partition,stamp,1,json.dumps({"role":"user" if j%2==0 else "assistant","time":{"created":stamp}})))
            c.execute("INSERT INTO part VALUES(?,?,?,?,?,?)",(f"p{j}",mid,partition,stamp,1,json.dumps({"type":"text","text":f"nativefixture #{100+j} example{j}.py"})))
    return home,source


def worker(root: Path, output: Path):
    start=time.monotonic()
    home,source=fixture(root)
    tmp=root/"tmp";tmp.mkdir()
    os.environ.update(HOME=str(home),TMPDIR=str(tmp),TMP=str(tmp),TEMP=str(tmp),
                      PENPAL_ISOLATED="1",PENPAL_RUNTIME_DISABLE_LAUNCHD_PROBE="1")
    tempfile.tempdir=None
    from datetime import UTC, datetime

    import penpal
    from penpal.mcp.auth import create_grant
    from penpal.mcp.server import build_server
    from penpal.mcp.tools import search_context
    from penpal.sources import importer
    from penpal.sources.plugins.ai_tools import AiToolsSource
    from penpal.sources.sink import flush_named_entity_backfill
    from penpal.store.db import close, get_conn, init_db
    from penpal.store.repository import set_state
    assert "site-packages" in penpal.__file__,penpal.__file__
    if sys.platform=="darwin":
        import AppKit  # noqa: F401 - import smoke only
        import Foundation  # noqa: F401
        import Quartz  # noqa: F401
    db=root/"fixture.db";init_db(db)
    c=get_conn()
    set_state("status","running");set_state("sources_onboarded",'{"via":"fixture"}')
    adapter=AiToolsSource(use_cursor=True,env={"HOME":str(home)})
    inst=next(i for i in adapter.discover() if i.metadata["tool_id"]=="opencode" and i.metadata["history_idx"]==0)
    adapter.discover=lambda:[inst]
    importer.get_source=lambda name:adapter if name=="ai_tools" else None
    since=datetime(2000,1,1,tzinfo=UTC);until=datetime(2100,1,1,tzinfo=UTC)
    first=importer.import_source("ai_tools",since=since,until=until)
    assert first.status=="done" and first.events==24
    flush_named_entity_backfill()
    again=importer.import_source("ai_tools",since=since,until=until)
    assert again.status=="done" and again.events==0
    schema=c.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]
    assert schema==45
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'recorded_*'").fetchone()
    fields="external_id,source,content_hash,content_text,bucket,speaker,metadata_json"
    material=[]
    for row in c.execute(f"SELECT {fields} FROM raw_events ORDER BY external_id"):
        material.append(tuple(row)[:-1]+(json.loads(row[-1]),))
    assert len(material)==24
    evidence=[tuple(r) for r in c.execute("SELECT e.external_id,v.locator,v.offset_or_line,v.content_hash FROM evidence v JOIN raw_events e ON e.id=v.event_id ORDER BY e.external_id")]
    fts=[r[0] for r in c.execute("SELECT rowid FROM raw_events_fts WHERE raw_events_fts MATCH 'nativefixture' ORDER BY rowid")]
    assert len(evidence)==len(fts)==24
    token=create_grant("native-fixture-reader",buckets=["Work"],sources=["ai_tools"])
    query=search_context(token,["nativefixture"],sources=["ai_tools"],client="native-fixture-reader")
    assert query["status"]=="ok" and query["results"]
    tools=sorted(t.name for t in asyncio.run(build_server().list_tools()))
    semantic={"schema":schema,"material":material,"evidence":evidence,"fts":fts,
              "query":sorted((r["id"],r.get("evidence_id"),r.get("snippet")) for r in query["results"]),
              "tools":tools}
    signature=hashlib.sha256(json.dumps(semantic,sort_keys=True,ensure_ascii=True).encode()).hexdigest()
    wal=db.with_name(db.name+"-wal")
    db_now={"db_bytes":db.stat().st_size,"wal_bytes":wal.stat().st_size if wal.exists() else 0}
    close()
    usage=resource.getrusage(resource.RUSAGE_SELF)
    rss=usage.ru_maxrss if sys.platform=="darwin" else usage.ru_maxrss*1024
    report={"signature":signature,"records":len(material),"evidence":len(evidence),
            "fts":len(fts),"tools":tools,"source_bytes":source.stat().st_size,**db_now,
            "maxrss_bytes":rss,"cpu_seconds":usage.ru_utime+usage.ru_stime,
            "worker_seconds":time.monotonic()-start,"block_io_ops":[usage.ru_inblock,usage.ru_oublock],
            "python":platform.python_version(),"os":sys.platform,"machine":platform.machine()}
    output.write_text(json.dumps(report,sort_keys=True))


def execute(python,root,output,timeout,maxrss):
    # The root is created by this child for this exact new fixture. Only
    # this disposable session may be terminated by its watchdog.
    env={k:v for k,v in os.environ.items() if k!="PYTHONPATH"}
    rawlog=output.with_suffix(".log")
    start=time.monotonic()
    polled_peak=0
    with rawlog.open("w") as log:
        process=subprocess.Popen([python,str(Path(__file__).resolve()),"--worker",str(root),str(output)],cwd=root.parent,
                                 env=env,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
        try:
            while process.poll() is None:
                sample=subprocess.run(["ps","-o","rss=","-p",str(process.pid)],capture_output=True,text=True,check=False)
                if sample.returncode==0 and sample.stdout.strip().isdigit():
                    polled_peak=max(polled_peak,int(sample.stdout.strip())*1024)
                if polled_peak>maxrss or time.monotonic()-start>timeout:
                    raise RuntimeError("disposable worker resource budget exceeded")
                time.sleep(.05)
            if process.returncode:
                print_log_tail(rawlog)
                raise RuntimeError(f"disposable worker failed: {process.returncode}; see worker log")
        finally:
            if process.poll() is None:
                os.killpg(process.pid,signal.SIGTERM)
                try:process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid,signal.SIGKILL);process.wait()
    report=json.loads(output.read_text())
    report.update(polled_peak_rss_bytes=polled_peak,wall_seconds=time.monotonic()-start)
    if report["maxrss_bytes"]>maxrss:
        raise RuntimeError("disposable worker measured peak RSS exceeded")
    output.write_text(json.dumps(report,sort_keys=True))
    return report


def compare(args):
    if args.require_darwin and (sys.platform!="darwin" or platform.machine() not in ("arm64","aarch64")):
        raise RuntimeError("required native Apple Silicon runner not acquired")
    root=args.out.resolve();root.mkdir()
    results={"old":[],"candidate":[]}
    limits={"reps":args.reps,"relative":args.relative,"noise_seconds":args.noise_seconds,
            "rss_noise_bytes":args.rss_noise_mib*2**20,"maxrss_bytes":args.maxrss_mib*2**20,
            "timeout_seconds":args.timeout}
    # Record thresholds BEFORE any fixture measurement.
    (root/"limits.json").write_text(json.dumps(limits,indent=2))
    with isolated_workspace() as workspace:
        fixture_root=workspace/"disposable-fixture"
        for run in range(args.reps):
            variants=("old","candidate") if run%2==0 else ("candidate","old")
            for variant in variants:
                binary=args.old if variant=="old" else args.candidate
                report=execute(binary,fixture_root,root/f"{variant}-{run}.json",args.timeout,limits["maxrss_bytes"])
                results[variant].append(report)
                shutil.rmtree(fixture_root)  # fixture root created by this run, no other data
    signatures={r["signature"] for variant in results.values() for r in variant}
    if len(signatures)!=1:
        raise RuntimeError("default v45 material/evidence/FTS/query/tool parity failed")
    metric=lambda v,k:statistics.median(r[k] for r in results[v])
    summary={"limits":limits,"signature":next(iter(signatures)),"resources":{},"scope":"one fixture process; RSS not physical footprint; no soak"}
    failed=[]
    for key,floor in (("wall_seconds",args.noise_seconds),("cpu_seconds",args.noise_seconds),("maxrss_bytes",limits["rss_noise_bytes"])):
        baseline=metric("old",key);candidate=metric("candidate",key)
        added=(baseline*args.relative+floor) if key!="maxrss_bytes" else max(baseline*args.relative,floor)
        allowed=baseline+added
        summary["resources"][key]={"old_median":baseline,"candidate_median":candidate,"max_allowed":allowed}
        if candidate>allowed:failed.append(key)
    summary["failures"]=failed
    (root/"summary.json").write_text(json.dumps(summary,indent=2))
    if failed:raise RuntimeError("paired resource smoke exceeded: "+",".join(failed))


if __name__=="__main__":
    if sys.argv[1:2]==["--worker"]:
        worker(Path(sys.argv[2]),Path(sys.argv[3]))
    elif sys.argv[1:2]==["--staged-tests"]:
        if len(sys.argv)!=5:
            raise SystemExit("usage: --staged-tests CANDIDATE_PYTHON OLD_PYTHON TESTS")
        staged_tests(Path(sys.argv[2]).absolute(),Path(sys.argv[3]).absolute(),Path(sys.argv[4]).resolve(strict=True))
    else:
        parser=argparse.ArgumentParser()
        parser.add_argument("--old",required=True)
        parser.add_argument("--candidate",required=True)
        parser.add_argument("--out",type=Path,required=True)
        parser.add_argument("--require-darwin",action="store_true")
        parser.add_argument("--reps",type=int,default=5,choices=range(1,11))
        parser.add_argument("--relative",type=float,default=.2)
        parser.add_argument("--noise-seconds",type=float,default=.1)
        parser.add_argument("--rss-noise-mib",type=int,default=32)
        parser.add_argument("--maxrss-mib",type=int,default=1024)
        parser.add_argument("--timeout",type=int,default=120)
        args=parser.parse_args()
        if (not 0<=args.relative<=1 or not 0<=args.noise_seconds<=5 or not 0<=args.rss_noise_mib<=256
                or not 1<=args.maxrss_mib<=2048 or not 1<=args.timeout<=120):
            parser.error("resource-smoke bounds invalid")
        compare(args)
