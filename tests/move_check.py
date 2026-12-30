"""Moving a project (move.py) end to end with nothing real: two throwaway Postgres servers, this process as the hub and a second one as
"the other computer", linked the ordinary way. A small app with a database, files and settings is moved there, moved back, and made to
fail on purpose. Harbor and Cloudflare are stand-ins; its pieces really go through the link, encrypted.
    cd ~/Development && python3.11 -m procmon.tests.move_check [moves | update | standby | hot]
hot (hot.py): the toy on both computers with one database, either one failing, a switch, and off again.
standby (standby.py) uses a third computer: copies on a timer, a planned switch, a main computer that dies, and its return.
"""
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

BIN = Path("/Applications/Postgres.app/Contents/Versions/16/bin")
CODE = Path(__file__).resolve().parents[1]
NODE = len(sys.argv) > 1 and sys.argv[1] == "node"
SIDE = sys.argv[5] if NODE else "hub"
PART = "" if NODE else "".join(sys.argv[1:])             # "moves", "update" or "standby": a part of it, to run side by side
T = Path(sys.argv[2]) if NODE else Path(tempfile.mkdtemp(prefix="mv", dir="/tmp")).resolve()


def free() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def env(side: str, pg: int, **more) -> dict:
    out = {k: "" for line in (CODE / ".env").read_text().splitlines() if (m := re.match(r"([A-Z_]+)=", line)) for k in [m[1]]}   # none of the real settings
    return {**out, "PROCMON_DATABASE_URL": f"postgresql+psycopg2://admin@127.0.0.1:{pg}/postgres", "PROCMON_MACHINE": side,
            "PROCMON_PROJECTS_ROOT": str(T / side), "PROCMON_MOVE_DIR": str(T / f"{side}-moves"), "PROCMON_LOG_DIR": str(T / f"{side}-logs"),
            "PROCMON_ROLE": "live" if side == "hub" else "standby", "FLASK_SECRET_KEY": "x", "PROCMON_PASSWORD": secrets.token_hex(8), **more}


if NODE:                                                # ---- the other computer
    os.environ.update(env(SIDE, int(sys.argv[3]), PROCMON_HUB_URL=sys.argv[4], PROCMON_HUB_TOKEN=os.environ["TOKEN"]))
    from procmon import db, link, move
    from procmon.app import app
    db.init_db()
    move.PIECE, move.START_WAIT = 200_000, 6
    room = move.OPS["room"]
    move.OPS["room"] = lambda ports, **k: room(ports=[], **k)          # both "computers" are this one, so its port is taken until it stops
    from procmon import hot
    hot.start()
    link.link_loop(app)
    sys.exit()

pg_a, pg_b, pg_c, web, hub_port = free(), free(), free(), free(), free()
SERVERS = [("a", pg_a), ("b", pg_b)] + ([("c", pg_c)] if PART == "standby" else [])
for name, port in SERVERS:
    subprocess.run([BIN / "initdb", "-D", T / name, "-U", "admin", "-A", "trust", "--no-sync"], check=True, capture_output=True)
    subprocess.run([BIN / "pg_ctl", "-D", T / name, "-w", "-l", T / f"{name}.log", "-o", f"-p {port} -k {T} -c listen_addresses=127.0.0.1", "start"],
                   check=True, capture_output=True)
if PART == "hot":
    fake = T / "cloudflared"                            # its part: says it's in the tunnel for as long as it runs
    fake.write_text(f"""#!/bin/sh
[ -n "$TUNNEL_TOKEN" ] || exit 1
f={T}/in-$PROCMON_MACHINE; echo "$@" > $f; trap 'rm -f $f; exit 0' TERM INT; while :; do sleep 0.2; done
""")
    fake.chmod(0o755)
    os.environ.update(PROCMON_CLOUDFLARED=str(fake), PROCMON_HOT_TEST_PORT=str(free()))
