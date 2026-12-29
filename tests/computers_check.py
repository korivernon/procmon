"""Each computer's system status: the snapshot, what counts as needing a look, the note kept for offline ones, the route.
Read-only on the real database. Run: cd ~/Development && python3.11 -m procmon.tests.computers_check"""
import tempfile
from pathlib import Path

from flask import Flask

from procmon import computers as c, link, nodes

s = c.snapshot()
assert s["mem_used"] < s["mem_total"] and 0 < s["disk_free"] < s["disk_total"] and s["boot"] < s["at"] and s["os"], s

GB = c.GB
ok = {"disk_free": 150 * GB, "disk_total": 250 * GB, "mem_used": 5 * GB, "mem_total": 12 * GB, "load": 1, "cores": 4}
proc = lambda **k: {"name": "api", "status": "red", "desired_state": "running", "run_mode": "perpetual", "off_here": "", **k}
one = lambda **k: [{"name": "ahia-ai", "processes": [proc(**k)]}]
assert c.issues(ok, one(status="green")) == [] == c.issues({}, [])
assert c.issues(ok, one(desired_state="stopped")) == [] == c.issues(ok, one(off_here="runs elsewhere"))
assert c.issues({**ok, "disk_free": 13.9 * GB}, one())[0] == {"level": "red", "text": "Down: ahia-ai api"}
assert c.issues({**ok, "disk_free": 13.9 * GB}, [])[0] == {"level": "amber", "text": "Low on disk space: 13.9 GB free"}
assert c.issues({**ok, "disk_free": 3 * GB}, [])[0]["level"] == "red"
assert c.issues(ok, one(run_mode="scheduled"))[0]["text"] == "Last run failed: ahia-ai api"

c.STATE = Path(tempfile.mkdtemp()) / "computers.json"
c.remember("birkbluff", {"platform": "linux", "system": ok, "projects": [{"command": "--token secret"}]})
assert "secret" not in c.STATE.read_text() and c._load()["birkbluff"]["system"]["cores"] == 4

real = link.statuses
base = {"hub_version": "x", "seen": None, "projects": [], "system": None}
link.statuses = lambda: [
    {**base, "name": "birkbluff", "ok": False},
    {**base, "name": "never", "ok": False},
    {**base, "name": "old", "ok": True, "projects": one(status="green")},
    {**base, "name": "new", "ok": True, "projects": one(), "system": ok}]
try:
    hub, bb, never, old, new = c.everyone()
finally:
    link.statuses = real
assert hub["hub"] and hub["online"] and hub["processes"] > 30 and hub["system"]["cpu"] >= 0
assert not bb["online"] and bb["status"] == "offline" and bb["error"].startswith("last checked in") and bb["system"]["cores"] == 4
assert never["error"] == "hasn't checked in yet" and old["system"] is None and old["status"] == "green"
assert new["status"] == "red" and (new["running"], new["processes"]) == (0, 1)

app = Flask(__name__)
app.secret_key = "t"
app.add_url_rule("/login", "login", lambda: "sign in")
nodes.register(app)
assert app.test_client().get("/api/computers", headers={"Authorization": "Bearer wrong"}).status_code == 401
print("PASS computers:", hub["name"], hub["issues"])
