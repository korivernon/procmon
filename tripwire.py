"""The daily limit on AI API spending (asked 12/26: "there shouldn't be more than $10 spent in a day ... if there is,
it should kill all api ai processes and flag to me to check").

Past the limit, every AI call is refused in every app procmon runs, and hand-run scripts that called AI are ended.
The apps themselves stay up: pomtrader's stops and exits run in the same processes as its AI. AI stays off, past midnight
too, until the owner turns it back on, which allows another day's limit from there.

What counts, per day in New York: every call ai_shim reported (apps, and scripts through ai_shim/outside.py), plus, with
an admin key, what the providers billed that nobody reported. A call with no known price counts at UNPRICED rates here,
so an unknown model can't slip under the limit."""
from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import psutil
from flask import Blueprint, jsonify, request
from sqlalchemy import text

from procmon import machine, node_ai
from procmon.auth import login_required
from procmon.db import get_session
from procmon.models import AiTrip, Process, Project

log = logging.getLogger(__name__)
bp = Blueprint("tripwire", __name__)

ET = ZoneInfo("America/New_York")
UNPRICED = (5.00, 25.00)                    # USD per million tokens in, out
CLOUD = ("anthropic", "openai", "xai", "google")
CHECK_SECONDS = 60
LIMIT_FILE = Path.home() / ".config" / "procmon" / "ai_limit.json"
LOWEST, HIGHEST = 1, 500
DEVELOPMENT = Path(machine.root())            # ~/Development here, ~/Servers on a linked machine
WATCH_FILE = "procmon_ai_watch.pth"
OUTSIDE = Path(__file__).resolve().parent / "ai_shim" / "outside.py"

_lock = threading.RLock()
_state = {"loaded": False, "trip": None}    # trip: the one AI is off for, or None
_scripts = {}                               # pid -> {"script", "started", "called"}


def limit() -> float:
    """Dollars a day: what the owner set on the page or in the app, else PROCMON_AI_DAILY_LIMIT, else 10."""
    for read in (lambda: json.loads(LIMIT_FILE.read_text())["limit"], lambda: os.environ["PROCMON_AI_DAILY_LIMIT"]):
        try:
            value = float(read())
            if LOWEST <= value <= HIGHEST:
                return value
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return 10.0


def set_limit(value) -> float:
    """Raises ValueError with words for the owner. Lowering it below what today has cost turns AI off right away;
    raising it doesn't turn AI back on by itself."""
    try:
        value = round(float(value), 2)
    except (TypeError, ValueError):
        raise ValueError("Enter a dollar amount.") from None
    if isinstance(value, bool) or not LOWEST <= value <= HIGHEST:       # NaN fails this too
        raise ValueError("Enter an amount from $%g to $%g." % (LOWEST, HIGHEST))
    LIMIT_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = LIMIT_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"limit": value, "set_at": datetime.now(timezone.utc).isoformat()}))
    os.replace(tmp, LIMIT_FILE)
    log.info("tripwire: the owner set the daily AI limit to $%.2f", value)
    check()
    return value


def day_start() -> datetime:
    """Midnight in New York, as the naive UTC ai_calls uses."""
    midnight = datetime.now(ET).replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(timezone.utc).replace(tzinfo=None)


# ---- what today cost --------------------------------------------------------------------------------------------------

def today(sent_only: bool = False) -> dict:
    """sent_only: on a linked machine, just the calls the hub has confirmed."""
    since = day_start()
    sent = "AND EXISTS (SELECT 1 FROM procmon.ai_forwarded f WHERE f.call_id = c.id)" if sent_only else ""
    with get_session() as db:
        rows = db.execute(text(f"""
            SELECT p.name AS app, c.category, c.process_name, COUNT(*) AS calls, COALESCE(SUM(c.cost), 0) AS cost,
                   COALESCE(SUM(c.input_tokens + c.cache_write_tokens + c.cache_read_tokens)
                            FILTER (WHERE c.cost IS NULL AND c.provider = ANY(:cloud)), 0) AS unpriced_in,
                   COALESCE(SUM(c.output_tokens) FILTER (WHERE c.cost IS NULL AND c.provider = ANY(:cloud)), 0) AS unpriced_out
            FROM procmon.ai_calls c JOIN procmon.projects p ON p.id = c.project_id
            WHERE c.created_at >= :since AND c.status <> 'blocked' {sent} GROUP BY 1, 2, 3""")
            .bindparams(since=since, cloud=list(CLOUD))).mappings().all()
    uses = [{"app": r["app"], "use": r["category"], "process": r["process_name"], "calls": int(r["calls"]),
             "cost": round(float(r["cost"]) + (float(r["unpriced_in"]) * UNPRICED[0]
                                               + float(r["unpriced_out"]) * UNPRICED[1]) / 1e6, 4)} for r in rows]
    uses.sort(key=lambda u: -u["cost"])
    recorded = sum(u["cost"] for u in uses)
    unseen = _unseen(since)
    return {"spent": round(recorded + unseen, 4), "recorded": round(recorded, 4), "unseen": round(unseen, 4), "top": uses[:6]}


