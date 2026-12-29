"""Linked machines (link.py) end to end in one process: a hub on :18620 (procmon's routes, no create_app, so nothing
is started or stopped) and a machine's link loop calling in to it. Uses the real database read-only, apart from one
node_links row it removes. Never runs an update (that would overwrite this checkout): _update is stubbed.
    cd ~/Development && /opt/homebrew/bin/python3.11 -m procmon.tests.link_check
"""
import io
import os
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

sys.path.insert(0, os.path.expanduser("~/Development"))
for line in Path(os.path.expanduser("~/Development/procmon/.env")).read_text().splitlines():
    line = line.split(" #")[0].strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
HUB = "http://127.0.0.1:18620"
os.environ["PROCMON_BASE_URL"] = HUB

import requests  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402

from procmon import computers, link  # noqa: E402
from procmon.app import app  # noqa: E402
from procmon.db import get_session  # noqa: E402
from procmon.models import NodeLink  # noqa: E402

computers.STATE = Path(tempfile.mkdtemp()) / "computers.json"      # not the hub's own notes
failures = []
NAME = "link-check-node"


def check(label, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + label + (("  -- " + str(detail)[:300]) if not ok and detail != "" else ""))
    if not ok:
        failures.append(label)


with get_session() as db:
    NodeLink.__table__.create(db.get_bind(), checkfirst=True)
    from procmon.models import NodeInvite
    NodeInvite.__table__.create(db.get_bind(), checkfirst=True)

server = make_server("127.0.0.1", 18620, app, threaded=True)
threading.Thread(target=server.serve_forever, daemon=True).start()
client = app.test_client()
with client.session_transaction() as s:
    s["authenticated"] = True

