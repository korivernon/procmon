"""park.py against a scratch database and real (harmless) `sleep` processes. Run:
    cd ~/Development && /opt/homebrew/bin/python3.11 procmon/tests/park_check.py
Creates and drops the database procmon_parkcheck on 127.0.0.1:5433; never touches procmon's own rows."""
import os, subprocess, sys, tempfile, time
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

PSQL = next((p for p in ("/Applications/Postgres.app/Contents/Versions/16/bin/psql", "psql") if os.path.exists(p) or p == "psql"))
import getpass
ME = getpass.getuser()
BASE = f"postgresql+psycopg2://{ME}@127.0.0.1:5433/"
subprocess.run([PSQL, "-h", "127.0.0.1", "-p", "5433", "-U", ME, "-d", "postgres", "-qc",
                "DROP DATABASE IF EXISTS procmon_parkcheck"], check=True)
subprocess.run([PSQL, "-h", "127.0.0.1", "-p", "5433", "-U", ME, "-d", "postgres", "-qc",
                "CREATE DATABASE procmon_parkcheck"], check=True)
os.environ["PROCMON_DATABASE_URL"] = BASE + "procmon_parkcheck"
for k in ("PROCMON_DB_HOST", "PROCMON_DB_PORT"):
    os.environ.pop(k, None)

from procmon import db as D, process_manager as pm
from procmon.models import Process, Project, ProcessEvent
from procmon.park import Park

started = []
try:
    D.init_db()
    tmp = Path(tempfile.mkdtemp())
    with D.get_session() as s:
        proj = Project(name="parkcheck"); s.add(proj); s.flush()
        rows = {}
        for name, state, live, plat in [("engine", "running", True, None), ("web", "running", False, None),
                                        ("worker", "running", False, None), ("idle", "stopped", False, None),
                                        ("elsewhere", "running", False, "nowhere")]:
            p = Process(project_id=proj.id, name=name, command="sleep 600", working_dir=str(tmp), run_mode="perpetual",
                        desired_state=state, autostart=True, live_only=live, only_platform=plat,
                        log_path=str(tmp / f"{name}.log"))
            s.add(p); s.flush(); rows[name] = p.id
        for name in ("engine", "web", "worker"):
            p = s.get(Process, rows[name])
            p.pid, p.process_start_time = pm.start_process(p.command, p.working_dir, {}, p.log_path, p.id)
            started.append(p.pid)
    with D.get_session() as s:
        web_pid = s.get(Process, rows["web"]).pid
    kids = subprocess.run(["pgrep", "-P", str(web_pid)], capture_output=True, text=True).stdout.split()
    keep = int(kids[0]) if kids else web_pid            # like Helm's relay: the python under procmon's sh wrapper

    pk = Park(D.get_session, Process, Project, ProcessEvent, pm, allowed=lambda p: p.only_platform != "nowhere",
              parked=tmp / "parked.json", done=tmp / "parked.done.json")
    plan = pk.plan([keep])
    names = [x["name"] for x in plan["processes"]]
    assert names == ["parkcheck / engine", "parkcheck / web", "parkcheck / worker"], names   # trading engine first
    assert [x["kept"] for x in plan["processes"]] == [False, True, False]
    assert plan["stopped"] == ["parkcheck / idle"], plan["stopped"]

    t0 = time.time()
    out = pk.park([keep], "restart", "check")
    assert sorted(out["stopped"]) == ["parkcheck / engine", "parkcheck / worker"], out
    assert out["kept"] == ["parkcheck / web"] and not out["failed"], out
    assert (tmp / "parked.json").exists()
    with D.get_session() as s:
        for n in ("engine", "worker"):
            p = s.get(Process, rows[n])
            assert p.desired_state == "stopped" and p.pid is None, (n, p.desired_state, p.pid)
        assert s.get(Process, rows["web"]).desired_state == "running"
        ev = [e.event_type for e in s.query(ProcessEvent).all()]
        assert "crashed" not in ev and ev.count("stopped") == 2, ev
    print(f"park ok ({time.time() - t0:.1f}s)")

    # parking twice keeps the first list (what was running before any of this)
    again = pk.park([keep], "restart", "check")
    assert again["parked"] == 3, again

    # the power-off didn't happen: everything comes back, the kept one is left as it is
    st = pk.status()
    assert sorted(st["down"]) == ["parkcheck / engine", "parkcheck / worker"] and st["running"] == ["parkcheck / web"], st
    un = pk.unpark()
    assert sorted(un["started"]) == ["parkcheck / engine", "parkcheck / worker"] and un["already"] == ["parkcheck / web"], un
    assert not (tmp / "parked.json").exists() and (tmp / "parked.done.json").exists()
    with D.get_session() as s:
        for n in ("engine", "worker", "web"):
            p = s.get(Process, rows[n]); started.append(p.pid)
            assert p.desired_state == "running" and pm.is_actually_running(p.pid, p.process_start_time), n
    print("unpark ok")

    # a reboot: park, then everything dies with the machine, then procmon starts
    pk.park([], "restart", "check")
    with D.get_session() as s:
        web = s.get(Process, rows["web"])
        assert web.pid is None and web.desired_state == "stopped"
    handled = pk.resume_at_boot()
    assert set(rows.values()) <= handled, handled        # autostart leaves every known process to the list
    done = pk.status()["done"]
    assert sorted(done["started"]) == ["parkcheck / engine", "parkcheck / web", "parkcheck / worker"], done
    assert done["stopped_before"] == ["parkcheck / idle"], done
    with D.get_session() as s:
        assert s.get(Process, rows["idle"]).desired_state == "stopped"   # was stopped: stays stopped
        for n in ("engine", "worker", "web"):
            p = s.get(Process, rows[n]); started.append(p.pid)
            assert p.desired_state == "running" and pm.is_actually_running(p.pid, p.process_start_time), n
    assert pk.resume_at_boot() == set()                   # nothing parked: autostart as usual
    print("resume ok")
finally:
    for pid in set(x for x in started if x):
        try:
            os.killpg(pid, 15)
        except OSError:
            pass
    D._engine.dispose()
    subprocess.run([PSQL, "-h", "127.0.0.1", "-p", "5433", "-U", ME, "-d", "postgres", "-qc",
                    "DROP DATABASE IF EXISTS procmon_parkcheck"])
print("park_check passed")
