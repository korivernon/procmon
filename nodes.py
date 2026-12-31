#!/usr/bin/python3
# ----------------------------------------------------------------------------
# Module     : procmon/nodes.py
# Description: One procmon controls the others (asked 12/09: "turn everything on birkbluff procmon to be also linked
#              to the procmon running on my MacBook Pro so that i have control over everything").
#
#   Node side -- any procmon with PROCMON_NODE_TOKEN_HASH in its .env (sha256 hex of a random token) answers
#   /node/api/* to a caller holding that token:
#       GET  /node/api/status                      every project and process, as /api/status
#       POST /node/api/processes/<id>/<action>     start | stop | restart | trigger | stop-scheduled
#       GET  /node/api/processes/<id>/logs?lines=  the log tail
#   No hash set = the node API doesn't exist (404). The token is only ever stored hashed on the node.
#
#   Hub side -- a procmon with PROCMON_NODES="birkbluff=https://procmonbb.ahiasolutions.com" (comma-separated) and a
#   PROCMON_NODE_TOKEN_<NAME> per node shows each node on its dashboard and passes actions through (behind its own
#   sign-in): GET /api/nodes, POST /nodes/<name>/processes/<id>/<action>, GET /nodes/<name>/processes/<id>/logs.
# ----------------------------------------------------------------------------

from __future__ import annotations

import hashlib
import hmac
import os
import time
from concurrent.futures import ThreadPoolExecutor

import requests
from flask import Blueprint, jsonify, request

from procmon.auth import login_required

bp = Blueprint("nodes", __name__)

ACTIONS = ("start", "stop", "restart", "trigger", "stop-scheduled")
EDITABLE = ("name", "command", "working_dir", "autostart", "schedule_cron", "db_tables", "live_only", "only_platform")
UA = {"User-Agent": "procmon-hub/1.0"}         # Cloudflare turns away the default python-requests agent on some hosts


# ---------------------------------------------------------------------------- node side

def _token_ok() -> bool:
    want = os.environ.get("PROCMON_NODE_TOKEN_HASH", "").strip().lower()
    if not want:
        return False
    got = request.headers.get("Authorization", "")
    if not got.startswith("Bearer "):
        return False
    return hmac.compare_digest(hashlib.sha256(got[7:].strip().encode()).hexdigest(), want)


def _node_guard():
    if not os.environ.get("PROCMON_NODE_TOKEN_HASH"):
        return jsonify({"error": "not found"}), 404
    if not _token_ok():
        time.sleep(0.5)                             # a wrong token costs the caller a little time
        return jsonify({"error": "bad token"}), 401
    return None


def _run_action(process_id: str, action: str):
    """Calls the dashboard's own route code (past its sign-in check), so a remote action does exactly what the
    button does: same events, same crash-alert bookkeeping. Restart is stop + start here: restart_process_route
    calls the signed-in versions, which would bounce to /login."""
    from procmon import app as A
    fns = {"start": [A.start_process_route], "stop": [A.stop_process_route],
           "restart": [A.stop_process_route, A.start_process_route],
           "trigger": [A.trigger_scheduled_process_route], "stop-scheduled": [A.stop_scheduled_process_route]}[action]
    for i, fn in enumerate(fns):
        if i:
            time.sleep(1)
        out = fn.__wrapped__(process_id)
        if isinstance(out, tuple):                  # ("why not", code) -- refused
            return jsonify({"ok": False, "error": str(out[0])}), out[1]
    return jsonify({"ok": True})


@bp.route("/node/api/status")
def node_status():
    bad = _node_guard()
    if bad:
        return bad
    from procmon import app as A
    from procmon import machine
    from procmon.db import get_session
    from procmon.models import Project
    with get_session() as db:
        projects = [A._project_view_data(db, p) for p in db.query(Project).order_by(Project.name).all()]
    return jsonify({"machine": machine.name(), "role": machine.role(), "platform": machine.platform(),
                    "projects": projects})


@bp.route("/node/api/processes/<process_id>/<action>", methods=["POST"])
def node_action(process_id, action):
    bad = _node_guard()
    if bad:
        return bad
    if action not in ACTIONS:
        return jsonify({"ok": False, "error": "unknown action"}), 400
    return _run_action(process_id, action)


@bp.route("/node/api/processes/<process_id>/logs")
def node_logs(process_id):
    bad = _node_guard()
    if bad:
        return bad
    from procmon import process_manager as pm
    from procmon.db import get_session
    from procmon.models import Process
    with get_session() as db:
        p = db.get(Process, process_id)
        if p is None:
            return jsonify({"error": "no such process"}), 404
        path = p.log_path
    lines = max(1, min(int(request.args.get("lines", 200)), 2000))
    return jsonify({"log": pm.tail_log(path, lines=lines) if path else "(no log path set)"})


# ---------------------------------------------------------------------------- hub side