def _unseen(since: datetime) -> float:
    """Billed today by a provider with no record here; needs an admin key, and trails by up to an hour or so."""
    try:
        from procmon import provider_usage
        if not any(provider_usage.configured().values()):
            return 0.0
        start = since.strftime("%Y-%m-%dT%H:%M:%SZ")
        return sum(h.get("unaccounted_cost") or 0 for d in provider_usage.summary()["providers"].values()
                   for h in d["hourly"] if h["start"] >= start)
    except Exception:
        log.exception("tripwire: the providers' reports")
        return 0.0


# ---- tripping ---------------------------------------------------------------------------------------------------------

def _row(t: AiTrip) -> dict:
    return {"id": str(t.id), "tripped_at": t.tripped_at.isoformat() + "Z", "spent": t.spent, "allowance": t.allowance,
            "detail": t.detail or {}, "told": t.told}


def active() -> dict | None:
    """The trip AI is off for, or None. Read from memory: every sync asks."""
    with _lock:
        if not _state["loaded"]:
            with get_session() as db:
                t = db.query(AiTrip).filter(AiTrip.resumed_at.is_(None)).order_by(AiTrip.tripped_at.desc()).first()
                _state.update(loaded=True, trip=_row(t) if t else None)
        return _state["trip"]


def is_off(look: bool = False) -> bool:
    """For the paths every AI call goes through (look=True counts today's spending first). A fault here is logged and
    leaves AI as it was, so the tripwire can't be what breaks an app."""
    try:
        if node_ai.linked():
            return node_ai.is_off()
        return bool(check() if look else active())
    except Exception:
        log.exception("tripwire")
        if node_ai.linked():
            return bool(node_ai.state().get("off"))
        with _lock:
            return bool(_state["trip"])


def allowance() -> float:
    """Today's limit, or another limit's worth on top of what the day had cost when AI was last turned back on."""
    with get_session() as db:
        t = (db.query(AiTrip).filter(AiTrip.resumed_at >= day_start()).order_by(AiTrip.resumed_at.desc()).first())
        return round((t.resumed_spent or 0) + limit(), 4) if t else limit()


def check() -> dict | None:
    with _lock:
        if active():
            return _state["trip"]
        now, most = today(), allowance()
        if now["spent"] < most:
            return None
        ended = _end_scripts()
        with get_session() as db:
            t = AiTrip(tripped_at=datetime.utcnow(), spent=now["spent"], allowance=most,
                       detail={"top": now["top"], "unseen": now["unseen"], "ended": ended})
            db.add(t)
            db.flush()
            _state["trip"] = _row(t)
        log.warning("tripwire: $%.2f of AI today, limit $%.2f: AI is off everywhere; ended %s", now["spent"], most, ended)
        threading.Thread(target=_tell, daemon=True).start()
        return _state["trip"]


def resume() -> dict:
    with _lock:
        if active():
            spent = today()["spent"]
            with get_session() as db:
                for t in db.query(AiTrip).filter(AiTrip.resumed_at.is_(None)):
                    t.resumed_at, t.resumed_spent = datetime.utcnow(), spent
            _state["trip"] = None
    return status()


def status() -> dict:
    trip = active()
    now = today()
    return {"tripped": bool(trip), "trip": trip, "limit": limit(), "allowance": allowance(), "today": now}


# ---- telling the owner ------------------------------------------------------------------------------------------------