try:
    check("excluded: KVMDPROVIDER in any spelling", link.excluded("KVMDPROVIDER") and link.excluded("kvmd-provider.local")
          and not link.excluded("birkbluff"))
    check("invite needs sign-in", app.test_client().post("/api/nodes/invite").status_code in (302, 401))
    inv = client.post("/api/nodes/invite").get_json()
    code = inv["code"]
    check("invite: three install lines with the code", all(code in c for c in inv["commands"].values())
          and inv["commands"]["windows"].startswith("irm "), inv)

    r = requests.get(HUB + "/install.sh", params={"code": code})
    check("install.sh: hub and code filled in", r.status_code == 200 and f"HUB='{HUB}'" in r.text
          and f"CODE='{code}'" in r.text and "__HUB__" not in r.text, r.text[:200])
    r2 = requests.get(HUB + "/install.ps1", params={"code": code})
    check("install.ps1: hub and code filled in", r2.status_code == 200 and f"$Code = '{code}'" in r2.text)
    check("install.sh: a wrong code is refused", requests.get(HUB + "/install.sh", params={"code": "nope"}).status_code == 403)
    syntax = subprocess.run(["bash", "-n"], input=r.text, capture_output=True, text=True)
    check("install.sh parses", syntax.returncode == 0, syntax.stderr)
    for sh in ("deploy/mac/setup.sh", "deploy/linux/setup.sh"):
        res = subprocess.run(["bash", "-n", os.path.join(link.HERE, sh)], capture_output=True, text=True)
        check(f"{sh} parses", res.returncode == 0, res.stderr)

    b = requests.get(HUB + "/node-link/bundle", params={"code": code})
    names = zipfile.ZipFile(io.BytesIO(b.content)).namelist() if b.status_code == 200 else []
    check("bundle: procmon's committed code + VERSION", "projects/procmon/app.py" in names
          and "projects/procmon/VERSION" in names and not any(n.endswith("/.env") for n in names), b.status_code)
    check("bundle: refused without a code or token", requests.get(HUB + "/node-link/bundle").status_code == 401)

    r = requests.post(HUB + "/node-link/join", json={"code": code, "machine": "KVMDPROVIDER"})
    check("join: KVMDPROVIDER refused", r.status_code == 403 and "patient" in r.json()["error"], r.text)

    env = tempfile.NamedTemporaryFile("w", suffix=".env", delete=False)
    env.write("PROCMON_PORT=8600\nPROCMON_HUB_TOKEN=old\n")
    env.close()
    out = subprocess.run([sys.executable, "-m", "procmon.link", "join", HUB, code, env.name, NAME],
                         cwd=os.path.expanduser("~/Development"), capture_output=True, text=True, timeout=60)
    text = open(env.name).read()
    check("join CLI: linked, token written, old line replaced", out.returncode == 0 and text.count("PROCMON_HUB_TOKEN=") == 1
          and f"PROCMON_HUB_URL={HUB}" in text and "PROCMON_PORT=8600" in text, out.stderr or text)
    check("join: the code works once", requests.post(HUB + "/node-link/join", json={"code": code, "machine": "x"}).status_code == 403)
    token = [l.split("=", 1)[1] for l in text.splitlines() if l.startswith("PROCMON_HUB_TOKEN=")][0]
    with get_session() as db:
        row = db.get(NodeLink, NAME)
        check("hub keeps only the token's hash", row is not None and token not in row.token_hash and len(row.token_hash) == 64)
    os.unlink(env.name)

    check("poll: a wrong token is refused", requests.post(HUB + "/node-link/poll", headers={"Authorization": "Bearer x"}).status_code == 401)

    # the machine's side, in this process
    os.environ["PROCMON_HUB_URL"], os.environ["PROCMON_HUB_TOKEN"] = HUB, token
    real_update, link._update = link._update, lambda: {"ok": True, "version": "stub", "note": "stubbed"}
    link.start(app)
    for _ in range(40):
        rows = {n["name"]: n for n in client.get("/api/nodes").get_json()}
        if rows.get(NAME, {}).get("ok"):
            break
        time.sleep(0.5)
    n = rows.get(NAME, {})
    check("machine shows online on /api/nodes with its projects and version", n.get("ok") and n.get("linked")
          and len(n.get("projects", [])) > 0 and n.get("version") == link.version(), {k: n.get(k) for k in ("ok", "version", "error")})

    t0 = time.time()
    r = client.post(f"/nodes/{NAME}/processes/00000000-0000-0000-0000-000000000000/start")
    took = time.time() - t0
    check("action reaches the machine and its answer comes back (no such process)", r.status_code >= 400
          and r.get_json().get("ok") is False, (r.status_code, r.get_json()))
    check("...within a few seconds, not a poll cycle", took < 5, round(took, 1))
    r = client.get(f"/nodes/{NAME}/processes/00000000-0000-0000-0000-000000000000/logs")
    check("log request round trip", r.status_code == 404 and "no such process" in r.get_json()["log"], r.get_json())
    r = client.post(f"/api/nodes/{NAME}/update").get_json()
    check("update command round trip (stubbed)", r.get("ok") and r.get("version") == "stub", r)
    r = client.post("/api/nodes/not-a-machine/update")
    check("update: unknown machine 404", r.status_code == 404)

    # the real update, into a scratch folder standing in for procmon's own
    scratch = tempfile.mkdtemp(prefix="procmon-upd-")
    open(os.path.join(scratch, ".env"), "w").write("KEEP=1\n")
    open(os.path.join(scratch, "app.py"), "w").write("old")
    real_here, link.HERE = link.HERE, scratch
    restarted = []
    real_restart, link._restart_self = link._restart_self, (lambda: restarted.append(1))
    res = real_update()
    time.sleep(0.5)
    check("update: code swapped in, .env kept, pip ran, restart asked for", res.get("ok")
          and open(os.path.join(scratch, "app.py")).read() != "old"
          and open(os.path.join(scratch, ".env")).read() == "KEEP=1\n" and os.path.exists(os.path.join(scratch, "VERSION"))
          and restarted, res)
    link.HERE, link._restart_self = real_here, real_restart
    import shutil
    shutil.rmtree(scratch, ignore_errors=True)

    check("unlink", client.delete(f"/api/nodes/{NAME}").get_json().get("ok"))
    check("unlinked machine gone from /api/nodes", NAME not in {n["name"] for n in client.get("/api/nodes").get_json()})
finally:
    with get_session() as db:
        row = db.get(NodeLink, NAME)
        if row:
            db.delete(row)
            db.commit()
    server.shutdown()

print("\n%d failed" % len(failures) if failures else "\nall passed", flush=True)
os._exit(1 if failures else 0)
