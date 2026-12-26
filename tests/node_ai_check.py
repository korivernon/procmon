"""AI calls on a linked machine, counted by the hub (node_ai.py), end to end on made-up spending: a throwaway Postgres with
one database for the hub (this process) and one for the machine (a second process), and a real app process there calling
fake providers through ai_shim. Nothing is billed, sent or turned off.
    cd ~/Development && PYTHONUNBUFFERED=1 python3.11 -m procmon.tests.node_ai_check"""
import atexit, glob, hashlib, http.server, json, logging, os, shutil, subprocess, sys, tempfile, threading, time, uuid
from datetime import datetime, timedelta
from pathlib import Path

URL = "postgresql://admin@127.0.0.1:18643/%s"
HUB, NODE, FAKE = 18641, 18644, 18642


def database(name):
    from procmon import db as pdb
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    engine = create_engine(URL % name)
    pdb._SessionLocal = sessionmaker(bind=engine)
    with engine.begin() as c:
        c.execute(text("CREATE SCHEMA IF NOT EXISTS procmon"))
    from procmon.models import Base
    Base.metadata.create_all(engine)
    return pdb


if sys.argv[1:] == ["node"]:                    # the linked machine's procmon: only its AI side
    pdb = database("node")
    from flask import Flask, jsonify, request
    from procmon import ai_usage, node_ai, tripwire
    tripwire.install_watch = lambda *a: 0
    node_ai.EVERY = 1
    app = Flask("node")

    @app.route("/api/ai/sync", methods=["POST"])
    def sync():
        return jsonify(ai_usage.sync(request.get_json()))
    node_ai.start()
    app.run("127.0.0.1", NODE, threaded=True)
    sys.exit()

BIN = next(Path(d) for d in ["/Applications/Postgres.app/Contents/Versions/latest/bin",
                             *sorted(glob.glob("/opt/homebrew/opt/postgresql*/bin"), reverse=True), "/usr/bin"]
           if subprocess.run([d + "/initdb", "--version"], capture_output=True).returncode == 0)
PG = Path(tempfile.mkdtemp(prefix="nopg-", dir="/tmp"))