def message(trip: dict) -> str:
    d = trip["detail"]
    lines = ["procmon turned off all AI API calls: $%.2f spent today, over the $%.2f limit." % (trip["spent"], trip["allowance"])]
    if d.get("top"):
        lines.append("Most of it: " + "; ".join("%s, %s $%.2f" % (u["app"], u["use"], u["cost"]) for u in d["top"][:3]) + ".")
    if d.get("unseen"):
        lines.append("$%.2f was billed by calls procmon didn't see." % d["unseen"])
    if d.get("ended"):
        lines.append("Ended: " + ", ".join(d["ended"]) + ".")
    lines.append("Apps are still running without AI. Check it and turn AI back on: https://procmon.ahiasolutions.com/ai")
    return "\n".join(lines)


def _tell() -> None:
    """Text and email. Tried again every minute until one gets through."""
    trip = active()
    if not trip or trip["told"]:
        return
    from procmon import emailer, photon_client
    said, got = message(trip), []
    phone = os.environ.get("PROCMON_NOTIFY_PHONE", "")
    if phone and photon_client.PHOTON_SHARED_SECRET:
        try:
            photon_client.send_imessage(phone, said)
            got.append("text")
        except Exception as e:
            log.warning("tripwire text: %s", e)
    if emailer.PROCMON_NOTIFY_EMAIL:
        try:
            emailer.send_email(emailer.PROCMON_NOTIFY_EMAIL, "procmon: AI turned off, $%.2f spent today" % trip["spent"], said)
            got.append("email")
        except Exception as e:
            log.warning("tripwire email: %s", e)
    if got:
        with _lock:
            with get_session() as db:
                t = db.query(AiTrip).filter_by(id=trip["id"]).one()
                t.told = ", ".join(got)
            if _state["trip"] and _state["trip"]["id"] == trip["id"]:
                _state["trip"]["told"] = ", ".join(got)


# ---- scripts procmon didn't start ---------------------------------------------------------------------------------------

def _started(pid: int) -> str:
    return subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout.strip()


def script_seen(outside: dict, called: bool) -> tuple[str | None, str]:
    """(the project a hand-run script's calls belong to, the name to record it under)."""
    script = str(outside.get("script") or "script")[:60]
    try:
        pid = int(outside.get("pid"))
        with _lock:
            known = _scripts.get(pid)
            began = _started(pid)
            if known is None or known["started"] != began:
                known = _scripts[pid] = {"script": script, "started": began, "called": False}
            known["called"] = known["called"] or called
            if len(_scripts) > 200:
                for old in [p for p, k in _scripts.items() if _started(p) != k["started"]]:
                    _scripts.pop(old)
    except (TypeError, ValueError, OSError, subprocess.SubprocessError):      # Windows has no ps
        pass
    with get_session() as db:
        by_name = {name.lower(): str(pid) for pid, name in db.query(Project.id, Project.name)}
        by_folder = {}
        for project_id, folder in db.query(Process.project_id, Process.working_dir).filter(Process.working_dir.isnot(None)):
            by_folder.setdefault(_folder(folder), str(project_id))
    for place in (outside.get("path"), outside.get("cwd"), outside.get("prefix")):
        folder = _folder(place)
        found = folder and (by_name.get(folder.lower()) or by_folder.get(folder))
        if found:
            return found, "not started by procmon: " + script
    return by_name.get("procmon") or next(iter(by_name.values()), None), "not started by procmon: " + script


def _folder(place) -> str | None:
    try:
        return Path(os.path.expanduser(str(place or ""))).relative_to(DEVELOPMENT).parts[0]
    except (ValueError, IndexError):
        return None


def _apps() -> tuple[set, set]:
    """(pids launchd keeps running, what procmon's own processes run: "x.y" of -m x.y, or "x.py")."""
    listed = subprocess.run(["launchctl", "list"], capture_output=True, text=True, timeout=10).stdout.splitlines()
    pids = {int(line.split()[0]) for line in listed if line.split() and line.split()[0].isdigit()}
    with get_session() as db:
        commands = [c for c, in db.query(Process.command)]
    return pids, {w for c in commands for w in _runs(c.split())}


def _runs(words: list[str]) -> set[str]:
    words = [w.strip("\"'();&") for w in words]
    return ({os.path.basename(w) for w in words if w.endswith(".py")}
            | {words[i + 1] for i, w in enumerate(words[:-1]) if w == "-m"})