os.environ.update(env("hub", pg_a, PROCMON_BASE_URL=f"http://127.0.0.1:{hub_port}", PROCMON_HUB_URL=""))
(T / "hub").mkdir()
(T / "other").mkdir()
(T / "third").mkdir()

import logging  # noqa: E402

import psycopg2  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402

from procmon import computers, db, link, move  # noqa: E402
from procmon.app import app  # noqa: E402
from procmon.models import NodeLink, Process, Project  # noqa: E402

computers.STATE = T / "computers.json"
logging.getLogger("werkzeug").setLevel(logging.ERROR)
move.PIECE = 200_000
failures = []
from procmon import send_update as up  # noqa: E402


def check(label, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + label + (f"  -- {str(detail)[:600]}" if not ok else ""), flush=True)
    if not ok:
        failures.append(label)


class Shelf(dict):
    """Harbor's part."""
    def ready(self): return ""
    def put(self, folder, name, data): self[folder, name] = data
    def get(self, folder, name): return self[folder, name]


class Cloud:
    """Cloudflare's part: which computer answers for toy.example."""
    at, broken = "hub", False
    def rules(self): return [{"host": "toy.example", "service": f"http://localhost:{web}", "tunnel": Cloud.at, "name": Cloud.at, "acct": "x"},
                             {"host": "friend.example", "service": "http://localhost:5999", "tunnel": Cloud.at, "name": "x", "acct": "x"}]
    def of(self, computer, hub): return {"id": "hub" if hub else computer, "name": computer, "ok": True}
    def point(self, host, service, to, keep=None): Cloud.at = to["id"]


move._store, move.tunnels = Shelf(), Cloud
room = move.OPS["room"]
move.OPS["room"] = lambda ports, **k: room(ports=[], **k)          # as in the other one: its port is taken until it stops
real_http = move._http
move._http = lambda url: (503 if Cloud.broken and Cloud.at == "other" else real_http(f"http://127.0.0.1:{web}/")) if url.startswith("https://") else real_http(url)

TOY = '''
import os, sys, json, psycopg2
from http.server import BaseHTTPRequestHandler, HTTPServer
env = dict(l.strip().split("=", 1) for l in open(".env") if "=" in l)
if os.path.exists("fail") and os.environ["PROCMON_MACHINE"] == "other": sys.exit(3)
SCHEMA = "toy"
db = psycopg2.connect(os.environ.get("TOY_DATABASE_URL") or env["TOY_DATABASE_URL"]); db.autocommit = True; c = db.cursor()
c.execute("CREATE SCHEMA IF NOT EXISTS toy"); c.execute("CREATE TABLE IF NOT EXISTS toy.visits (id serial primary key, note text)")
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/add": c.execute("INSERT INTO toy.visits(note) VALUES (%s)", ("Zoë; 'quoted'",))
        c.execute("SELECT count(*), max(note) FROM toy.visits"); n, note = c.fetchone()
        out = json.dumps({"on": os.environ["PROCMON_MACHINE"], "n": n, "note": note, "friend": env["FRIEND"], "secret": env["TOY_SECRET"],
                          "notes": open("data/notes.txt").read(), "gone": os.path.exists("data/gone.txt"), "extra": os.environ.get("EXTRA")}).encode()
        self.send_response(200); self.end_headers(); self.wfile.write(out)
    def log_message(self, *a): pass
port = int(sys.argv[2])
if "hot_toy" in (os.environ.get("TOY_DATABASE_URL") or ""): port = int(os.environ["PROCMON_HOT_TEST_PORT"])
HTTPServer(("127.0.0.1", port), H).serve_forever()
'''


def toy(path="/"):
    with urllib.request.urlopen(f"http://127.0.0.1:{web}{path}", timeout=5) as r:
        return json.loads(r.read())


def go(to, project="toy"):
    m = move.begin(project, to)
    end = time.time() + 150
    while time.time() < end and move._state(m["id"])["status"] == "running":
        time.sleep(0.3)
    return move._state(m["id"])


