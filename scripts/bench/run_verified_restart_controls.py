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
# Additional same-input full-checkpoint restart and changed-input negative.
first=[json.loads(x) for x in (data/"clean-clean-first.jsonl").read_text().splitlines()]
run("E","clean","noop",here/"verified-final-clean",expected=first[0]["preflight"])
path=here/"verified-final-inputchange"
first=run("E","partial","inputchange-first",path)
source=path/"home/.workbuddy/projects/project/session/subagents/sub.jsonl"
source.write_text(source.read_text().replace("loser","other"))
run("E","partial","inputchange-restart",path,expected=first[0]["preflight"])