def configured() -> dict[str, tuple[str, str]]:
    """{name: (base url, token)} from PROCMON_NODES and PROCMON_NODE_TOKEN_<NAME>."""
    out = {}
    for part in os.environ.get("PROCMON_NODES", "").split(","):
        name, _, url = part.strip().partition("=")
        name, url = name.strip(), url.strip().rstrip("/")
        if name and url:
            key = "PROCMON_NODE_TOKEN_" + "".join(c if c.isalnum() else "_" for c in name).upper()
            out[name] = (url, os.environ.get(key, "").strip())
    return out


def _call(name: str, method: str, path: str, timeout: float = 8, **kw):
    url, token = configured()[name]
    if not token:
        raise RuntimeError(f"no token for {name} in procmon's .env")
    return requests.request(method, url + path, headers={**UA, "Authorization": "Bearer " + token},
                            timeout=timeout, **kw)


def _status_of(name: str) -> dict:
    url = configured()[name][0]
    t0 = time.monotonic()
    try:
        r = _call(name, "GET", "/node/api/status", timeout=6)
        if r.status_code != 200:
            return {"name": name, "url": url, "ok": False, "error": f"HTTP {r.status_code}"}
        return {"name": name, "url": url, "ok": True, "ms": round((time.monotonic() - t0) * 1000), **r.json()}
    except Exception as exc:
        return {"name": name, "url": url, "ok": False, "error": f"{type(exc).__name__}: {exc}"[:200]}


@bp.route("/api/computers")
@login_required
def hub_computers():
    """This computer and every linked one: online, CPU, memory, disk, uptime and what needs a look (computers.py)."""
    from procmon import computers
    return jsonify(computers.everyone())


@bp.route("/api/nodes")
@login_required
def hub_nodes():
    from procmon import computers, link
    linked = link.statuses()
    names = [n for n in configured() if n not in {l["name"] for l in linked}]
    kept = computers._load()
    linked = [n for n in linked if computers.listed(n, kept)]
    if not names:
        return jsonify(linked)
    with ThreadPoolExecutor(max_workers=min(8, len(names))) as ex:
        return jsonify(linked + list(ex.map(_status_of, names)))


def _linked(name: str) -> bool:
    from procmon import link
    return name in link.linked_names()


@bp.route("/nodes/<name>/processes/<process_id>/<action>", methods=["POST"])
@login_required
def hub_action(name, process_id, action):
    if action in ACTIONS and _linked(name):
        from procmon import link
        out = link.send(name, {"type": "action", "process_id": process_id, "action": action})
        out.pop("status", None)
        code = out.pop("http", 200 if out.get("ok") else 502)
        return jsonify(out), code
    if name not in configured():
        return jsonify({"ok": False, "error": "no such machine"}), 404
    if action not in ACTIONS:
        return jsonify({"ok": False, "error": "unknown action"}), 400
    try:
        r = _call(name, "POST", f"/node/api/processes/{process_id}/{action}", timeout=40)
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {"error": r.text[:200]}
        return jsonify(body), r.status_code
    except Exception as exc:
        return jsonify({"ok": False, "error": f"{name} didn't answer: {type(exc).__name__}"}), 502


def run_edit(process_id: str, fields: dict):
    """The Edit form's own code, for a change that came from the hub: same checks, same defaults."""
    from flask import current_app
    from procmon import app as A
    with current_app.test_request_context(method="POST", data={k: str(v) for k, v in fields.items() if k in EDITABLE}):
        out = A.edit_process_route.__wrapped__(process_id)
    if isinstance(out, tuple):
        return {"ok": False, "error": str(out[0]), "http": out[1]}
    return {"ok": True}


@bp.route("/nodes/<name>/processes/<process_id>/edit", methods=["POST"])
@login_required
def hub_edit(name, process_id):
    """A linked computer's process: its command, folder, schedule and the rest (asked 12/31)."""
    if not _linked(name):
        return jsonify({"ok": False, "error": f"{name} isn't linked to procmon"}), 404
    from procmon import link
    out = link.send(name, {"type": "edit", "process_id": process_id, "fields": request.form.to_dict()})
    if out.get("error") == "unknown command edit":
        out["error"] = f"procmon on {name} has to be updated before its settings can be changed from here. Nothing was changed."
    out.pop("status", None)
    code = out.pop("http", 200 if out.get("ok") else 502)
    return jsonify(out), code


@bp.route("/nodes/<name>/processes/<process_id>/logs")
@login_required
def hub_logs(name, process_id):
    if _linked(name):
        from procmon import link
        out = link.send(name, {"type": "logs", "process_id": process_id, "lines": request.args.get("lines", 200)})
        return jsonify({"log": out.get("log") or f"({out.get('error', 'no log')})"}), out.get("http", 200)
    if name not in configured():
        return jsonify({"error": "no such machine"}), 404
    try:
        r = _call(name, "GET", f"/node/api/processes/{process_id}/logs",
                  params={"lines": request.args.get("lines", 200)}, timeout=15)
        return jsonify(r.json()), r.status_code
    except Exception as exc:
        return jsonify({"log": f"({name} didn't answer: {type(exc).__name__})"}), 502


def register(app) -> None:
    app.register_blueprint(bp)
