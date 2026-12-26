"""Build isolated H1b test wheel from exact released stock package; never publish."""
from pathlib import Path
import zipfile,hashlib,base64,sys
src,dest,module=map(Path,sys.argv[1:4]);dest.parent.mkdir(parents=True,exist_ok=True)
assert not dest.exists()
name="penpal/sources/collector_observation.py";data=module.read_bytes()
digest=base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
assert hashlib.sha256(src.read_bytes()).hexdigest()=="25b9d40bbb24166008062f04441d8eccd6ab292e66d644211ad29e587330af67"
with zipfile.ZipFile(src) as stock,zipfile.ZipFile(dest,'w',compression=zipfile.ZIP_DEFLATED) as candidate:
 assert name not in stock.namelist()
 for info in stock.infolist():
  body=stock.read(info.filename)
  if info.filename.endswith(".dist-info/RECORD"):body+=f"{name},sha256={digest},{len(data)}\n".encode()
  candidate.writestr(info,body)
 candidate.writestr(name,data)
print(hashlib.sha256(dest.read_bytes()).hexdigest())
