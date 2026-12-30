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
c.remember("birkbluff", {"platform": "linux", "system": ok, "projects": [{"name": "ahia-ai", "processes": [{**proc(), "command": "--token secret"}]}]})
assert "secret" not in c.STATE.read_text() and c._load()["birkbluff"]["system"]["cores"] == 4

real = link.statuses
base = {"hub_version": "x", "seen": None, "projects": [], "system": None}
link.statuses = lambda: [
    {**base, "name": "birkbluff", "ok": False},
    {**base, "name": "never", "ok": False},
    {**base, "name": "old", "ok": True, "projects": one(status="green")},
    {**base, "name": "new", "ok": True, "projects": one(), "system": ok}]
try:
    hub, bb, old, new = c.everyone()                    # "never" is off and runs nothing: not listed
    web = Flask("nodes")
    with web.test_request_context():
        names = [n["name"] for n in nodes.hub_nodes.__wrapped__().get_json()]
finally:
    link.statuses = real
assert hub["hub"] and hub["online"] and hub["processes"] > 30 and hub["system"]["cpu"] >= 0
assert not bb["online"] and bb["status"] == "offline" and bb["error"].startswith("last checked in") and bb["system"]["cores"] == 4
assert names[:3] == ["birkbluff", "old", "new"] and "never" not in names, names
assert old["system"] is None and old["status"] == "green"
assert new["status"] == "red" and (new["running"], new["processes"]) == (0, 1)

# where a process that's off here runs: from a machine that's on, and from the last check-in of one that's off
from types import SimpleNamespace as NS
c._saved.clear()
c.remember("VSERVER", {"projects": [{"name": "amtrakker", "processes": [proc(name="web"), proc(name="relay", off_here="x")]}]})
p = lambda n: NS(name=n, project=NS(name="amtrakker"))
for on, listed in ((False, []), (True, [{"name": "amtrakker", "processes": [proc(name="web")]}])):
    link.statuses = lambda: [{**base, "name": "birkbluff", "ok": True, "projects": one()},
                             {**base, "name": "VSERVER", "ok": on, "projects": listed}]
    try:
        assert c.placed(p("web"), False, "why") == {"off_here": "runs on VSERVER", "runs_on": "VSERVER"}
        assert c.placed(p("relay"), False, "why") == {"off_here": "why", "runs_on": ""}
        assert c.placed(p("web"), True, "") == {"off_here": "", "runs_on": ""}
    finally:
        link.statuses = real
assert c.of([{"runs_on": "VSERVER", "off_here": "x"}]) == "VSERVER" and c.of([{"off_here": "x"}]) == "" == c.of([])
assert c.of([{"off_here": ""}, {"runs_on": "VSERVER", "off_here": "x"}, {"off_here": ""}]) == c.hub_name() + " + VSERVER"

# how one that runs elsewhere is doing: as that computer says, amber while it can't be asked
for on, name, want in ((True, "api", "green"), (True, "gone", "amber"), (False, "api", "amber")):
    link.statuses = lambda: [{**base, "name": "VSERVER", "ok": on, "projects": one(status="green")}]
    assert c.status_there("ahia-ai", name, "VSERVER") == want
link.statuses = real

app = Flask(__name__)
app.secret_key = "t"
app.add_url_rule("/login", "login", lambda: "sign in")
nodes.register(app)
assert app.test_client().get("/api/computers", headers={"Authorization": "Bearer wrong"}).status_code == 401
print("PASS computers:", hub["name"], hub["issues"])
