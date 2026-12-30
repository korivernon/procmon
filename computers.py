#!/usr/bin/python3
# ----------------------------------------------------------------------------
# Module     : procmon/computers.py
# Description: How each computer procmon runs on is doing (asked 12/29: "Should also be a system status for each of the
#              computers/desktops that I'm running this on ... so that I know where I stand").
#
#   snapshot()  this computer's CPU, memory, disk, uptime and battery. A linked machine sends its own with every poll.
#   everyone()  the hub and every linked machine: online or when it last checked in, those figures, what's running
#               there and what needs a look. GET /api/computers (nodes.py), for the dashboard and the iPhone app.
#   remember()  the hub keeps each machine's last figures and check-in in ~/.config/procmon/computers.json, so an
#               offline one can say when it was last heard from after the hub restarts. No commands or logs in there.
#   listed()    one that's off and runs nothing is left out of the lists until it's on again.
#   where()     which linked computer runs a process that's off on this one, so pages say "Runs on VSERVER", not
#               "another computer" (asked 12/29: "they should state the computer that it is running on").
# ----------------------------------------------------------------------------

from __future__ import annotations

import json
import os
import platform as _platform
import threading
import time
from pathlib import Path

import psutil

GB = 1024 ** 3
STATE = Path(os.path.expanduser("~/.config/procmon/computers.json"))
SAVE_EVERY = 60
_lock = threading.Lock()
_saved: dict[str, float] = {}


def _os() -> str:
    if _platform.system() == "Darwin":
        return "macOS " + _platform.mac_ver()[0]
    if _platform.system() == "Linux":
        try:
            return _platform.freedesktop_os_release().get("PRETTY_NAME", "Linux")
        except (OSError, AttributeError):
            return "Linux"
    return f"{_platform.system()} {_platform.release()}"


def snapshot() -> dict:
    """Never raises: a figure this computer can't give is left out."""
    out = {"at": time.time(), "os": _os()}

    def put(fn):
        try:
            out.update(fn())
        except Exception:
            pass
    put(lambda: {"cpu": psutil.cpu_percent(interval=0.3), "cores": psutil.cpu_count()})
    put(lambda: (lambda m: {"mem_total": m.total, "mem_used": m.total - m.available})(psutil.virtual_memory()))
    # used = total - free: on a Mac the disk's own "used" is only the system part
    root = (os.environ.get("SystemDrive") or "C:") + "\\" if os.name == "nt" else "/"
    put(lambda: (lambda d: {"disk_total": d.total, "disk_free": d.free})(psutil.disk_usage(root)))
    put(lambda: {"boot": psutil.boot_time()})
    if os.name != "nt":                                 # Windows has no load average of its own
        put(lambda: {"load": round(os.getloadavg()[1], 2)})
    put(lambda: (lambda b: {"battery": round(b.percent), "charging": bool(b.power_plugged)} if b else {})(
        psutil.sensors_battery()))
    return out


def issues(system: dict, projects: list) -> list[dict]:
    """What needs a look, worst first: [{level: red|amber, text}]."""
    out = []
    free, total = system.get("disk_free"), system.get("disk_total")
    if free is not None and total:
        if free < 5 * GB or free / total < 0.02:
            out.append({"level": "red", "text": f"Disk nearly full: {free / GB:.1f} GB free"})
        elif free < 20 * GB or free / total < 0.07:
            out.append({"level": "amber", "text": f"Low on disk space: {free / GB:.1f} GB free"})
    used, mem = system.get("mem_used"), system.get("mem_total")
    if used is not None and mem and used / mem > 0.92:
        out.append({"level": "amber", "text": f"Low on memory: {(mem - used) / GB:.1f} GB left"})
    if system.get("load") and system.get("cores") and system["load"] > 1.5 * system["cores"]:
        out.append({"level": "amber", "text": "Busy: more work waiting than its processor can do"})
    if system.get("battery") is not None and system["battery"] <= 15 and not system.get("charging"):
        out.append({"level": "amber", "text": f"Battery at {system['battery']}%"})
    down, failed = [], []
    for proj in projects:
        for p in proj.get("processes", []):
            if p.get("status") == "red" and not p.get("off_here") and p.get("desired_state") != "stopped":
                (failed if p.get("run_mode") == "scheduled" else down).append(f"{proj['name']} {p['name']}")
    if down:
        out.append({"level": "red", "text": "Down: " + ", ".join(down)})
    if failed:
        out.append({"level": "amber", "text": "Last run failed: " + ", ".join(failed)})
    return sorted(out, key=lambda i: i["level"] != "red")


