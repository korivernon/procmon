#!/usr/bin/python3
# ----------------------------------------------------------------------------
# Module     : procmon/link.py
# Description: procmon on every machine, run from one place (asked 12/25: "build out procmon as a standalone
#              application that i can have on all my machines with exception of kvmdprovider").
#
#   The machines call the hub, never the other way round, so a laptop on hotel Wi-Fi or a box behind a router needs
#   no tunnel of its own. A linked machine holds a request open to the hub (POST /node-link/poll, about 20 s), sending
#   its projects and processes each time; the hub answers it at once when there is something to do (start, stop,
#   restart, run, a log, an update) and the machine posts the answer back (/node-link/result).
#
#   Adding a machine: the hub's dashboard makes a one-time code (15 minutes) and shows the one line to paste on the
#   machine: curl .../install.sh?code=... | bash on a Mac or Linux, irm .../install.ps1?code=... | iex on Windows.
#   That installs procmon (its own Python env and Postgres, started at sign-in or boot), joins with the code and
#   keeps the hub's token (only its sha256 is stored on the hub). Running it again upgrades in place; .env is kept.
#
#   Update: the hub sends its committed code (git HEAD) to a machine that runs an older one; the machine swaps its
#   code, installs requirements and restarts procmon (the apps it runs keep running and are adopted, as always).
#
#   KVMDPROVIDER shows patient records (see Helm's patient switch): the installer and the hub both refuse it.
# ----------------------------------------------------------------------------

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime, timedelta, timezone

from flask import Blueprint, Response, jsonify, request

from procmon.auth import login_required

bp = Blueprint("link", __name__)

HERE = os.path.dirname(os.path.abspath(__file__))       # where an update writes procmon's code
REPO = HERE                                              # where the hub reads the code it hands out
EXCLUDED = ("kvmdprovider",)            # never installed on, never joined: shows patient records
POLL_HOLD = 20                          # seconds the hub holds a poll open with nothing to do
ONLINE_FOR = 75                         # seconds since the last poll that still count as online
CODE_MINUTES = 15
UA = {"User-Agent": "procmon-node/1.0"}


def excluded(name: str) -> bool:
    flat = re.sub(r"[^a-z0-9]", "", (name or "").lower())
    return any(x in flat for x in EXCLUDED)


def _sha(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


_version = (None, 0.0)


def _bundle_version() -> str:
    try:
        return open(os.path.join(HERE, "VERSION")).read().strip()
    except OSError:
        return ""


# Read once, at the start: on 12/29 VSERVER's files were swapped but its procmon kept running from the day before, and it still
# said it was the new version.
_RUNNING = _bundle_version()


def version() -> str:
    """The code this procmon runs: VERSION from an installed bundle, else the checkout's git commit (asked again each
    minute, so a hub that gets new commits offers them without a restart)."""
    global _version
    path = os.path.join(HERE, "VERSION")
    if _RUNNING:
        return _RUNNING
    if os.path.exists(path):
        return open(path).read().strip()
    if _version[0] is None or time.time() - _version[1] > 60:
        try:
            v = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=REPO, capture_output=True, text=True,
                               timeout=5).stdout.strip() or "unknown"
        except Exception:
            v = "unknown"
        _version = (v, time.time())
    return _version[0]


# ============================================================================ hub side

_nodes: dict[str, dict] = {}            # name -> {"status", "seen", "queue", "results", "cond"}
_lock = threading.Lock()


def _node(name: str) -> dict:
    with _lock:
        if name not in _nodes:
            _nodes[name] = {"status": None, "seen": 0.0, "queue": [], "results": {}, "cond": threading.Condition()}
        return _nodes[name]


def _hub_url() -> str:
    return os.environ.get("PROCMON_BASE_URL", "").rstrip("/") or request.host_url.rstrip("/")


