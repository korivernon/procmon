"""The daily AI limit, on made-up spending on a throwaway Postgres: nothing is sent, billed or really turned off.
    cd ~/Development && PYTHONUNBUFFERED=1 python3.11 -m procmon.tests.tripwire_check
Runs procmon's own routes against it, real hand-run scripts included (a fake provider answers them)."""
import http.server, json, os, subprocess, sys, tempfile, threading, time
from datetime import datetime, timedelta
from pathlib import Path

import atexit, glob, shutil
BIN = next(Path(d) for d in ["/Applications/Postgres.app/Contents/Versions/latest/bin",
                             *sorted(glob.glob("/opt/homebrew/opt/postgresql*/bin"), reverse=True), "/usr/bin"]
           if subprocess.run([d + "/initdb", "--version"], capture_output=True).returncode == 0)
PG = Path(tempfile.mkdtemp(prefix="twpg-", dir="/tmp"))     # this test's own server; a socket path has to be short
def pg(*args):
    subprocess.run([str(BIN / args[0]), *args[1:]], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
def pg_gone():
    subprocess.run([str(BIN / "pg_ctl"), "-D", str(PG / "d"), "-m", "immediate", "stop"], stdout=subprocess.DEVNULL)
    shutil.rmtree(PG, ignore_errors=True)
pg("initdb", "-D", str(PG / "d"), "-U", "admin", "-A", "trust", "--no-sync")
atexit.register(pg_gone)
pg("pg_ctl", "-D", str(PG / "d"), "-w", "-l", str(PG / "log"), "-o", f"-p 18633 -k {PG} -c listen_addresses=127.0.0.1 -c fsync=off", "start")
from procmon import db as pdb  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
engine = create_engine("postgresql://admin@127.0.0.1:18633/postgres")
pdb._SessionLocal = sessionmaker(bind=engine)
with engine.begin() as c:
    c.execute(text("CREATE SCHEMA procmon"))
from procmon.models import Base, AiCall, AiTrip, Process, Project  # noqa: E402
Base.metadata.create_all(engine)
from flask import Flask  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402
from procmon import ai_env, ai_usage, emailer, photon_client, provider_usage, tripwire  # noqa: E402

bad = []
def ok(name, cond, extra=""):
    print(("ok   " if cond else "FAIL ") + name, extra if not cond else ""); cond or bad.append(name)

sent = []
photon_client.PHOTON_SHARED_SECRET = "x"; os.environ["PROCMON_NOTIFY_PHONE"] = "test"
emailer.PROCMON_NOTIFY_EMAIL = "test@example.test"
fail = {"on": True}
def fake_text(phone, said):
    if fail["on"]: raise photon_client.PhotonError("down")
    sent.append(("text", said))
def fake_mail(to, subject, body, html=None):
    if fail["on"]: raise RuntimeError("down")
    sent.append(("email", subject))
photon_client.send_imessage, emailer.send_email = fake_text, fake_mail
provider_usage.configured = lambda: {"anthropic": False, "openai": False}
os.environ.pop("PROCMON_AI_DAILY_LIMIT", None)

with pdb.get_session() as db:
    for n in ("pomtrader", "procmon"):
        db.add(Project(name=n))
with pdb.get_session() as db:
    PID = {p.name: str(p.id) for p in db.query(Project)}

def sync(events=(), project="pomtrader", process="scheduler", **more):
    return ai_usage.sync(dict({"project_id": PID[project], "process": process, "categories": [], "events": list(events), "shim": 3}, **more))
def event(dollars, model="claude-sonnet-5", cat="notes", ts=None, provider="anthropic"):      # $10 per million out
    return {"ts": ts or time.time(), "category": cat, "status": "ok", "provider": provider, "model": model, "output_tokens": int(dollars * 1e5)}

tripwire.LIMIT_FILE = Path(tempfile.mkdtemp(prefix="tripwire-")) / "ai_limit.json"      # never the owner's own setting
ok("default limit is $10", tripwire.limit() == 10)
for wrong in (None, "abc", 0, -5, 501, float("nan")):
    try: tripwire.set_limit(wrong); ok("refused: %r" % wrong, False)
    except ValueError: ok("refused: %r" % wrong, tripwire.limit() == 10)
tripwire.set_limit("25.5"); ok("limit set to $25.50", tripwire.limit() == 25.5 and tripwire.status()["allowance"] == 25.5)
tripwire.set_limit(10)
a = sync([event(6)]); ok("$6: AI on", a["enabled"] and not tripwire.active())
yesterday = (tripwire.day_start() - timedelta(minutes=5) - datetime(1970, 1, 1)).total_seconds()
a = sync([event(50, ts=yesterday)]); ok("yesterday's $50 doesn't count", a["enabled"])
a = sync([event(900, provider="ahia", model="x")]); ok("ahïa is free", a["enabled"])
a = sync([event(3.99)]); ok("$9.99: AI on", a["enabled"], tripwire.today())
a = sync([event(0.02, cat="last straw")]); ok("past $10: off in the same answer", a["enabled"] is False)
ok("off for another app", sync(project="procmon", process="other")["enabled"] is False)
time.sleep(0.5); ok("alerts failed: not marked told", tripwire.active()["told"] is None)
fail["on"] = False; tripwire._tell(); ok("retried: text and email", [k for k, _ in sent] == ["text", "email"], sent)
ok("the text says how much and what", "$10.01" in sent[0][1] and "pomtrader, notes" in sent[0][1], sent[0][1])
tripwire._tell(); ok("told once", len(sent) == 2)
tripwire._state.update(loaded=False, trip=None); ok("still off after procmon restarts", sync()["enabled"] is False)
with pdb.get_session() as db:
    ok("one trip on record", db.query(AiTrip).count() == 1)
s = tripwire.resume(); ok("back on, another $10 allowed", sync()["enabled"] and abs(s["allowance"] - 20.01) < 0.001, s)
ok("a lever that was off stays off", (ai_usage.set_lever(PID["procmon"], "", False), sync(project="procmon")["enabled"])[1] is False)
ai_usage.set_lever(PID["procmon"], "", True)
a = sync([event(9.5)]); ok("$19.51 after turning on: on", a["enabled"])
a = sync([event(1)]); ok("and trips again at the new allowance", a["enabled"] is False); tripwire.resume()
with pdb.get_session() as db: db.query(AiCall).delete(); db.query(AiTrip).delete()
a = sync([event(4.2, model="brand-new-model")]); ok("an unpriced model counts ($25 per million out)", a["enabled"] is False, tripwire.today()); tripwire.resume()
with pdb.get_session() as db: db.query(AiCall).delete(); db.query(AiTrip).delete()
from procmon import ai_calllog, ai_routes  # noqa: E402
ai_routes.pomtrader_jobs = lambda: {"notes": {"label": "Morning notes", "what": "Writes them."}}
now = time.time()
sync([event(3, ts=now - 60), event(0.5, ts=now - 7200, cat="chat"), event(0, ts=now - 30, provider="ahia", model="x")])
sync([event(0.5, ts=now - 10)], project="procmon", process="web")
log = ai_calllog.call_log("24h")
ok("call log: total, hours and apps agree", log["total"] == {"calls": 4, "cost": 4.0, "unpriced": 0}
   and abs(sum(s["cost"] for s in log["slots"]) - 4) < 1e-6 and [(a["app"], a["share"]) for a in log["by_app"]] == [("pomtrader", 87.5), ("procmon", 12.5)], log)
ok("call log: newest first, with what, where and share", [(c["use"], c["where"], c["share"]) for c in log["calls"]]
   == [("notes", "web", 12.5), ("Morning notes", "scheduler", 0.0), ("Morning notes", "scheduler", 75.0), ("chat", "scheduler", 12.5)], log["calls"])
one = ai_calllog.call_log("24h", project_id=PID["pomtrader"], sort="cost", limit=1)
ok("call log: filtered keeps the whole's shares, pages on", one["matched"] == {"calls": 3, "cost": 3.5, "share": 87.5} and one["more"]
   and one["calls"][0]["cost"] == 3.0 and one["total"]["cost"] == 4.0, one)
slot = max(log["slots"], key=lambda s: s["cost"])
ok("call log: an hour's calls add up to its bar", ai_calllog.call_log("24h", start=slot["start"], end=slot["end"])["matched"]["cost"] == round(slot["cost"], 4))
with pdb.get_session() as db: db.query(AiCall).delete()
sync([event(4)]); tripwire.set_limit(3); ok("lowered below today's cost: off now", sync()["enabled"] is False)
tripwire.set_limit(50); ok("raising it doesn't turn AI on by itself", sync()["enabled"] is False)
ok("turning on uses the new limit", abs(tripwire.resume()["allowance"] - 54) < 0.001 and sync()["enabled"]); tripwire.set_limit(10)
with pdb.get_session() as db: db.query(AiCall).delete(); db.query(AiTrip).delete()
provider_usage.configured = lambda: {"anthropic": True}
hour = datetime.utcnow().strftime("%Y-%m-%dT%H:00:00Z")
provider_usage.summary = lambda force=False: {"providers": {"anthropic": {"hourly": [{"start": hour, "unaccounted_cost": 10.5}, {"start": "2020-01-01T00:00:00Z", "unaccounted_cost": 99}]}}}
ok("billed but unrecorded spending trips it", (tripwire.check() or {}).get("detail", {}).get("unseen") == 10.5); tripwire.resume()
provider_usage.configured = lambda: {"anthropic": False}
with pdb.get_session() as db: db.query(AiCall).delete(); db.query(AiTrip).delete()

# ---- hand-run scripts, for real: this Python, the watch file, a fake provider --------------------------------------------
app = Flask("t"); app.secret_key = "t"; tripwire.register(app)
from flask import jsonify, request  # noqa: E402
@app.route("/api/ai/sync", methods=["POST"])
def _sync():
    if request.headers.get("X-Procmon-AI-Token") != "tok": return jsonify({}), 401
    return jsonify(ai_usage.sync(request.get_json()))
srv = make_server("127.0.0.1", 18631, app, threaded=True); threading.Thread(target=srv.serve_forever, daemon=True).start()

class Provider(http.server.BaseHTTPRequestHandler):
    hits = 0
    def do_POST(self):
        Provider.hits += 1; self.rfile.read(int(self.headers["Content-Length"]))
        body = json.dumps({"model": "claude-sonnet-5", "content": [], "usage": {"input_tokens": 1, "output_tokens": 300000}}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass
fake = http.server.ThreadingHTTPServer(("127.0.0.1", 18632), Provider); threading.Thread(target=fake.serve_forever, daemon=True).start()

tmp = Path(tempfile.mkdtemp(prefix="tripwire-")); proj = tmp / "pomtrader"; proj.mkdir()
site = proj / ".venv/lib/python3.11/site-packages"; site.mkdir(parents=True); (proj / ".venv/pyvenv.cfg").write_text("")
ok("watch file goes into a venv", tripwire.install_watch(tmp) == 1 and (site / tripwire.WATCH_FILE).exists())
tripwire.DEVELOPMENT = tmp.resolve()
CALL = {"httpx": "import httpx; h=httpx; r=httpx.post(U, json=B, headers=H); print(r.status_code)",
        "requests": "import requests; r=requests.post(U, json=B, headers=H); print(r.status_code)",
        "aiohttp": "import aiohttp, asyncio\nasync def go():\n async with aiohttp.ClientSession() as s:\n  async with s.post(U, json=B, headers=H) as r:\n   d=await r.json(); print(r.status, d['usage']['output_tokens'])\nasyncio.run(go())"}
def script(kind, linger=False):
    # the fake provider stands in for api.anthropic.com by name
    f = proj / f"grade_{kind}.py"
    f.write_text("import sys, time\nU='http://127.0.0.1:18632/v1/messages'; B={'model':'claude-sonnet-5'}; H={'x-api-key':'k'*40}\n"
                 + CALL[kind] + "\nm=sys.modules['_procmon_outside_shim']\n" + ("time.sleep(30)" if linger else ""))
    boot = (f"import site,sys; site.addsitedir({str(site)!r}); sys.argv=[{str(f)!r}]\n"
            "import importlib.util as u, sys\n"
            "[w for w in sys.meta_path if type(w).__name__=='_Watch'] or sys.exit('no watch')\n"
            f"import {kind}\nm=sys.modules['_procmon_outside_shim']; m._AI_HOSTS['127.0.0.1']='anthropic'\n"
            f"exec(compile(open({str(f)!r}).read(), {str(f)!r}, 'exec'))")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PROCMON_AI")}
    env.update(PROCMON_AI_URL="http://127.0.0.1:18631", PROCMON_AI_TOKEN="tok", HOME=str(tmp / "home"))
    return subprocess.Popen([sys.executable, "-c", boot, str(f)], cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
have = [k for k in CALL if subprocess.run([sys.executable, "-c", f"import {k}"], capture_output=True).returncode == 0]
print("libraries here:", have)
for kind in have:
    with pdb.get_session() as db: db.query(AiCall).delete()
    out, err = script(kind).communicate(timeout=30)
    with pdb.get_session() as db:
        rows = [(str(r.project_id), r.category, r.output_tokens, r.cost) for r in db.query(AiCall)]
    ok(f"{kind}: a hand-run script's call is recorded under its project", rows == [(PID["pomtrader"], f"script: grade_{kind}.py", 300000, 3.0)] or
       (len(rows) == 1 and rows[0][:3] == (PID["pomtrader"], f"script: grade_{kind}.py", 300000)), (rows, out, err[-400:]))
with pdb.get_session() as db: db.query(AiCall).delete()
tripwire._scripts.clear()
real_apps = tripwire._apps; tripwire._apps = lambda: (set(), real_apps()[1])   # this shell may itself be under launchd
os.environ.pop("PROCMON_ID", None)
with pdb.get_session() as db: db.add(Process(project_id=PID["pomtrader"], name="live", command="cd x && python grade_requests.py --live"))
first, app_by_hand = script(have[0], linger=True), script("requests", linger=True); time.sleep(6)
ok("one lingering script, under the limit: running", first.poll() is None and not tripwire.active())
sync([event(5)])
ok("limit passed: the script is ended", first.wait(timeout=10) != 0 and tripwire.active()["detail"]["ended"] == [f"grade_{have[0]}.py"], tripwire.active())
time.sleep(1); ok("an app of procmon's, restarted by hand, is left running", app_by_hand.poll() is None)
app_by_hand.kill()
before = Provider.hits
for kind in have:
    out, err = script(kind).communicate(timeout=30)
    ok(f"{kind}: a new script's call is refused, never sent", Provider.hits == before and ("403" in out or "turned off in procmon" in err), (out, err[-300:]))
srv.shutdown(); engine.dispose()
print("all passed" if not bad else f"{len(bad)} failed: {bad}"); sys.exit(bool(bad))
