"""AI calls made on linked machines count here too (asked 12/26: "if [ahïa] ai calls the api it needs to be counted").

ahïa AI runs on birkbluff, whose own procmon records its calls. Each linked machine sends its record to the hub
(POST /node-link/ai, with its link token), so those calls are in the hub's total, call log and daily limit. The answer
carries what the machine's apps obey: AI off or on, how much of the day's limit is left, and the hub's switches.

Nothing is lost or counted twice: a call is sent until the hub confirms it, and keeps its id. A machine that can't reach
the hub goes on under what was left of the limit when it last could, counting its own calls, and stops there."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from flask import Blueprint, jsonify, request
from sqlalchemy import func, text
from sqlalchemy.dialects.postgresql import insert

from procmon.db import get_session
from procmon.models import AiCall, AiForwarded, AiLever, NodeProject, Process, Project

log = logging.getLogger(__name__)
bp = Blueprint("node_ai", __name__)

BATCH = 500
EVERY = 30                                  # seconds between check-ins when no call wakes it sooner
STATE_FILE = Path.home() / ".config" / "procmon" / "ai_hub.json"
COUNTS = ("input_tokens", "output_tokens", "cache_write_tokens", "cache_read_tokens", "web_searches")


# ============================================================================ hub side

def _project(db, name: str, machine: str) -> str:
    """The hub's project of that name, or a new one that stands for the machine's."""
    row = db.query(Project).filter(func.lower(Project.name) == name.lower()).first()
    if row is None:
        row = Project(name=name)
        db.add(row)
        db.flush()
        db.add(NodeProject(project_id=row.id, machine=machine))
        db.flush()
    return str(row.id)


def elsewhere() -> dict[str, str]:
    """project id -> machine, for the projects known only through their AI calls. They have no processes here, so the
    dashboard leaves them out."""
    with get_session() as db:
        here = db.query(Process.project_id)
        return {str(p.project_id): p.machine for p in db.query(NodeProject).filter(NodeProject.project_id.notin_(here))}


def store(machine: str, calls: list) -> None:
    from procmon import ai_usage
    now = datetime.utcnow()
    with get_session() as db:
        ids, known = {}, {(str(l.project_id), l.category) for l in db.query(AiLever)}
        for c in calls:
            name, use = ai_usage._clean(c.get("project")), ai_usage._clean(c.get("category"))
            if not (name and use and ai_usage.valid_project_id(c.get("id")) and c.get("status") in ai_usage._STATUSES):
                continue
            if name not in ids:
                ids[name] = _project(db, name, machine)
            project_id = ids[name]
            if (project_id, use) not in known:              # its switch on the AI page
                known.add((project_id, use))
                db.add(AiLever(project_id=project_id, category=use, enabled=True))
            try:
                when = min(datetime.fromisoformat(c["at"]), now)
            except (KeyError, TypeError, ValueError):
                when = now
            n = {k: ai_usage._int(c.get(k)) for k in COUNTS}
            provider, model = ai_usage._clean(c.get("provider")), ai_usage._clean(c.get("model"))
            ran = " on ".join(x for x in (ai_usage._clean(c.get("process")), machine) if x)
            db.execute(insert(AiCall).values(
                id=str(uuid.UUID(str(c["id"]))), project_id=project_id, process_name=ran, category=use, provider=provider,
                model=model, status=c["status"], requested_model=ai_usage._clean(c.get("requested_model")),
                key_hint=ai_usage._clean(c.get("key_hint"), 40), latency_ms=ai_usage._int(c.get("latency_ms")) or None,
                created_at=when, cost=0.0 if ai_usage.is_free(provider, model) else ai_usage.cost_of(
                    model, n["input_tokens"], n["output_tokens"], n["cache_write_tokens"], n["cache_read_tokens"],
                    n["web_searches"], one_call=True), **n).on_conflict_do_nothing())


def _switches(names: list) -> dict:
    """What the AI page's switches say about the machine's projects, by name."""
    wanted = {str(n).lower(): str(n) for n in names[:500]}
    out = {}
    with get_session() as db:
        for name, category, enabled in (db.query(Project.name, AiLever.category, AiLever.enabled)
                                        .join(AiLever, AiLever.project_id == Project.id).filter(AiLever.enabled.is_(False))):
            if name.lower() in wanted:
                s = out.setdefault(wanted[name.lower()], {"enabled": True, "disabled": []})
                if category:
                    s["disabled"].append(category)
                else:
                    s["enabled"] = False
    return out


@bp.route("/node-link/ai", methods=["POST"])
def take():
    from procmon import link, tripwire
    machine = link._linked_name()
    if not machine:
        time.sleep(0.5)
        return jsonify({"error": "bad token"}), 401
    body = request.get_json(silent=True) or {}
    calls = [c for c in body.get("calls") or [] if isinstance(c, dict)][:BATCH]
    if calls:
        store(machine, calls)
    off = tripwire.is_off(look=bool(calls))
    return jsonify({"off": off, "limit": tripwire.limit(), "left": round(tripwire.allowance() - tripwire.today()["spent"], 4),
                    "switches": _switches(body.get("projects") or [])})


# ============================================================================ machine side

_state = None                               # the hub's last answer, with what this machine had spent when it was given
_wake = threading.Event()


def linked() -> bool:
    return bool(os.environ.get("PROCMON_HUB_URL") and os.environ.get("PROCMON_HUB_TOKEN"))


def state() -> dict:
    global _state
    if _state is None:
        try:
            _state = json.loads(STATE_FILE.read_text())
        except (OSError, ValueError):
            _state = {}
    return _state


def is_off() -> bool:
    from procmon import tripwire
    s = state()
    if s.get("off"):
        return True
    limit, day = float(s.get("limit") or 10), tripwire.day_start().isoformat()
    left, before = (float(s["left"]), float(s["spent"])) if s.get("day") == day else (limit, 0.0)
    return tripwire.today()["recorded"] - before >= left


def switches(project: str) -> dict:
    return (state().get("switches") or {}).get(project) or {"enabled": True, "disabled": []}


def wake() -> None:
    _wake.set()


def send_once(session=None) -> int:
    """Sends the calls the hub hasn't confirmed, and keeps its answer. Returns how many went."""
    global _state
    import requests
    from procmon import link, tripwire
    with get_session() as db:
        names = {str(p.id): p.name for p in db.query(Project)}
        rows = db.query(AiCall).filter(~db.query(AiForwarded).filter(AiForwarded.call_id == AiCall.id).exists()) \
            .order_by(AiCall.created_at).limit(BATCH).all()
        calls = [dict({k: getattr(r, k) for k in COUNTS}, id=str(r.id), project=names.get(str(r.project_id)),
                      process=r.process_name, category=r.category, provider=r.provider, model=r.model, status=r.status,
                      requested_model=r.requested_model, key_hint=r.key_hint, latency_ms=r.latency_ms,
                      at=r.created_at.isoformat()) for r in rows]
        day = tripwire.day_start()
        waiting = [r.id for r in rows]
    r = (session or requests).post(
        os.environ["PROCMON_HUB_URL"].rstrip("/") + "/node-link/ai", json={"calls": calls, "projects": sorted(names.values())},
        headers={**link.UA, "Authorization": "Bearer " + os.environ["PROCMON_HUB_TOKEN"]}, timeout=30)
    r.raise_for_status()
    said = r.json()
    with get_session() as db:
        if waiting:
            db.execute(insert(AiForwarded).values([{"call_id": i} for i in waiting]).on_conflict_do_nothing())
    # Only calls the hub has counted: what's still waiting comes off `left` until it's sent.
    _state = dict(said, day=day.isoformat(), spent=tripwire.today(sent_only=True)["recorded"],
                  at=datetime.now(timezone.utc).isoformat())
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(_state))
    os.replace(tmp, STATE_FILE)
    return len(calls)


def loop() -> None:
    from procmon import tripwire
    watched, quiet = 0.0, False
    while True:
        try:
            if time.time() - watched > 3600:
                watched = time.time()
                tripwire.install_watch()                    # scripts run by hand on this machine count too
            while send_once() == BATCH:
                pass
            quiet = False
        except Exception as e:
            if not quiet:
                log.warning("AI calls: can't reach the hub (%s); kept, and sent when it answers", type(e).__name__)
            quiet = True
        _wake.wait(EVERY)
        if _wake.is_set():
            _wake.clear()
            time.sleep(1)                                   # a burst of calls goes together


def start() -> None:
    threading.Thread(target=loop, daemon=True, name="node-ai").start()
