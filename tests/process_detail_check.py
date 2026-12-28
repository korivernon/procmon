"""One process up close: secrets hidden, slots, next run, a real process tree, and the routes' token check.
Read-only on the real database. Run: cd ~/Development && python3.11 -m procmon.tests.process_detail_check"""
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import psutil
from flask import Flask

from procmon import native, process_detail as pd
from procmon.db import get_session
from procmon.models import Process, Project

for bad in ("run --token abc123", "API_KEY=abc123 run", "x --password 'abc123'", "db postgres://u:abc123@h/x"):
    assert "abc123" not in pd.clean(bad), bad
assert pd.clean("python -m pomtrader.dashboard.app") == "python -m pomtrader.dashboard.app"

now = datetime(2026, 12, 28, 12)
g = pd.growth([(now - timedelta(minutes=30), 10, 5), (now - timedelta(hours=30), 7, -9), (now - timedelta(days=40), 99, 99)], now)
assert [len(g[k]) for k in ("24h", "7d", "30d")] == [24, 28, 30]
assert g["24h"][-1]["log"] == 10 and sum(s["log"] for s in g["24h"]) == 10
assert sum(s["log"] for s in g["7d"]) == 17 and sum(s["db"] for s in g["30d"]) == 5

assert pd.next_run(NS(run_mode="scheduled", schedule_cron="15 20 * * *")) > datetime.now(timezone.utc).isoformat()
assert pd.next_run(NS(run_mode="scheduled", schedule_cron="nope")) is None

code = "import socket,subprocess,sys,time;s=socket.create_server(('127.0.0.1',0));print(s.getsockname()[1],flush=True);" \
       "c=subprocess.Popen(['sleep','30']);time.sleep(30)"
p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
try:
    port = int(p.stdout.readline())
    time.sleep(0.3)
    r = pd.live(p.pid, str(psutil.Process(p.pid).create_time()))
    assert r["ports"] == [port] and len(r["parts"]) == 2 and r["memory"] > 0, r
finally:
    for c in psutil.Process(p.pid).children():
        c.kill()
    p.kill(); p.wait()
assert pd.live(p.pid, "1") is None

native.TOKENS = Path(tempfile.mkdtemp()) / "tokens.json"
app = Flask("t"); app.register_blueprint(native.bp)
with get_session() as db:
    ids = [i for (i,) in db.query(Process.id).all()]
c, head = app.test_client(), {"Authorization": "Bearer " + native.issue_token("check")}
assert c.get(f"/api/app/process/{ids[0]}").status_code == 401
assert c.get("/api/app/process/00000000-0000-0000-0000-000000000000", headers=head).status_code == 404
slow = 0
for i in ids:
    t = time.time()
    r = c.get(f"/api/app/process/{i}", headers=head)
    slow = max(slow, time.time() - t)
    assert r.status_code == 200 and r.json["id"] == i, (i, r.status_code)
ev = c.get(f"/api/app/process/{ids[0]}/events?only=crashes", headers=head).json
assert all(e["type"] in pd.CRASHES for e in ev["events"])
with get_session() as db:
    projects = [i for (i,) in db.query(Project.id).all()]
for i in projects:
    r = c.get(f"/api/app/project/{i}", headers=head)
    assert r.status_code == 200 and all("memory" in p for p in r.json["processes"]), i
print(f"process_detail ok: {len(ids)} processes, slowest {slow:.2f}s")