def _is_app(pid: int, services: set, commands: set) -> bool:
    """One of the owner's apps rather than a script: ending pomtrader restarted by hand would take live stops with it.
    Its AI is refused like everyone's; it just isn't ended. Anything that can't be read counts as an app."""
    try:
        me = psutil.Process(pid)
        if _runs(me.cmdline()) & commands:
            return True
        return any(p.pid in services or "PROCMON_ID" in p.environ() for p in [me, *me.parents()] if p.pid > 1)
    except psutil.Error:
        return True


def _end_scripts() -> list[str]:
    """Ends the hand-run scripts that called AI. The start time has to match, so a reused pid is never hit."""
    ended = []
    try:
        services, commands = _apps()
    except Exception:
        log.exception("tripwire: can't tell apps from scripts, so none are ended (their AI is still off)")
        return ended
    for pid, s in list(_scripts.items()):
        try:
            if (s["called"] and s["started"] and _started(pid) == s["started"] and pid != os.getpid()
                    and not _is_app(pid, services, commands)):
                os.kill(pid, signal.SIGTERM)
                ended.append(s["script"])
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("tripwire: couldn't end %s (%s): %s", s["script"], pid, e)
        _scripts.pop(pid, None)
    return ended


def watch_places(root: Path = DEVELOPMENT) -> list[Path]:
    """site-packages of every venv in ~/Development, and Homebrew's Pythons."""
    out = []
    for pattern in ("*/pyvenv.cfg", "*/.*/pyvenv.cfg", "*/*/pyvenv.cfg", "*/*/.venv/pyvenv.cfg", "*/*/venv/pyvenv.cfg"):
        for cfg in root.glob(pattern):
            out += [*cfg.parent.glob("lib/python3*/site-packages"), *cfg.parent.glob("Lib/site-packages")]
    if root == DEVELOPMENT and Path("/opt/homebrew/lib").is_dir():
        out += Path("/opt/homebrew/lib").glob("python3*/site-packages")
    return sorted({p for p in out if p.is_dir()})


def install_watch(root: Path = DEVELOPMENT) -> int:
    """Puts the one-line .pth where hand-run scripts load it. A missing outside.py makes it do nothing."""
    path = str(OUTSIDE)
    line = ("import os; p = %r; os.path.exists(p) and exec(compile(open(p).read(), p, 'exec'), {'_HERE': p})\n" % path)
    n = 0
    for place in watch_places(root):
        f = place / WATCH_FILE
        try:
            if not f.exists() or f.read_text() != line:
                tmp = place / (WATCH_FILE + ".tmp")
                tmp.write_text(line)
                os.replace(tmp, f)
            n += 1
        except OSError as e:
            log.warning("tripwire: can't watch %s: %s", place, e)
    return n


# ---- running ----------------------------------------------------------------------------------------------------------

def loop() -> None:
    watched = 0.0
    while True:
        try:
            if time.time() - watched > 3600:                # new venvs join within the hour
                watched = time.time()
                log.info("tripwire: watching %d Pythons, limit $%.2f a day", install_watch(), limit())
            check()
            _tell()
        except Exception:
            log.exception("tripwire check")
        time.sleep(CHECK_SECONDS)


def start() -> None:
    if node_ai.linked():                    # a linked machine: the hub keeps the limit and is told of every call
        node_ai.start()
        return
    threading.Thread(target=loop, daemon=True, name="tripwire").start()


@bp.route("/api/ai/tripwire")
@login_required
def api_status():
    if node_ai.linked():                    # the limit is the hub's; this machine only follows it
        return jsonify({"error": "This computer follows the limit on your main procmon."}), 404
    return jsonify(status())


@bp.route("/api/ai/tripwire/resume", methods=["POST"])
@login_required
def api_resume():
    if node_ai.linked():
        return jsonify({"error": "Turn AI back on from your main procmon."}), 400
    return jsonify(resume())


@bp.route("/api/ai/tripwire/limit", methods=["POST"])
@login_required
def api_limit():
    if node_ai.linked():
        return jsonify({"error": "Change the limit on your main procmon."}), 400
    try:
        set_limit((request.get_json(silent=True) or {}).get("limit"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(status())


def register(app) -> None:
    app.register_blueprint(bp)
    app.register_blueprint(node_ai.bp)