def new_code() -> str:
    from procmon.db import get_session
    from procmon.models import NodeInvite
    code = secrets.token_urlsafe(9)
    with get_session() as db:
        db.query(NodeInvite).filter(NodeInvite.expires_at < datetime.utcnow()).delete()
        db.add(NodeInvite(code=code, expires_at=datetime.utcnow() + timedelta(minutes=CODE_MINUTES)))
        db.commit()
    return code


def _code_ok(code: str) -> bool:
    from procmon.db import get_session
    from procmon.models import NodeInvite
    if not code:
        return False
    with get_session() as db:
        row = db.get(NodeInvite, code)
        return bool(row and row.expires_at > datetime.utcnow())


def _use_code(code: str) -> None:
    from procmon.db import get_session
    from procmon.models import NodeInvite
    with get_session() as db:
        db.query(NodeInvite).filter(NodeInvite.code == code).delete()
        db.commit()


def _linked_name() -> str | None:
    """The linked machine a bearer token belongs to."""
    from procmon.db import get_session
    from procmon.models import NodeLink
    got = request.headers.get("Authorization", "")
    if not got.startswith("Bearer "):
        return None
    want = _sha(got[7:].strip())
    with get_session() as db:
        for link in db.query(NodeLink).all():
            if hmac.compare_digest(link.token_hash, want):
                return link.name
    return None


@bp.route("/api/nodes/invite", methods=["POST"])
@login_required
def invite():
    code = new_code()
    hub = _hub_url()
    return jsonify({"code": code, "minutes": CODE_MINUTES, "commands": {
        "mac": f"curl -fsSL '{hub}/install.sh?code={code}' | bash",
        # python3, not curl: a minimal Ubuntu (birkbluff) has no curl
        "linux": f"python3 -c \"import urllib.request as u; print(u.urlopen(u.Request('{hub}/install.sh?code={code}', headers={{'User-Agent': 'procmon-install'}})).read().decode())\" | bash",
        "windows": f"irm '{hub}/install.ps1?code={code}' | iex"}})


@bp.route("/install.sh")
@bp.route("/install.ps1")
def install_script():
    code = request.args.get("code", "")
    if not _code_ok(code):
        return Response("echo 'This install link has expired: make a new one on the procmon dashboard.'; exit 1\n"
                        if request.path.endswith(".sh") else
                        "Write-Output 'This install link has expired: make a new one on the procmon dashboard.'\n",
                        status=403, mimetype="text/plain")
    name = "install.sh" if request.path.endswith(".sh") else "install.ps1"
    body = open(os.path.join(HERE, "deploy", name)).read()
    body = body.replace("__HUB__", _hub_url()).replace("__CODE__", code)
    return Response(body, mimetype="text/plain")


def bundle_bytes() -> bytes:
    """procmon's committed code (git HEAD) as projects/procmon/..., plus VERSION: what deploy/*/setup.* unpack."""
    raw = subprocess.run(["git", "archive", "--format=zip", "--prefix=projects/procmon/", "HEAD"], cwd=REPO,
                         capture_output=True, timeout=60, check=True).stdout
    buf = io.BytesIO(raw)
    with zipfile.ZipFile(buf, "a") as z:
        z.writestr("projects/procmon/VERSION", version() + "\n")
    return buf.getvalue()


@bp.route("/node-link/bundle")
def bundle():
    if not (_code_ok(request.args.get("code", "")) or _linked_name()):
        return jsonify({"error": "bad code or token"}), 401
    return Response(bundle_bytes(), mimetype="application/zip",
                    headers={"Content-Disposition": "attachment; filename=procmon.zip", "X-Procmon-Version": version()})


@bp.route("/node-link/join", methods=["POST"])
def join():
    from procmon.db import get_session
    from procmon.models import NodeLink
    body = request.get_json(silent=True) or {}
    code, name = body.get("code", ""), (body.get("machine") or "").strip()[:60]
    if not _code_ok(code):
        return jsonify({"error": "this code has expired: make a new one on the dashboard"}), 403
    if not name:
        return jsonify({"error": "no machine name"}), 400
    if excluded(name):
        return jsonify({"error": f"{name} is never linked: it shows patient records"}), 403
    from procmon import machine
    if name.lower() == machine.name().lower():
        return jsonify({"error": f"{name} is this hub"}), 400
    token = secrets.token_urlsafe(32)
    with get_session() as db:
        link = db.get(NodeLink, name) or NodeLink(name=name)
        link.token_hash = _sha(token)
        link.platform = (body.get("platform") or "")[:20]
        link.created_at = datetime.utcnow()
        db.add(link)
        db.commit()
    _use_code(code)
    return jsonify({"name": name, "token": token, "hub": _hub_url()})