def _row(name: str, projects: list, system: dict, **more) -> dict:
    here = [p for proj in projects for p in proj.get("processes", []) if not p.get("off_here")]
    found = issues(system, projects)
    return {"name": name, "hub": False, "online": True, "error": None, "seen": None, "system": system or None,
            "issues": found, "status": found[0]["level"] if found else "green", "projects": len(projects),
            "processes": len(here), "running": sum(p.get("status") == "green" for p in here), **more}


def _load() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def remember(name: str, status: dict) -> None:
    """The hub's note of a machine that just checked in; at most once a minute each, and never in a poll's way."""
    now = time.time()
    with _lock:
        if now - _saved.get(name, 0) < SAVE_EVERY:
            return
        _saved[name] = now
        try:
            data = _load()
            data[name] = {"seen": now, "platform": status.get("platform"), "system": status.get("system"),
                          "runs": _runs(status.get("projects"))}
            STATE.parent.mkdir(parents=True, exist_ok=True)
            tmp = STATE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            tmp.replace(STATE)
        except OSError:
            pass


def _runs(projects) -> list[list[str]]:
    """[project, process] names set up to run on the machine that reported them."""
    return [[proj["name"], p["name"]] for proj in projects or [] for p in proj.get("processes", []) if not p.get("off_here")]


def where(project: str, process: str) -> str:
    """The linked computer that runs it, "" when none is known to. An offline one counts from its last check-in."""
    from procmon import link
    kept = _load()
    for n in link.statuses():
        if [project, process] in (_runs(n["projects"]) or kept.get(n["name"], {}).get("runs", [])):
            return n["name"]
    return ""


def listed(n: dict, kept: dict | None = None) -> bool:
    """Whether a linked computer is shown: it's on, or it's off and something of the owner's runs there, so an outage isn't
    hidden. (Asked 12/30, circling two VMs that were off: "if it's not on it shouldnt be there".)"""
    kept = _load() if kept is None else kept
    return bool(n["ok"] or _runs(n.get("projects")) or kept.get(n["name"], {}).get("runs"))


def placed(p, here: bool, why: str) -> dict:
    """A process row's off_here (why it isn't on this computer) and runs_on (the one it's on instead, if known)."""
    on = "" if here else getattr(p, "moved_to", None) or where(p.project.name, p.name) or ""
    return {"off_here": "" if here else f"runs on {on}" if on else why, "runs_on": on}


def status_there(project: str, process: str, on: str) -> str:
    """How a process that runs on another computer is doing, as that one says; amber while it can't be asked. It was red here just
    for not running on this one, so Top Gun looked crashed after its move (12/29)."""
    from procmon import link
    for n in link.statuses():
        if n["name"] == on and n["ok"]:
            return next((p["status"] for q in n["projects"] if q["name"] == project for p in q["processes"] if p["name"] == process), "amber")
    return "amber"


def of(rows: list[dict]) -> str:
    """The computer or computers a project runs on: "MacBook Pro", "VSERVER", "MacBook Pro + VSERVER"."""
    names = [r.get("runs_on") or ("" if r.get("off_here") else hub_name()) for r in rows]
    return " + ".join(dict.fromkeys(n for n in names if n))


def hub_name() -> str:
    from procmon import machine
    return "MacBook Pro" if machine.name() == "macbook" else machine.name()


def everyone() -> list[dict]:
    from procmon import app as A, link, machine
    from procmon.db import get_session
    with get_session() as db:
        mine = [A._project_view_data(db, p) for p in A._projects_here(db)]
    out = [_row(hub_name(), mine, snapshot(), hub=True, platform=machine.platform(), seen=time.time())]
    kept = _load()
    for n in link.statuses():
        if not listed(n, kept):
            continue
        old = kept.get(n["name"], {})
        system = n.get("system") or old.get("system") or {}
        seen = n.get("seen") or old.get("seen")
        if n["ok"]:
            out.append(_row(n["name"], n["projects"], system, platform=n.get("platform"), seen=seen))
        else:
            why = f"last checked in {link._ago(time.time() - seen)} ago" if seen else "hasn't checked in yet"
            out.append({**_row(n["name"], [], {}), "online": False, "status": "offline", "seen": seen, "error": why,
                        "system": system or None, "platform": n.get("platform") or old.get("platform")})
    return out
