"""The iPhone app's buttons and Edit, end to end on a scratch database with harmless `sleep` processes: the app's token
on the web page's own routes, and a linked computer's edit through hub and link. Creates and drops procmon_controlscheck;
never touches procmon's own rows.   cd ~/Development && /opt/homebrew/bin/python3.11 -m procmon.tests.controls_check
With `serve PORT` it stays up for the simulator instead, printing nothing secret, until stopped."""
import getpass, os, subprocess, sys, tempfile, time
from pathlib import Path

PSQL = next((p for p in ("/Applications/Postgres.app/Contents/Versions/16/bin/psql",) if os.path.exists(p)), "psql")
ME, NAME = getpass.getuser(), "procmon_controlscheck"


def sql(q):
    subprocess.run([PSQL, "-h", "127.0.0.1", "-p", "5433", "-U", ME, "-d", "postgres", "-qc", q], check=True, stderr=subprocess.DEVNULL)


sql(f"DROP DATABASE IF EXISTS {NAME}"); sql(f"CREATE DATABASE {NAME}")
tmp = Path(tempfile.mkdtemp())
os.environ.update(PROCMON_DATABASE_URL=f"postgresql+psycopg2://{ME}@127.0.0.1:5433/{NAME}", PROCMON_SECRET_KEY="controls-check",
                  AHIA_ID_URL="", AHIA_ID_KEY="", PROCMON_PASSWORD="scratch-only")       # signs in to this scratch server alone
for k in ("PROCMON_DB_HOST", "PROCMON_DB_PORT", "PROCMON_NODES"):
    os.environ.pop(k, None)

from procmon import computers, db as D, link, native, nodes, process_manager as pm  # noqa: E402
native.TOKENS = tmp / "tokens.json"
computers.STATE = tmp / "computers.json"
from procmon.app import app  # noqa: E402
from procmon.models import Process, Project  # noqa: E402

D.init_db()
with D.get_session() as s:
    proj = Project(name="demo"); s.add(proj); s.flush()
    ids = {}
    for n, mode, cron in (("server", "perpetual", None), ("nightly", "scheduled", "30 7 * * 1-5")):
        p = Process(project_id=proj.id, name=n, command="sleep 600", working_dir=str(tmp), run_mode=mode, schedule_cron=cron,
                    desired_state="stopped", autostart=False, log_path=str(tmp / f"{n}.log"), db_tables=[])
        s.add(p); s.flush(); ids[n] = p.id
token = native.issue_token("check")
c, head = app.test_client(), {"Authorization": "Bearer " + token}
n_ok = 0


def check(what, cond, detail=""):
    global n_ok
    assert cond, (what, detail)
    n_ok += 1


def now(n):
    rows = c.get("/api/status", headers=head).json
    return next(p for q in rows for p in q["processes"] if p["id"] == str(ids[n]))


def act(n, a, **kw):
    return c.post(f"/processes/{ids[n]}/{a}", headers=head, **kw)


# a linked computer: the hub's link.send goes straight to that computer's own _do
link.linked_names = lambda: ["FAR"]
old = {"on": False}
link.send = lambda name, cmd, timeout=40: ({"ok": False, "error": f"unknown command {cmd['type']}", "http": 400} if old["on"] else link._do(app, cmd))
link.statuses = lambda: [dict(name="FAR", url="", linked=True, ok=True, projects=c.get("/api/status", headers=head).json)]
computers.listed = lambda n, kept: True

if len(sys.argv) > 2 and sys.argv[1] == "serve":
    from werkzeug.serving import make_server
    (tmp / "server.log").write_text("ready\n")
    Path(sys.argv[3]).write_text(token); os.chmod(sys.argv[3], 0o600)
    try:
        make_server("127.0.0.1", int(sys.argv[2]), app, threaded=True).serve_forever()
    finally:
        act("server", "stop")
    sys.exit()

try:
    check("no token, no button", app.test_client().post(f"/processes/{ids['server']}/start").headers["Location"].endswith("/login")
          and c.post(f"/processes/{ids['server']}/start", headers={"Authorization": "Bearer nope"}).status_code == 401)
    r = act("server", "start")
    check("start answers with a redirect to the page, not the sign-in", r.status_code == 302 and "/login" not in r.headers["Location"])
    a = now("server"); check("and it runs", a["status"] == "green", a)
    act("server", "restart"); b = now("server")
    check("restart: a new start time", b["status"] == "green" and b["last_started_at"] != a["last_started_at"], b)

    form = {"name": "server", "command": "sleep 601 --x 'a & b=c+d'", "working_dir": str(tmp), "autostart": "on", "only_platform": "darwin", "db_tables": "a.b, c.d"}
    check("edit", act("server", "edit", data=form).status_code == 302)
    e = now("server")
    check("saved as typed", e["command"] == form["command"] and e["autostart"] and e["only_platform"] == "darwin" and e["db_tables"] == "a.b, c.d" and not e["live_only"], e)
    check("still running until restarted", e["status"] == "green")
    r = act("nightly", "edit", data={"name": "nightly", "command": "sleep 1", "schedule_cron": "nope"})
    check("a bad schedule is refused, in words", r.status_code == 400 and b"Invalid cron" in r.data and now("nightly")["schedule_cron"] == "30 7 * * 1-5", r.data)

    far = lambda n, a, **kw: c.post(f"/nodes/FAR/processes/{ids[n]}/{a}", headers=head, **kw)
    r = far("server", "edit", data=dict(form, command="sleep 602", autostart="")); e = now("server")
    check("edit on a linked computer", r.json == {"ok": True} and e["command"] == "sleep 602" and not e["autostart"], (r.json, e))
    r = far("nightly", "edit", data={"name": "", "command": ""})
    check("its refusal comes back", r.status_code == 400 and "required" in r.json["error"], r.json)
    check("no token, no edit there", app.test_client().post(f"/nodes/FAR/processes/{ids['server']}/edit", data=form).status_code == 302 and now("server")["command"] == "sleep 602")
    check("a computer that isn't linked", c.post(f"/nodes/NOPE/processes/{ids['server']}/edit", headers=head, data=form).status_code == 404)
    old["on"] = True; r = far("server", "edit", data=form); old["on"] = False
    check("an older procmon there says to update it", "has to be updated" in r.json["error"], r.json)
    check("restart and stop there", far("server", "restart").json["ok"] and now("server")["status"] == "green" and far("server", "stop").json["ok"] and now("server")["status"] != "green")
finally:
    act("server", "stop")
    D._engine.dispose()
    sql(f"DROP DATABASE IF EXISTS {NAME} WITH (FORCE)")
print(f"controls ok: {n_ok} checks")
