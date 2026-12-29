# -----------------------------------------------------------------------------
# File:        process_detail.py
# Description: One process up close, for the iPhone app's process page: how it's doing right now (CPU, memory, ports,
#              the programs it started), crashes, log and database growth over time, and its history of starts, stops
#              and crashes. Read-only. Asked 12/28: "I wanna be able to click into this and it pop out the page for
#              this particular process where I can see and drill into different details".
#
#                  GET /api/app/process/<id>          detail()
#                  GET /api/app/process/<id>/events   history(), newest first, 50 at a time
#                  GET /api/app/project/<id>          project(): all of its processes together
#              The log itself comes from /processes/<id>/logs, which the web page uses too.
# -----------------------------------------------------------------------------
from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import psutil
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import func

from procmon import computers, machine
from procmon import process_manager as pm
from procmon.models import AiCall, Process, ProcessEvent, Project, UsageSample

PAGE = 50
CRASHES = ("crashed", "restart_failed")
SPANS = {"24h": (timedelta(hours=24), timedelta(hours=1)), "7d": (timedelta(days=7), timedelta(hours=6)),
         "30d": (timedelta(days=30), timedelta(days=1))}
_SECRET = re.compile(r"(?i)([\w-]*(?:token|secret|password|passwd|pwd|api[_-]?key|auth)[\w-]*[=\s:]+)(\"[^\"]*\"|'[^']*'|\S+)")
_URL_LOGIN = re.compile(r"(://[^/\s:@]*:)[^@\s/]+@")


def clean(command: str) -> str:
    """The command with anything that looks like a password or key hidden."""
    return _SECRET.sub(r"\1••••", _URL_LOGIN.sub(r"\1••••@", command or ""))


def _iso(dt) -> str | None:
    return dt.isoformat() if dt else None


def live(pid, create_time, wait: float = 0.25) -> dict | None:
    """CPU, memory, threads and ports of the process and everything it started. None when it isn't running."""
    if not pm.is_actually_running(pid, create_time):
        return None
    try:
        root = psutil.Process(pid)
        tree = [root] + root.children(recursive=True)
    except psutil.Error:
        return None
    for p in tree:                                  # the first reading only sets the starting point
        try:
            p.cpu_percent(None)
        except psutil.Error:
            pass
    time.sleep(wait)
    parts, ports = [], set()
    for p in tree:
        try:
            with p.oneshot():
                parts.append({"pid": p.pid, "name": p.name(), "cpu": round(p.cpu_percent(None), 1),
                              "memory": p.memory_info().rss, "threads": p.num_threads()})
        except psutil.Error:
            continue                                # it ended while being read, or belongs to someone else
        try:
            ports |= {c.laddr.port for c in p.net_connections(kind="inet") if c.status == psutil.CONN_LISTEN}
        except psutil.Error:
            pass
    if not parts:
        return None
    return {"cpu": round(sum(p["cpu"] for p in parts), 1), "memory": sum(p["memory"] for p in parts),
            "threads": sum(p["threads"] for p in parts), "ports": sorted(ports),
            "parts": sorted(parts, key=lambda p: -p["memory"])}


def growth(samples, now) -> dict:
    """{span: [{start, log, db}]} from (when, log bytes, database bytes); every slot is there, empty ones as 0."""
    out = {}
    for name, (span, step) in SPANS.items():
        n = int(span / step)
        first = now - span
        slots = [{"start": (first + i * step).isoformat(), "log": 0, "db": 0} for i in range(n)]
        for at, log, db in samples:
            i = int((at - first) / step)
            if at >= first and i < n:
                slots[i]["log"] += max(log or 0, 0)     # a cleared log or a pruned table isn't negative growth
                slots[i]["db"] += max(db or 0, 0)
        out[name] = slots
    return out


def next_run(p, now=None) -> str | None:
    if p.run_mode != "scheduled" or not p.schedule_cron:
        return None
    try:
        t = CronTrigger.from_crontab(p.schedule_cron).get_next_fire_time(None, now or datetime.now(timezone.utc))
    except ValueError:
        return None
    return t.astimezone(timezone.utc).isoformat() if t else None