class Done(Exception):
    pass


def start_node(name: str, pg: int, token: str):
    log = open(T / f"{name}.log2", "a")
    return subprocess.Popen([sys.executable, "-m", "procmon.tests.move_check", "node", str(T), str(pg), f"http://127.0.0.1:{hub_port}", name],
                            env={**os.environ, "TOKEN": token}, stdout=log, stderr=log, cwd=CODE.parent)


def wait_for(fn, secs=40):
    end = time.time() + secs
    while time.time() < end:
        try:
            if fn():
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.3)
    return False


node = third = None
try:
    db.init_db()
    server = make_server("127.0.0.1", hub_port, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    token = secrets.token_urlsafe(24)
    with db.get_session() as s:
        NodeLink.__table__.create(s.get_bind(), checkfirst=True)
        s.add(NodeLink(name="other", token_hash=link._sha(token), platform="darwin"))
    node = start_node("other", pg_b, token)
    if PART == "standby":
        token3 = secrets.token_urlsafe(24)
        with db.get_session() as s:
            s.add(NodeLink(name="third", token_hash=link._sha(token3), platform="darwin"))
        third = start_node("third", pg_c, token3)

    # ---- the project
    home = T / "hub/toy"
    (home / "data").mkdir(parents=True)
    (home / "app.py").write_text(TOY)
    (home / "data/notes.txt").write_text("one")
    (home / "data/gone.txt").write_text("x")
    (home / "data/big.bin").write_bytes(os.urandom(900_000))
    (home / "requirements.txt").write_text("psycopg2-binary>=2.9\n")
    password = secrets.token_hex(16)
    (home / ".env").write_text(f"# settings\nTOY_DATABASE_URL=postgresql://admin@localhost:{pg_a}/postgres\nFRIEND=http://localhost:5999/api\n"
                               f"TOY_SECRET={password}\n")
    def git(*a):
        subprocess.run(["git", "-C", home, "-c", "user.name=t", "-c", "user.email=t@example.com", *a], check=True, capture_output=True)

    (home / ".gitignore").write_text(".env\n.venv\ndata/\nfail\n__pycache__\n")
    (home / "old.txt").write_text("old")
    (home / "page.txt").write_text("v1")
    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-qm", "first")
    subprocess.run([sys.executable, "-m", "venv", home / ".venv"], check=True)
    subprocess.run([home / ".venv/bin/python", "-m", "pip", "install", "-q", "--disable-pip-version-check", "psycopg2-binary"], check=True)
    with db.get_session() as s:
        p = Project(name="toy", public_url="https://toy.example")
        s.add(p)
        s.flush()
        r = Process(project_id=p.id, name="server", command="{root}/toy/.venv/bin/python app.py --port " + str(web), working_dir="{root}/toy",
                    env_vars={"EXTRA": "kept"}, autostart=True, desired_state="stopped", log_path=str(T / "hub-logs/toy.log"))
        s.add(r)
        s.add(Process(project_id=p.id, name="nightly", command="{root}/toy/.venv/bin/python app.py --port 1", working_dir="{root}/toy",
                      run_mode="scheduled", schedule_cron="0 3 * * *", desired_state="stopped", log_path=str(T / "hub-logs/n.log")))
        s.flush()
        rid = r.id
    assert move._act(rid, "start")["ok"]
    for _ in range(50):
        try:
            toy("/add")
            break
        except OSError:
            time.sleep(0.2)
    first = toy("/add")
    check("the toy runs on the hub", first["on"] == "hub" and first["n"] == 2, first)
    for _ in range(100):
        if all(n["ok"] for n in link.statuses()):
            break
        time.sleep(0.2)

    if PART == "standby":
        from procmon.tests import standby_part
        standby_part.run(sys.modules["__main__"])
        raise Done
    if PART == "hot":
        from procmon.tests import hot_part
        hot_part.run(sys.modules["__main__"])
        raise Done

    # ---- what would happen
    p = move.plan("toy", "other")
    check("plan: nothing in the way", p["block"] == [] and p["facts"]["schemas"] == ["toy"] and p["facts"]["ports"][0] == web, (p["block"], p["facts"]))
    check("plan: another app on localhost gets its web address", p["links"] == {"5999": "https://friend.example"}, p["links"])
    check("plan never says a setting's value", password not in json.dumps(p, default=str))
    for to, why in (("KVMDPROVIDER", "patient"), ("hub", "already"), ("nowhere", "linked")):
        try:
            move.plan("toy", to)
            check(f"refuses {to}", False)
        except move.Stop as e:
            check(f"refuses {to}", why in str(e), e)
    with db.get_session() as s:
        s.get(Process, rid).live_only = True
    check("a live-only process never moves", any("live only" in b for b in move.plan("toy", "other")["block"]))
    with db.get_session() as s:
        s.get(Process, rid).live_only = False

    # ---- there. Something is written while it's being prepared: it has to arrive too
    ask = move.Side.ask

    def meanwhile(self, op, wait=120, **a):
        if op == "park" and self.name == "hub":
            toy("/add")
            (home / "data/notes.txt").write_text("two")
            (home / "data/gone.txt").unlink(missing_ok=True)
        return ask(self, op, wait, **a)
    move.Side.ask = meanwhile
    m = go("other")
    move.Side.ask = ask
    check("moved", m["status"] == "done", (m.get("error"), m["steps"], (T / "other.log2").read_text()[-800:]))
    now = toy()
    check("runs there with its data, late changes included", (now["on"], now["n"], now["notes"], now["gone"], now["note"]) == ("other", 3, "two", False, "Zoë; 'quoted'"), now)
    check("its settings came along, its links rewritten", (now["secret"], now["friend"], now["extra"]) == (password, "https://friend.example/api", "kept"), now["friend"])
    check("its web address follows it", Cloud.at == "other")
    text = (T / "other/toy/.env").read_text()
    check("it uses the other computer's database", f":{pg_b}/" in text and f":{pg_a}/" not in text)
    check("downtime is counted", 0 < m["downtime"] < 60, m["downtime"])
    print("     down for", m["downtime"], "s")
    kept = b"".join(move._store.values())
    check("what Harbor keeps is encrypted", len(move._store) > 5 and password.encode() not in kept and b"toy.visits" not in kept and b"TOY_SECRET" not in kept and b"PK\x03\x04" not in kept[:200])
    check("the move's notes hold no secret or key", password not in (move.DIR / f"{m['id']}.json").read_text() and
          json.loads((move.DIR / m["id"] / "key.json").read_text())["key"] not in (move.DIR / f"{m['id']}.json").read_text())
    check("the old copy is stopped and kept", (home / "app.py").exists() and not move._act(rid, "start")["ok"])
    from procmon import app as A
    with db.get_session() as s:
        row = A._project_view_data(s, s.query(Project).filter_by(name="toy").one())
    check("the hub says where it runs", [r["runs_on"] for r in row["processes"]] == ["other", "other"], row["processes"])
    import requests
    H = {"Authorization": "Bearer " + token}
    base = f"http://127.0.0.1:{hub_port}"
    check("pieces: closed once the move is over", requests.get(f"{base}/node-link/move/{m['id']}/prepare/0", headers=H).status_code == 403)
    check("pieces: not without a token", requests.get(f"{base}/node-link/move/{m['id']}/prepare/0").status_code == 401)
    check("routes need sign-in", requests.post(f"{base}/api/move/start", json={"project": "toy", "to": "hub"}, allow_redirects=False).status_code in (302, 401))

    if PART != "moves":
        # ---- new code for it while it runs there (send_update.py)
        far = T / "other/toy"
        s = up.status("toy")
        check("update: nothing waiting after a move", s["same"] and s["to"] == "other" and not s["uncommitted"], s)
        try:
            up.status("nothing")
            check("update: unknown project", False)
        except move.Stop:
            check("update: unknown project", True)
        (home / "app.py").write_text(TOY.replace('"extra":', '"v": 2, "extra":'))
        (home / "sub").mkdir()
        (home / "sub/new file.txt").write_text("Zoë")
        (home / "old.txt").unlink()
        check("update: edits that aren't committed stay here", up.status("toy")["same"] and up.status("toy")["uncommitted"] == 3, up.status("toy"))
        check("moving home waits for edits here", any("aren't committed" in b for b in move.plan("toy", "hub")["block"]))
        git("add", "-A")
        git("commit", "-qm", "second")
        check("moving home waits for commits that weren't sent", any("weren't sent" in b for b in move.plan("toy", "hub")["block"]))
        envs, n = (far / ".env").read_text(), toy()["n"]
        got = up.send("toy")
        now = toy()
        check("update sent: new, changed and removed files, restarted", got["status"] == "done" and now.get("v") == 2 and now["on"] == "other"
              and (far / "sub/new file.txt").read_text() == "Zoë" and not (far / "old.txt").exists(), (got, now))
        check("update leaves settings and data alone", (far / ".env").read_text() == envs and now["n"] == n and now["notes"] == "two")
        good = (home / "app.py").read_text()
        (home / "app.py").write_text("import sys; sys.exit(4)")
        (home / "page.txt").write_text("v3")
        git("commit", "-qam", "broken")
        up._keep("toy", auto=True, auto_branch="main")
        told = []
        up._tell = lambda project, why: told.append(why)
        up.tick()
        check("a broken update goes back by itself", toy().get("v") == 2 and (far / "page.txt").read_text() == "v1" and up.status("toy")["failed"], up.status("toy"))
        up.tick()
        check("and says so once", len(told) == 1 and "previous version is back" in told[0], told)
        (home / "app.py").write_text(good.replace('"v": 2', '"v": 4'))
        git("commit", "-qam", "fixed")
        (far / "page.txt").write_text("edited over there")
        up.tick()
        check("a file changed over there stops it, untouched", toy().get("v") == 2 and "page.txt" in told[-1] and (far / "page.txt").read_text() == "edited over there", told[-1])
        (far / "page.txt").write_text("v1")
        git("commit", "-q", "--allow-empty", "-m", "again")
        up.tick()
        check("automatic: the next commit goes out", toy().get("v") == 4 and (far / "page.txt").read_text() == "v3" and up.status("toy")["same"], up.status("toy"))
        git("checkout", "-q", "-b", "trying")
        (home / "page.txt").write_text("not yet")
        git("commit", "-qam", "try")
        up.tick()
        check("automatic: only from its own branch", (far / "page.txt").read_text() == "v3")
        git("checkout", "-q", "main")
        for bad in (".env", "../x", ".git/hooks/x", "a/.venv/x"):
            try:
                up._safe(str(far), bad)
                check(f"update never writes {bad}", False)
            except move.Stop:
                check(f"update never writes {bad}", True)
        check("update routes need sign-in", requests.post(f"{base}/api/code/toy/send", allow_redirects=False).status_code in (302, 401))

    # ---- and back
    toy("/add")
    (T / "other/toy/data/notes.txt").write_text("three")
    m = go("hub")
    now = toy()
    check("moved back", m["status"] == "done" and (now["on"], now["n"], now["notes"]) == ("hub", 4, "three"), (m.get("error"), m["steps"], now))
    check("coming back keeps .git and sets the earlier copy aside", (home / ".git/HEAD").exists() and up._git(str(home), "status", "--porcelain") == "" and list((T / "hub").glob("toy.before-*/app.py")))
    check("its web address came back", Cloud.at == "hub")

    if PART != "update":
        # ---- it won't start there
        (home / "fail").write_text("")
        move.START_WAIT = 6
        m = go("other")
        now = toy("/add")
        check("a start that fails goes back by itself", m["status"] == "back" and (now["on"], now["n"]) == ("hub", 5), (m["status"], m.get("error"), m["steps"][-3:]))
        (home / "fail").unlink()

        # ---- its address doesn't answer from there
        Cloud.broken = True
        answers = move.Move._answers
        move.Move._answers = lambda self: (_ for _ in ()).throw(move.Stop("toy.example doesn't answer from other")) if move._http("https://toy.example/") == 503 else None
        m = go("other")
        move.Move._answers = answers
        Cloud.broken = False
        now = toy()
        check("an address that doesn't answer goes back too", m["status"] == "back" and Cloud.at == "hub" and (now["on"], now["n"]) == ("hub", 5), (m["status"], m["steps"][-3:]))

        # ---- procmon restarts in the middle
        s0 = {**m, "id": "12290000-cutoff", "status": "running", "phase": "switch", "steps": [], "down_at": time.time(), "ran": ["server"]}
        move.Side("hub").ask("park", project="toy", to="other")
        move.Move(s0).back("procmon restarted in the middle of the move")
        check("a move cut off by a restart goes back", toy()["on"] == "hub" and move._state("12290000-cutoff")["status"] == "back")

    # ---- small parts
    t = move.translate
    check("Windows command", t("{root}/toy/.venv/bin/python run.py --port 8480", "darwin", "windows")[0] == r"{root}\toy\.venv\Scripts\python.exe run.py --port 8480")
    check("Windows command, relative and with a setting", t("A=1 .venv/bin/uvicorn x:app", "linux", "windows") == (r".venv\Scripts\uvicorn.exe x:app", {"A": "1"}))
    check("and back again", t(r"{root}\toy\.venv\Scripts\python.exe run.py", "windows", "linux")[0] == "{root}/toy/.venv/bin/python run.py")
    for cmd in ("sh x.sh", "a && b"):
        try:
            t(cmd, "darwin", "windows")
            check(f"shell line refused: {cmd}", False)
        except move.Stop:
            check(f"shell line refused: {cmd}", True)
    got = move.settings('export U="postgresql+psycopg2://admin:pw@127.0.0.1:5433/postgres?x=1"\nR=postgresql://a@db.example/x\n#U=http://localhost:5999\n', {"5999": "https://f"})
    check("settings: quotes, options and a far database stay", got == f'export U="postgresql+psycopg2://admin@127.0.0.1:{pg_a}/postgres?x=1"\nR=postgresql://a@db.example/x\n#U=http://localhost:5999\n', got)
except Done:
    pass
finally:
    for side, port in (("hub", pg_a), ("other", pg_b), ("third", pg_c)):
        try:
            c = psycopg2.connect(host="127.0.0.1", port=port, user="admin", dbname="postgres")
            q = c.cursor()
            q.execute("SELECT pid FROM procmon.processes WHERE pid IS NOT NULL")
            for (pid,) in q.fetchall():
                try:
                    if os.path.realpath(__import__("psutil").Process(pid).cwd()).startswith(str(T)):
                        os.killpg(pid, 9)
                except Exception:  # noqa: BLE001
                    pass
            c.close()
        except Exception:  # noqa: BLE001
            pass
    for n in (node, third):
        if n:
            n.kill()
    if PART == "hot":
        import psutil
        for q in psutil.process_iter():
            try:
                if q.pid != os.getpid() and q.environ().get("PROCMON_CLOUDFLARED") == str(T / "cloudflared"):
                    q.kill()
            except Exception:  # noqa: BLE001
                pass
    for name, _ in SERVERS:
        subprocess.run([BIN / "pg_ctl", "-D", T / name, "-m", "immediate", "stop"], capture_output=True)
    if failures:
        print("kept for a look:", T)
    else:
        shutil.rmtree(T, ignore_errors=True)
print("\nall passed" if not failures else f"\n{len(failures)} FAILED", flush=True)
os._exit(1 if failures else 0)
