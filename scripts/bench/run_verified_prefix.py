"""Only synthetic fixture roots; subprocess restart and independently captured checkpoint."""
from pathlib import Path
import os, sys, subprocess, json
here=Path(__file__).resolve().parent
data=here/"verified-final-data"
data.mkdir(exist_ok=True)
env={**os.environ,"PYTHONPATH":str(here/"verified-final-installed")}
def run(mode,case,phase,path,expected=None,code=0):
 args=[sys.executable,str(here/"verified_prefix_worker.py"),mode,str(path),case]
 if expected is not None:
  args.append(expected)
 result=subprocess.run(args,env=env,text=True,capture_output=True,timeout=40)
 (data/(case+"-"+phase+".jsonl")).write_text(result.stdout)
 (data/(case+"-"+phase+".err")).write_text(result.stderr)
 assert result.returncode==code,(args,result.returncode,result.stderr)
 return [json.loads(line) for line in result.stdout.splitlines()]
for case in ("clean","missing","mismatch","unknown","partial","crash","policy"):
 path=here/("verified-final-"+case)
 # policy negative after interrupted write: use same partial fault dispatch
 actual="partial" if case=="policy" else case
 first=run("E",actual,case+"-first",path,code=19 if case=="crash" else 0)
 if case in ("partial","crash","policy"):
  seal=first[0]["preflight"]
  if case=="policy":
   (path/"home/.penpal/cleaning.toml").write_text('dedup_time_window_minutes = 12\n')
  run("E",actual,case+"-restart",path,expected=seal)
run("D","clean","reference",here/"verified-final-ref")