def detail(db, process_id: str) -> dict | None:
    p = db.get(Process, process_id)
    if p is None:
        return None
    now = datetime.utcnow()                             # the tables keep UTC without an offset
    here, why = machine.allowed(bool(p.live_only), p.only_platform)
    running = live(p.pid, p.process_start_time)
    desired = p.desired_state if here or running else "stopped"
    crashes = {}
    for name, (span, _) in SPANS.items():
        crashes[name] = (db.query(func.count(ProcessEvent.id))
                         .filter(ProcessEvent.process_id == p.id, ProcessEvent.event_type.in_(CRASHES),
                                 ProcessEvent.created_at >= now - span).scalar() or 0)
    samples = (db.query(UsageSample.sampled_at, UsageSample.log_bytes_delta, UsageSample.db_bytes_delta)
               .filter(UsageSample.process_id == p.id, UsageSample.sampled_at >= now - timedelta(days=30)).all())
    return {
        "id": p.id, "name": p.name, "project": p.project.name, "public_url": p.project.public_url,
        "status": pm.compute_process_status(p.run_mode, desired, p.pid, p.process_start_time, p.last_exit_code),
        "desired_state": p.desired_state, **computers.placed(p, here, why), "machine": machine.name(),
        "run_mode": p.run_mode, "schedule_cron": p.schedule_cron, "next_run": next_run(p),
        "autostart": bool(p.autostart), "live_only": bool(p.live_only), "gave_up": bool(p.auto_restart_abandoned),
        "awaiting_restart_confirmation": bool(p.awaiting_restart_confirmation),
        "pid": p.pid if running else None, "running": running, "last_exit_code": p.last_exit_code,
        "last_started_at": _iso(p.last_started_at), "last_stopped_at": _iso(p.last_stopped_at),
        "command": clean(p.command), "working_dir": p.working_dir, "env_names": sorted(p.env_vars or {}),
        "db_tables": p.db_tables or [], "crashes": crashes, "growth": growth(samples, now),
        "events": history(db, p.id, limit=5)["events"],
    }


def project(db, project_id: str) -> dict | None:
    """A project's processes together: each one's state and load, their crashes, growth and history, and its AI calls."""
    proj = db.get(Project, project_id)
    if proj is None:
        return None
    now = datetime.utcnow()
    procs = sorted(proj.processes, key=lambda p: p.name.lower())
    ids = [p.id for p in procs]
    with ThreadPoolExecutor(8) as pool:                 # each reading waits a moment, so they're taken together
        lives = list(pool.map(lambda a: live(*a), [(p.pid, p.process_start_time) for p in procs]))
    rows = []
    for p, r in zip(procs, lives):
        here, why = machine.allowed(bool(p.live_only), p.only_platform)
        desired = p.desired_state if here or r else "stopped"
        rows.append({
            "id": p.id, "name": p.name, "run_mode": p.run_mode, "schedule_cron": p.schedule_cron,
            "status": pm.compute_process_status(p.run_mode, desired, p.pid, p.process_start_time, p.last_exit_code),
            "desired_state": p.desired_state, **computers.placed(p, here, why), "last_exit_code": p.last_exit_code,
            "last_started_at": _iso(p.last_started_at), "last_stopped_at": _iso(p.last_stopped_at),
            "awaiting_restart_confirmation": bool(p.awaiting_restart_confirmation),
            "cpu": r["cpu"] if r else None, "memory": r["memory"] if r else None,
        })
    samples = (db.query(UsageSample.sampled_at, UsageSample.log_bytes_delta, UsageSample.db_bytes_delta)
               .filter(UsageSample.process_id.in_(ids), UsageSample.sampled_at >= now - timedelta(days=30)).all())
    events = (db.query(ProcessEvent).filter(ProcessEvent.process_id.in_(ids))
              .order_by(ProcessEvent.created_at.desc(), ProcessEvent.id).limit(12).all())
    crashes = {k: (db.query(func.count(ProcessEvent.id))
                   .filter(ProcessEvent.process_id.in_(ids), ProcessEvent.event_type.in_(CRASHES),
                           ProcessEvent.created_at >= now - span).scalar() or 0) for k, (span, _) in SPANS.items()}
    calls, cost = (db.query(func.count(AiCall.id), func.sum(AiCall.cost))
                   .filter(AiCall.project_id == proj.id, AiCall.created_at >= now - timedelta(days=30)).one())
    names = {p.id: p.name for p in procs}
    up = [r for r in lives if r]
    return {
        "id": proj.id, "name": proj.name, "public_url": proj.public_url, "machine": machine.name(),
        "cpu": round(sum(r["cpu"] for r in up), 1), "memory": sum(r["memory"] for r in up), "running": len(up),
        "processes": rows, "crashes": crashes, "growth": growth(samples, now),
        "has_db": any(p.db_tables for p in procs), "ai_calls": calls or 0, "ai_cost": round(float(cost or 0), 4),
        "events": [{"id": e.id, "type": e.event_type, "detail": clean(e.detail or ""), "at": _iso(e.created_at),
                    "process": names.get(e.process_id, "")} for e in events],
    }


def history(db, process_id: str, only: str = "", offset: int = 0, limit: int = PAGE) -> dict:
    q = db.query(ProcessEvent).filter(ProcessEvent.process_id == process_id)
    if only == "crashes":
        q = q.filter(ProcessEvent.event_type.in_(CRASHES))
    rows = q.order_by(ProcessEvent.created_at.desc(), ProcessEvent.id).offset(max(offset, 0)).limit(limit + 1).all()
    return {"events": [{"id": e.id, "type": e.event_type, "detail": clean(e.detail or ""), "at": _iso(e.created_at)}
                       for e in rows[:limit]], "more": len(rows) > limit}