def pg(*args):
    subprocess.run([str(BIN / args[0]), *args[1:]], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def pg_gone():
    subprocess.run([str(BIN / "pg_ctl"), "-D", str(PG / "d"), "-m", "immediate", "stop"], stdout=subprocess.DEVNULL)
    shutil.rmtree(PG, ignore_errors=True)


pg("initdb", "-D", str(PG / "d"), "-U", "admin", "-A", "trust", "--no-sync")
atexit.register(pg_gone)
pg("pg_ctl", "-D", str(PG / "d"), "-w", "-l", str(PG / "log"), "-o",
   f"-p 18643 -k {PG} -c listen_addresses=127.0.0.1 -c fsync=off", "start")
for name in ("hub", "node"):
    pg("createdb", "-h", "127.0.0.1", "-p", "18643", "-U", "admin", name)
for k in ("PROCMON_HUB_URL", "PROCMON_HUB_TOKEN", "PROCMON_AI_DAILY_LIMIT"):
    os.environ.pop(k, None)
pdb = database("hub")
from flask import Flask  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402
from procmon import ai_calllog, ai_routes, ai_usage, link, node_ai, provider_usage, tripwire  # noqa: E402
from procmon.models import AiCall, NodeLink, NodeProject, Project  # noqa: E402
tripwire.LIMIT_FILE = PG / "limit.json"
tripwire._tell = lambda: None
provider_usage.configured = lambda: {}
bad = []
logging.getLogger("werkzeug").setLevel(logging.ERROR)


def ok(name, cond, extra=""):
    print(("ok   " if cond else "FAIL ") + name, extra if not cond else "")
    cond or bad.append(name)


def until(what, seconds=20):
    end = time.time() + seconds
    while time.time() < end:
        got = what()
        if got:
            return got
        time.sleep(0.2)
    return what()


TOKEN = "made-up-token"
with pdb.get_session() as db:
    db.add(NodeLink(name="birkbluff", token_hash=hashlib.sha256(TOKEN.encode()).hexdigest()))
    db.add(Project(name="helm"))
hub = Flask("hub")
link.register(hub)
tripwire.register(hub)


def serve():
    s = make_server("127.0.0.1", HUB, hub, threaded=True)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


class Provider(http.server.BaseHTTPRequestHandler):
    hits = 0

    def do_POST(self):
        Provider.hits += 1
        self.rfile.read(int(self.headers["Content-Length"]))
        if self.path.endswith("/audio/speech"):
            kind, body = "audio/mpeg", b"\x00sound"
        elif self.path.endswith("/chat/completions"):
            kind, body = "text/event-stream", (b'data: {"model":"gpt-x","choices":[]}\n\ndata: {"model":"gpt-x","choices":[],'
                                               b'"usage":{"prompt_tokens":1000,"completion_tokens":200}}\n\ndata: [DONE]\n\n')
        else:
            kind, body = "application/json", json.dumps({
                "id": "m", "type": "message", "role": "assistant", "content": [], "model": "claude-sonnet-5",
                "usage": {"input_tokens": 0, "output_tokens": 100000}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


fake = http.server.ThreadingHTTPServer(("127.0.0.1", FAKE), Provider)
threading.Thread(target=fake.serve_forever, daemon=True).start()
server = serve()
home = PG / "home"
home.mkdir()
node_env = {k: v for k, v in os.environ.items() if not k.startswith("PROCMON")}
node_env.update(PROCMON_HUB_URL=f"http://127.0.0.1:{HUB}", PROCMON_HUB_TOKEN=TOKEN, HOME=str(home), PYTHONPATH=os.getcwd())
node_log = open(PG / "node.log", "w")
node = subprocess.Popen([sys.executable, "-m", "procmon.tests.node_ai_check", "node"], env=node_env, stdout=node_log, stderr=node_log)
atexit.register(node.kill)

import psycopg2  # noqa: E402


def on_node(sql, *args):
    c = psycopg2.connect(URL % "node")
    c.autocommit = True
    cur = c.cursor()
    cur.execute(sql, args)
    out = cur.fetchall() if cur.description else None
    c.close()
    return out


def node_up():
    try:
        return on_node("select 1 from pg_tables where schemaname='procmon' and tablename='ai_forwarded'")
    except psycopg2.Error:
        return False


until(node_up)
AHIA = str(uuid.uuid4())
on_node("insert into procmon.projects (id, name) values (%s, 'ahia-ai')", AHIA)

# The app: ahïa's own three ways of calling a paid API, with the fake providers standing in by address.
APP = """
import asyncio, sys, time, procmon_ai_shim as shim
shim._AI_HOSTS["127.0.0.1"] = "anthropic"; shim._AI_HOSTS["localhost"] = "openai"; shim.POLL_SECONDS = 1
import aiohttp, anthropic
def claude():
    c = anthropic.Anthropic(api_key="k"*40, base_url="http://127.0.0.1:%d", max_retries=0)
    try: c.messages.create(model="claude-sonnet-5", max_tokens=9, messages=[{"role":"user","content":"x"}]); return "sent"
    except anthropic.PermissionDeniedError: return "refused"
async def openai(path, body):
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post("http://localhost:%d/v1/"+path, json=body, headers={"Authorization":"Bearer "+"o"*40}) as r:
                if "speech" in path: await r.read()
                else:
                    async for line in r.content: pass
        return "sent"
    except aiohttp.ClientError as e: return "refused"
for line in sys.stdin:
    w = line.strip()
    print(claude() if w=="claude" else asyncio.run(openai("chat/completions", {"model":"gpt-x","stream":True})) if w=="chat"
          else asyncio.run(openai("audio/speech", {"model":"gpt-4o-mini-tts","input":"a"*900})), flush=True)
""" % (FAKE, FAKE)
shim_dir = str(Path(ai_usage.__file__).parent / "ai_shim")
app_env = dict(node_env, PYTHONPATH=shim_dir, PROCMON_AI_PROJECT=AHIA, PROCMON_AI_PROCESS="api",
               PROCMON_AI_URL=f"http://127.0.0.1:{NODE}", PROCMON_AI_TOKEN="t")
until(lambda: subprocess.run(["nc", "-z", "127.0.0.1", str(NODE)], capture_output=True).returncode == 0)
app = subprocess.Popen([sys.executable, "-c", APP], env=app_env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=node_log, text=True)
atexit.register(app.kill)


def call(what):
    app.stdin.write(what + "\n")
    app.stdin.flush()
    return app.stdout.readline().strip()


def all_sent():
    return on_node("select count(*) from procmon.ai_calls c where c.status='ok' and not exists "
                   "(select 1 from procmon.ai_forwarded f where f.call_id=c.id)")[0][0] == 0


def hub_calls():
    with pdb.get_session() as db:
        return [(r.process_name, r.provider, r.model, r.status, r.input_tokens, r.output_tokens, r.cost)
                for r in db.query(AiCall).order_by(AiCall.created_at)]


ok("a Claude call on the machine goes out", call("claude") == "sent")
ok("OpenAI chat and voice too", (call("chat"), call("speech")) == ("sent", "sent"))
rows = until(lambda: len(hub_calls()) == 3 and hub_calls())
ok("all three are on the hub, with where they ran and their tokens", [r[:6] for r in rows or []] == [
    ("api on birkbluff", "anthropic", "claude-sonnet-5", "ok", 0, 100000),
    ("api on birkbluff", "openai", "gpt-x", "ok", 1000, 200),
    ("api on birkbluff", "openai", "gpt-4o-mini-tts", "ok", 225, 1251)], (rows, hub_calls(), open(PG / "node.log").read()[-1500:]))
ok("priced on the hub", rows and rows[0][6] == 1.0 and rows[1][6] is None and abs(rows[2][6] - 0.015147) < 1e-6, rows)
ok("and in today's total", abs(tripwire.today()["spent"] - 1.025147) < 0.001, tripwire.today())
log = ai_calllog.call_log("24h")
ok("the call log shows ahia-ai", log["total"]["calls"] == 3 and log["by_app"][0]["app"] == "ahia-ai"
   and log["calls"][0]["where"] == "api on birkbluff", log["calls"])
away = node_ai.elsewhere()
ok("the dashboard leaves it out: no processes here", list(away.values()) == ["birkbluff"], away)
PIDS = {}
with pdb.get_session() as db:
    PIDS = {p.name: str(p.id) for p in db.query(Project)}
try:
    ai_routes.set_route(PIDS["ahia-ai"], "x", "anthropic", "claude-haiku-5-5")
    ok("its model can't be switched from here", False)
except ValueError as e:
    ok("its model can't be switched from here", "birkbluff" in str(e), e)

import requests  # noqa: E402
auth = {"Authorization": "Bearer " + TOKEN}
hub_ai = f"http://127.0.0.1:{HUB}/node-link/ai"
ok("a wrong token is refused", requests.post(hub_ai, json={}, headers={"Authorization": "Bearer no"}).status_code == 401)
one = {"id": str(uuid.uuid4()), "project": "Helm", "process": "agent", "category": "tasks", "provider": "anthropic", "status": "ok",
       "model": "claude-sonnet-5", "output_tokens": 1000, "at": datetime.utcnow().isoformat(), "cost": 99}
junk = [{"id": "no"}, "x", dict(one, id=str(uuid.uuid4()), status="weird"), dict(one, id=str(uuid.uuid4()), project=None)]
for _ in range(2):
    answer = requests.post(hub_ai, json={"calls": [one, *junk]}, headers=auth)
rows = [r for r in hub_calls() if r[0] == "agent on birkbluff"]
ok("sent twice, counted once; junk is skipped; the price is the hub's own", answer.status_code == 200 and len(rows) == 1 and rows[0][6] == 0.01, rows)
with pdb.get_session() as db:
    ok("a project the hub has too is the hub's", db.query(Project).count() == 2 and db.query(NodeProject).count() == 1)

ai_usage.set_lever(PIDS["ahia-ai"], "", False)
ok("ahïa's switch on the hub turns it off on the machine", until(lambda: call("chat") == "refused"))
ai_usage.set_lever(PIDS["ahia-ai"], "", True)
ok("and back on", until(lambda: call("chat") == "sent"))

until(all_sent)
server.shutdown()                               # the hub is restarting
server.server_close()
sent = len([r for r in hub_calls() if r[2] == "claude-sonnet-5" and r[3] == "ok"])
ok("hub down: AI goes on", [call("claude"), call("claude")] == ["sent", "sent"])
time.sleep(1.5)
server = serve()
ok("back up: the calls made meanwhile arrive", until(lambda: len([r for r in hub_calls() if r[2] == "claude-sonnet-5" and r[3] == "ok"]) == sent + 2, 40), len(hub_calls()) - sent)

server.shutdown()
server.server_close()
hits, went = Provider.hits, 0
for _ in range(20):
    if call("claude") == "refused":
        break
    went += 1
    time.sleep(1.5)
left = 10 - tripwire.today()["spent"]
ok("hub away for long: the machine stops itself at what was left", left <= went <= left + 2 and Provider.hits == hits + went, (went, left))
server = serve()
ok("the hub hears of it and the limit trips for everyone", until(lambda: tripwire.active(), 40) and
   tripwire.active()["detail"]["top"][0]["app"] == "ahia-ai", tripwire.today())
ok("the machine stays off", call("claude") == "refused")
tripwire.resume()
ok("turned back on here: on there", until(lambda: call("chat") == "sent"))
with pdb.get_session() as db:
    db.add(AiCall(project_id=PIDS["helm"], category="x", provider="anthropic", model="claude-sonnet-5", status="ok", cost=50))
tripwire.check()
ok("spending on this Mac past the limit stops the machine's AI too", until(lambda: call("chat") == "refused"))
ok("nothing left unsent", until(all_sent))
print("all passed" if not bad else f"{len(bad)} failed: {bad}", flush=True)
for p in (app, node):
    p.kill()
pg_gone()
os._exit(bool(bad))