@bp.route("/node-link/poll", methods=["POST"])
def poll():
    name = _linked_name()
    if not name:
        time.sleep(0.5)
        return jsonify({"error": "bad token"}), 401
    n = _node(name)
    status = request.get_json(silent=True)
    if status:
        from procmon import computers
        computers.remember(name, status)
    with n["cond"]:
        if status:
            n["status"] = status
        n["seen"] = time.time()
        if not n["queue"] and not request.args.get("now"):
            n["cond"].wait(timeout=POLL_HOLD)
        out, n["queue"] = n["queue"], []
    return jsonify({"commands": out, "hub_version": version()})


@bp.route("/node-link/result", methods=["POST"])
def result():
    name = _linked_name()
    if not name:
        return jsonify({"error": "bad token"}), 401
    body = request.get_json(silent=True) or {}
    n = _node(name)
    with n["cond"]:
        n["results"][body.get("id")] = body
        if body.get("status"):
            n["status"] = body["status"]
        n["cond"].notify_all()
    return jsonify({"ok": True})


def linked_names() -> list[str]:
    from procmon.db import get_session
    from procmon.models import NodeLink
    with get_session() as db:
        return [l.name for l in db.query(NodeLink).order_by(NodeLink.name).all()]


def send(name: str, command: dict, timeout: float = 40) -> dict:
    """Queues a command for a linked machine and waits for its answer."""
    n = _node(name)
    cid = uuid.uuid4().hex
    with n["cond"]:
        n["queue"].append(dict(command, id=cid))
        n["cond"].notify_all()                       # wakes the machine's held poll
        end = time.time() + timeout
        while cid not in n["results"]:
            left = end - time.time()
            if left <= 0:
                n["queue"] = [c for c in n["queue"] if c["id"] != cid]
                return {"ok": False, "error": f"{name} didn't answer in {int(timeout)} s"}
            n["cond"].wait(timeout=left)
        return n["results"].pop(cid)


def statuses() -> list[dict]:
    """Every linked machine in /api/nodes' shape."""
    out = []
    now = time.time()
    for name in linked_names():
        n = _node(name)
        st = n["status"] or {}
        online = now - n["seen"] < ONLINE_FOR
        row = {"name": name, "url": "", "linked": True, "ok": online, "version": st.get("version"),
               "hub_version": version(), "seen": n["seen"] or None, "platform": st.get("platform"),
               "role": st.get("role"), "machine": st.get("machine"), "projects": st.get("projects", []),
               "system": st.get("system")}
        if not online:
            row["error"] = ("hasn't checked in for " + _ago(now - n["seen"])) if n["seen"] else \
                "hasn't checked in since the hub started"
        out.append(row)
    return out


def _ago(s: float) -> str:
    return f"{int(s)} s" if s < 120 else f"{int(s // 60)} min" if s < 7200 else f"{int(s // 3600)} h"


@bp.route("/api/nodes/<name>/update", methods=["POST"])
@login_required
def update_node(name):
    if name not in linked_names():
        return jsonify({"ok": False, "error": "not a linked machine"}), 404
    return jsonify(send(name, {"type": "update"}, timeout=300))


@bp.route("/api/nodes/<name>", methods=["DELETE"])
@login_required
def unlink(name):
    from procmon.db import get_session
    from procmon.models import NodeLink
    with get_session() as db:
        link = db.get(NodeLink, name)
        if link is None:
            return jsonify({"ok": False, "error": "not a linked machine"}), 404
        db.delete(link)
        db.commit()
    with _lock:
        _nodes.pop(name, None)
    return jsonify({"ok": True})


