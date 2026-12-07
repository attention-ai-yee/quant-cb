"""Capture independent CNINFO index evidence at the time of retrieval."""
import hashlib
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from tempfile import TemporaryDirectory

from public_notices import ENDPOINT, collect

root=Path(os.environ["STATE_DIRECTORY"])
tz=ZoneInfo("Asia/Shanghai")
now=datetime.now(tz)
day=now.date()
previous=day-timedelta(days=1)
# If the host was offline, cover every calendar date since the last sealed batch.
saved=sorted(p for p in root.glob("*/*/manifest.json") if p.is_file())
if saved:
    previous=min(previous,datetime.fromisoformat(saved[-1].parents[1].name).date())
records=collect("bond_category", previous, day)
records=sorted(records,key=lambda r:(r["time"],r["id"],r["issuer"]))
keys={(r["id"],r["issuer"]) for r in records}
if len(keys)!=len(records):
    raise ValueError("Duplicate CNINFO notice identity in the date window")
end=datetime.now(tz)
data=(json.dumps(records,ensure_ascii=False,separators=(",",":"))+"\n").encode()
folder=root/str(day)
folder.mkdir(exist_ok=True)
dest=folder/now.strftime("%H%M%S%f")
with TemporaryDirectory(dir=folder) as tmp:
    stage=Path(tmp)/"new"
    stage.mkdir()
    (stage/"notices.json").write_bytes(data)
    (stage/"manifest.json").write_text(json.dumps({"source":ENDPOINT,"category":"bond_category",
        "from":str(previous),"through":str(day),"retrieval_started":now.isoformat(),"observed_at":end.isoformat(),
        "rows":len(records),"sha256":hashlib.sha256(data).hexdigest(),
        "status":"standby_only"},ensure_ascii=False,indent=2)+"\n",encoding="utf8")
    stage.rename(dest)
print(f"Archived CNINFO {previous}..{day}, {len(records)} notices, observed {end.isoformat()}",flush=True)
