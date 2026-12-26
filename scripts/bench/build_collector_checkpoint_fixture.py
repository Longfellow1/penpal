"""Build isolated H1b test wheel from exact released stock package; never publish."""
from pathlib import Path
import zipfile,hashlib,base64,sys
src,dest,*modules=map(Path,sys.argv[1:]);dest.parent.mkdir(parents=True,exist_ok=True)
assert not dest.exists()
new={}
for module in modules:
 name=f"penpal/sources/{module.name}"
 data=module.read_bytes()
 digest=base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
 new[name]=(data,digest)
assert hashlib.sha256(src.read_bytes()).hexdigest()=="25b9d40bbb24166008062f04441d8eccd6ab292e66d644211ad29e587330af67"
with zipfile.ZipFile(src) as stock,zipfile.ZipFile(dest,'w',compression=zipfile.ZIP_DEFLATED) as candidate:
 assert not set(new).intersection(stock.namelist())
 for info in stock.infolist():
  body=stock.read(info.filename)
  if info.filename.endswith(".dist-info/RECORD"):
   for name,(data,digest) in new.items():body+=f"{name},sha256={digest},{len(data)}\n".encode()
  candidate.writestr(info,body)
 for name,(data,digest) in new.items():candidate.writestr(name,data)
print(hashlib.sha256(dest.read_bytes()).hexdigest())