# ============================================================================ machine side

def _local_status() -> dict:
    from procmon import app as A
    from procmon import machine
    from procmon.db import get_session
    from procmon.models import Project
    with get_session() as db:
        projects = [A._project_view_data(db, p) for p in db.query(Project).order_by(Project.name).all()]
    from procmon import computers
    return {"machine": machine.name(), "role": machine.role(), "platform": machine.platform(), "version": version(),
            "system": computers.snapshot(),
            "projects": json.loads(json.dumps(projects, default=str))}


def _do(app, cmd: dict) -> dict:
    kind = cmd.get("type")
    if kind == "action":
        from procmon import nodes
        with app.test_request_context():
            resp = nodes._run_action(cmd["process_id"], cmd["action"])
        resp, code = resp if isinstance(resp, tuple) else (resp, 200)
        return dict(resp.get_json(), http=code)
    if kind == "edit":
        from procmon import nodes
        with app.app_context():
            return nodes.run_edit(cmd["process_id"], cmd.get("fields") or {})
    if kind == "logs":
        from procmon import process_manager as pm
        from procmon.db import get_session
        from procmon.models import Process
        with get_session() as db:
            p = db.get(Process, cmd["process_id"])
            path = p.log_path if p else None
        if not p:
            return {"ok": False, "error": "no such process", "http": 404}
        return {"ok": True, "log": pm.tail_log(path, lines=int(cmd.get("lines", 200))) if path else "(no log path set)"}
    if kind == "move":
        from procmon import move
        return move.command(app, cmd)
    if kind == "update":
        return _update()
    return {"ok": False, "error": f"unknown command {kind}", "http": 400}


def _update() -> dict:
    """Swaps in the hub's code, keeping .env, the venv and anything that isn't part of procmon's code."""
    import requests
    hub, token = os.environ["PROCMON_HUB_URL"], os.environ["PROCMON_HUB_TOKEN"]
    r = requests.get(hub + "/node-link/bundle", headers={**UA, "Authorization": "Bearer " + token}, timeout=120)
    r.raise_for_status()
    stage = tempfile.mkdtemp(prefix="procmon-update-")
    try:
        with zipfile.ZipFile(io.BytesIO(r.content)) as z:
            z.extractall(stage)
        src = os.path.join(stage, "projects", "procmon")
        new_version = open(os.path.join(src, "VERSION")).read().strip()
        for dirpath, dirnames, filenames in os.walk(src):
            rel = os.path.relpath(dirpath, src)
            os.makedirs(os.path.join(HERE, rel), exist_ok=True)
            for f in filenames:
                shutil.copy2(os.path.join(dirpath, f), os.path.join(HERE, rel, f))
        pip = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check", "-r",
                              os.path.join(HERE, "requirements.txt")], capture_output=True, text=True, timeout=600)
        if pip.returncode:
            return {"ok": False, "error": "code updated, but pip failed: " + pip.stderr[-400:]}
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    threading.Thread(target=_restart_self, daemon=True).start()
    return {"ok": True, "version": new_version, "note": "procmon restarts in a few seconds; its apps keep running"}


def _restart_self():
    """Exits; launchd (KeepAlive) and systemd (Restart=always) start procmon again. Windows has no supervisor, so
    the login task is asked to start it a few seconds after this one is gone."""
    time.sleep(2)
    if sys.platform == "win32":
        flags = 0x00000008 | 0x00000200                     # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        subprocess.Popen("cmd /c timeout /t 5 /nobreak >nul & schtasks /Run /TN procmon-node-start",
                         creationflags=flags, close_fds=True)
    os._exit(0)


def link_loop(app):
    """Runs in every procmon with PROCMON_HUB_URL and PROCMON_HUB_TOKEN set."""
    import requests
    hub, token = os.environ["PROCMON_HUB_URL"].rstrip("/"), os.environ["PROCMON_HUB_TOKEN"]
    headers = {**UA, "Authorization": "Bearer " + token}
    sess = requests.Session()
    first, backoff = True, 5
    while True:
        try:
            with app.app_context():
                status = _local_status()
            r = sess.post(hub + "/node-link/poll" + ("?now=1" if first else ""), json=status, headers=headers,
                          timeout=POLL_HOLD + 20)
            if r.status_code == 401:
                app.logger.warning("procmon hub refused this machine's token (unlinked?); retrying in 5 min")
                time.sleep(300)
                continue
            r.raise_for_status()
            first, backoff = False, 5
            for cmd in r.json().get("commands", []):
                try:
                    with app.app_context():
                        out = _do(app, cmd)
                except Exception as exc:
                    out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
                with app.app_context():
                    out["status"] = _local_status()
                sess.post(hub + "/node-link/result", json=dict(out, id=cmd["id"]), headers=headers, timeout=30)
        except Exception as exc:
            app.logger.info("procmon hub link: %s (retrying in %d s)", type(exc).__name__, backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, 120)


def start(app) -> None:
    if os.environ.get("PROCMON_HUB_URL") and os.environ.get("PROCMON_HUB_TOKEN"):
        threading.Thread(target=link_loop, args=(app,), daemon=True, name="procmon-hub-link").start()
        from procmon import hot
        hot.start()         # its hot/hot programs are kept running here too (move.watch does it on the hub only)


def register(app) -> None:
    app.register_blueprint(bp)


# ============================================================================ installer helper

def _join_cli(argv):
    """python -m procmon.link join HUB CODE ENV_FILE [MACHINE]: joins and writes PROCMON_HUB_URL/TOKEN to .env."""
    import platform
    import socket
    import requests
    hub, code, env_file = argv[0].rstrip("/"), argv[1], argv[2]
    name = argv[3] if len(argv) > 3 else _machine_name()
    if excluded(name) or excluded(socket.gethostname()):
        sys.exit(f"{name}: procmon is never installed here (it shows patient records)")
    r = requests.post(hub + "/node-link/join", json={"code": code, "machine": name,
                                                       "platform": platform.system().lower()}, headers=UA, timeout=30)
    if r.status_code != 200:
        sys.exit("join refused: " + (r.json().get("error") if r.headers.get("content-type", "").startswith(
            "application/json") else r.text[:200]))
    tok = r.json()["token"]
    lines = [l for l in open(env_file).read().splitlines()
             if not l.startswith(("PROCMON_HUB_URL=", "PROCMON_HUB_TOKEN="))] if os.path.exists(env_file) else []
    lines += [f"PROCMON_HUB_URL={hub}", f"PROCMON_HUB_TOKEN={tok}"]
    with open(env_file, "w") as f:
        f.write("\n".join(lines) + "\n")
    try:
        os.chmod(env_file, 0o600)
    except OSError:
        pass
    print(f"Linked as {name} to {hub}")


def _machine_name() -> str:
    import socket
    if sys.platform == "darwin":
        try:
            return subprocess.run(["scutil", "--get", "ComputerName"], capture_output=True, text=True,
                                  timeout=5).stdout.strip() or socket.gethostname()
        except Exception:
            pass
    return os.environ.get("COMPUTERNAME") or socket.gethostname().split(".")[0]


if __name__ == "__main__":
    if len(sys.argv) >= 5 and sys.argv[1] == "join":
        _join_cli(sys.argv[2:])
    elif len(sys.argv) == 2 and sys.argv[1] == "name":
        print(_machine_name())
    elif len(sys.argv) == 2 and sys.argv[1] == "invite":
        # on the hub, with its .env loaded: a one-time code without signing in to the dashboard
        from procmon.db import get_session
        from procmon.models import NodeInvite
        with get_session() as db:
            NodeInvite.__table__.create(db.get_bind(), checkfirst=True)
        print(new_code())
    else:
        sys.exit("usage: python -m procmon.link join HUB CODE ENV_FILE [MACHINE] | name | invite")
