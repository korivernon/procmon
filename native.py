#!/usr/bin/python3
# ----------------------------------------------------------------------------
# Module     : procmon/native.py
# Description: What procmon's iPhone app (apple/) reads, and the Live Activity
#              pushes. Asked 12/20: "build procmon as its own native iOS app"
#              -- the AI, Claude, Projects, Usage and Cloudflare tabs, Home
#              Screen widgets, a Live Activity with the live 5-hour window,
#              an evening reminder and a weekly view.
#
#   Sign-in  POST /api/app/sign-in {username, password, pin, device} -> a token
#            (the same check as /login: ahïa ID's owner, or the procmon
#            password when ahïa ID is down). The app keeps the token in the
#            Keychain and sends "Authorization: Bearer <token>"; auth.py's
#            login_required accepts it on every existing /api/* route, so the
#            app reads the same JSON the web pages do. Only a SHA-256 of each
#            token is kept (app_tokens.json, untracked, chmod 600); sign-out
#            forgets it.
#   Glance   GET /api/app/glance -- the 5-hour window, today, this week and
#            30 days in one small answer, for the widgets and the AI tab.
#   Process  GET /api/app/process/<id> and .../events -- one process up close
#            (process_detail.py).
#   Weekly   GET /api/app/weekly -- this week by day, the last 8 weeks, top
#            projects this week.
#   Live     POST /api/app/activity {token, environment, kind: update|start}
#   Activity registers a Live Activity's push token (or the app's
#            push-to-start token); a loop pushes the window's figures every
#            5 minutes while one is running (more often when the % moves by a
#            point), ends it when the window resets, and starts a new one when
#            a new window opens (if a push-to-start token is on file).
#            Pushes are signed with the team's APNs key (APNS_KEY_PATH /
#            APNS_KEY_ID / APNS_TEAM_ID, the same .p8 pomtrader uses) and sent
#            with the system curl over HTTP/2, so procmon needs no new
#            packages.
#   Jobs     a card for any long job's progress, fed by a command: jobs.py.
# ----------------------------------------------------------------------------

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from flask import Blueprint, jsonify, request

logger = logging.getLogger(__name__)

HERE = Path(__file__).resolve().parent
TOKENS = HERE / "app_tokens.json"
ACTIVITIES = HERE / "app_activities.json"
BUNDLE = os.environ.get("PROCMON_APP_BUNDLE", "com.ahiasolutions.procmon")
HOSTS = {"development": "https://api.sandbox.push.apple.com", "production": "https://api.push.apple.com"}
TOKEN_DAYS = 180
PUSH_EVERY = 300            # seconds between Live Activity updates when nothing much moves
PUSH_ON_MOVE = 1.0          # ...or sooner when the window's % moves this much

bp = Blueprint("native", __name__)
_lock = threading.Lock()
_check: Optional[Callable[[str, str, str], tuple]] = None


# ---- tokens ----------------------------------------------------------------------------------------------------

def _digest(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def issue_token(device: str) -> str:
    raw = "pma_" + secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    with _lock:
        t = _read(TOKENS)
        t[_digest(raw)] = {"device": (device or "iPhone")[:60], "created": now.isoformat(),
                           "expires": (now + timedelta(days=TOKEN_DAYS)).isoformat(), "last_used": now.isoformat()}
        _write(TOKENS, t)
    return raw


def token_ok(raw: str) -> bool:
    """A live app token. Touches last_used at most once an hour, so reads don't rewrite the file each time."""
    if not raw or not raw.startswith("pma_"):
        return False
    d = _digest(raw)
    with _lock:
        t = _read(TOKENS)
        row = next((v for k, v in t.items() if hmac.compare_digest(k, d)), None)
        if not row:
            return False
        now = datetime.now(timezone.utc)
        if datetime.fromisoformat(row["expires"]) < now:
            t.pop(d, None)
            _write(TOKENS, t)
            return False
        if now - datetime.fromisoformat(row["last_used"]) > timedelta(hours=1):
            row["last_used"] = now.isoformat()
            _write(TOKENS, t)
    return True


def revoke(raw: str) -> None:
    with _lock:
        t = _read(TOKENS)
        if t.pop(_digest(raw or ""), None) is not None:
            _write(TOKENS, t)


def bearer() -> str:
    h = request.headers.get("Authorization", "")
    return h[7:].strip() if h.lower().startswith("bearer ") else ""


# ---- what the app reads ----------------------------------------------------------------------------------------

_glance = {"at": 0.0, "data": None}


def glance(fresh: bool = False) -> dict:
    """The 5-hour window, today, this week and 30 days: everything a widget or the Live Activity shows."""
    from procmon import ai_history, claude_usage
    if not fresh and _glance["data"] and time.time() - _glance["at"] < 30:
        return _glance["data"]
    ai_history.refresh_in_background()     # re-reads the transcripts when the last read is over 15 minutes old
    s = claude_usage.summary()
    r = claude_usage.report()
    p = r.get("pace") or {}
    ov = ai_history.overview("30d")
    wk = ai_history.overview("7d")
    tot = ov.get("totals") or {}
    week = wk.get("totals") or {}

    today = {k: float((ov.get("today") or {}).get(k) or 0) for k in ("cc", "apps", "total")}
    now = datetime.now(timezone.utc)       # the daily totals can be 15 minutes old (just after midnight: $0)
    live = claude_usage.used_between(now.astimezone(claude_usage.ET).replace(hour=0, minute=0, second=0, microsecond=0), now)
    if live > today["cc"]:
        today["total"] += live - today["cc"]
        today["cc"] = live
    wl = s.get("week")

    def ts(iso):
        try:
            return datetime.fromisoformat(iso).timestamp() if iso else None
        except ValueError:
            return None

    data = {
        "updated": time.time(),
        "window": {
            "open": bool(s.get("open")), "hit": bool(s.get("hit")),
            "pct": round(float(s.get("pct") or 0), 1),
            "used": round(float(p.get("used") or 0), 2), "limit": round(float(s.get("limit") or r.get("limit") or 0), 2),
            "start": ts(p.get("start")), "reset": ts(p.get("reset")), "reset_in": s.get("reset_in") or "",
            "projected_pct": round(float(p.get("projected_pct") or 0), 1),
            "rate_now": round(float(p.get("rate_now") or 0), 2),
            "line": s.get("line") or "", "sub": s.get("sub") or "",
        },
        "week_limit": {"pct": wl["pct"], "reset": ts(wl["reset"]), "read_at": ts(wl["read_at"]), "sub": wl["sub"]} if wl else None,
        "today": {k: round(v, 2) for k, v in today.items()},
        "week": {"total": round(float(week.get("total") or 0), 2), "prev": round(float(week.get("prev_total") or 0), 2),
                 "change": week.get("change")},
        "last30": {"total": round(float(tot.get("total") or 0), 2), "cc": round(float(tot.get("cc") or 0), 2),
                   "apps": round(float(tot.get("apps") or 0), 2), "per_day": round(float(tot.get("per_day") or 0), 2),
                   "change": tot.get("change"), "cc_responses": tot.get("cc_responses") or 0,
                   "apps_calls": tot.get("apps_calls") or 0},
        "days": [{"key": d["key"], "label": d["label"], "cc": round(d["cc"], 2), "apps": round(d["apps"], 2)}
                 for d in (wk.get("series") or [])],
    }
    _glance.update(at=time.time(), data=data)
    return data


def weekly() -> dict:
    """This week by day, the last 8 weeks (Mon-Sun) and this week's top projects."""
    from procmon import ai_history
    ai_history.refresh_in_background()
    ov = ai_history.overview("90d")
    wk = ai_history.overview("7d")
    weeks: dict[str, dict] = {}
    for d in ov.get("series") or []:
        day = datetime.fromisoformat(d["key"]).date()
        monday = day - timedelta(days=day.weekday())
        w = weeks.setdefault(monday.isoformat(), {"week": monday.isoformat(), "label": monday.strftime("%b %-d"),
                                                  "cc": 0.0, "apps": 0.0, "days": 0})
        w["cc"] += d.get("cc") or 0
        w["apps"] += d.get("apps") or 0
        w["days"] += 1
    last8 = sorted(weeks.values(), key=lambda w: w["week"])[-8:]
    for w in last8:
        w["cc"], w["apps"] = round(w["cc"], 2), round(w["apps"], 2)
        w["total"] = round(w["cc"] + w["apps"], 2)
    tot = wk.get("totals") or {}
    return {
        "days": [{"key": d["key"], "label": d["label"], "cc": round(d["cc"], 2), "apps": round(d["apps"], 2),
                  "responses": d.get("cc_responses") or 0, "calls": d.get("apps_calls") or 0}
                 for d in (wk.get("series") or [])],
        "total": round(float(tot.get("total") or 0), 2), "prev": round(float(tot.get("prev_total") or 0), 2),
        "change": tot.get("change"), "per_day": round(float(tot.get("per_day") or 0), 2),
        "cc_responses": tot.get("cc_responses") or 0, "apps_calls": tot.get("apps_calls") or 0,
        "weeks": last8,
        "projects": [{"name": p["name"], "total": round(p["total"], 2), "cc": round(p["cc"], 2), "apps": round(p["apps"], 2)}
                     for p in (wk.get("projects") or [])[:8]],
    }


# ---- Live Activity pushes --------------------------------------------------------------------------------------

_jwt = {"token": None, "at": 0.0}


def push_ready() -> bool:
    kp = os.path.expanduser(os.environ.get("APNS_KEY_PATH", "").strip())
    return bool(kp and os.path.isfile(kp) and os.environ.get("APNS_KEY_ID") and os.environ.get("APNS_TEAM_ID"))


def _provider_token() -> str:
    import jwt   # PyJWT + cryptography: in procmon's interpreter already
    if _jwt["token"] and time.time() - _jwt["at"] < 45 * 60:
        return _jwt["token"]
    with open(os.path.expanduser(os.environ["APNS_KEY_PATH"].strip())) as fh:
        key = fh.read()
    tok = jwt.encode({"iss": os.environ["APNS_TEAM_ID"].strip(), "iat": int(time.time())}, key, algorithm="ES256",
                     headers={"kid": os.environ["APNS_KEY_ID"].strip()})
    _jwt.update(token=tok, at=time.time())
    return tok


def _send(token: str, environment: str, payload: dict, priority: int = 5) -> tuple[int, str]:
    """One Live Activity push, through curl --http2 (Apple's push service only speaks HTTP/2). (status, reason)."""
    host = HOSTS.get(environment, HOSTS["production"])
    cmd = ["curl", "-sS", "--http2", "-o", "-", "-w", "\n%{http_code}", "-X", "POST",
           "-H", f"authorization: bearer {_provider_token()}",
           "-H", f"apns-topic: {BUNDLE}.push-type.liveactivity", "-H", "apns-push-type: liveactivity",
           "-H", f"apns-priority: {priority}", "--data-binary", "@-", f"{host}/3/device/{token}"]
    try:
        out = subprocess.run(cmd, input=json.dumps(payload).encode(), capture_output=True, timeout=20).stdout.decode()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 0, str(e)
    body, _, code = out.rpartition("\n")
    reason = ""
    if code != "200":
        try:
            reason = json.loads(body or "{}").get("reason", "")
        except ValueError:
            reason = body[:200]
    return int(code or 0), reason


def content_state(g: dict) -> dict:
    """What the Live Activity draws (Swift: WindowAttributes.ContentState). Times are seconds since 1970."""
    w = g["window"]
    return {"pct": w["pct"], "used": w["used"], "limit": w["limit"], "reset": w["reset"] or 0,
            "projected": w["projected_pct"], "today": g["today"]["total"], "hit": w["hit"], "updated": g["updated"]}


def register_activity(token: str, environment: str, kind: str) -> None:
    with _lock:
        a = _read(ACTIVITIES)
        if kind == "start":
            a["start"] = {"token": token, "environment": environment, "at": time.time()}
        else:
            a.setdefault("live", {})[token] = {"environment": environment, "at": time.time(), "sent": 0, "pct": None,
                                               "window": None}
        _write(ACTIVITIES, a)


def forget_activity(token: str, kind: str = "update") -> None:
    """Sign-out or the app's Live Activity switch turned off: forget a card's token, or (kind start) the start token."""
    with _lock:
        a = _read(ACTIVITIES)
        if kind == "start":
            if a.pop("start", None) is not None:
                _write(ACTIVITIES, a)
        elif a.get("live", {}).pop(token, None) is not None:
            _write(ACTIVITIES, a)


_DEAD = {"BadDeviceToken", "Unregistered", "DeviceTokenNotForTopic", "ExpiredToken"}


def push_once(now: Optional[float] = None, send=None) -> dict:
    """One pass: update each running Live Activity that's due, end ones whose window has reset, start one when a new
    window has opened and none is running. Returns what it did (for the log and the check script)."""
    send = send or _send
    now = now or time.time()
    did = {"updated": 0, "ended": 0, "started": 0, "dropped": 0}
    with _lock:
        a = _read(ACTIVITIES)
    live = a.get("live", {})
    if not live and not a.get("start"):
        return did
    g = glance(fresh=True)
    w = g["window"]
    state = content_state(g)
    changed = False
    gone: set[str] = set()          # tokens this pass ended or dropped
    touched: set[str] = set()       # top-level keys this pass removed
    for tok, row in list(live.items()):
        if row.get("window") is None:
            row["window"] = w["start"]
        if w["start"] and row["window"] and w["start"] != row["window"]:
            # the window it was started for has reset: end it, showing the final figures for a few minutes
            code, why = send(tok, row["environment"], {"aps": {"timestamp": int(now), "event": "end",
                                                                 "content-state": state, "dismissal-date": int(now) + 900}})
            live.pop(tok)
            gone.add(tok)
            did["ended"] += 1
            changed = True
            continue
        due = now - row.get("sent", 0) >= PUSH_EVERY
        moved = row.get("pct") is None or abs(w["pct"] - row["pct"]) >= PUSH_ON_MOVE
        if not (due or moved):
            continue
        # a real move goes out at high priority (iOS holds low-priority ones back, seen in the simulator 12/21);
        # the five-minute refresh at low priority, which iOS budgets more freely
        code, why = send(tok, row["environment"], {"aps": {"timestamp": int(now), "event": "update",
                                                             "content-state": state,
                                                             "stale-date": int(now) + 2 * PUSH_EVERY}},
                         priority=10 if moved else 5)
        if code == 200:
            row.update(sent=now, pct=w["pct"])
            did["updated"] += 1
        elif why in _DEAD or code == 410:
            live.pop(tok)
            gone.add(tok)
            did["dropped"] += 1
        else:
            logger.warning("Live Activity push failed: %s %s", code, why)
        changed = True
    st = a.get("start")
    if st and not live and w["open"] and w["start"] and a.get("started_window") != w["start"]:
        code, why = send(st["token"], st["environment"], {"aps": {
            "timestamp": int(now), "event": "start", "content-state": state,
            "attributes-type": "WindowAttributes", "attributes": {"windowStart": w["start"]},
            "alert": {"title": "New Claude Code window", "body": w["line"] or "A new 5-hour window opened."}}}, priority=10)
        if code == 200:
            a["started_window"] = w["start"]
            did["started"] += 1
        elif why in _DEAD:
            a.pop("start", None)
            touched.add("start")
        changed = True
    if changed:
        # write back only what this pass changed, so a token registered while it was sending isn't lost
        with _lock:
            fresh = _read(ACTIVITIES)
            rows = fresh.setdefault("live", {})
            for tok in list(rows):
                if tok in gone:
                    rows.pop(tok)
                elif tok in live:
                    rows[tok] = live[tok]
            for k in ("start", "started_window"):
                if k in a:
                    fresh[k] = a[k]
                elif k in touched:
                    fresh.pop(k, None)
            _write(ACTIVITIES, fresh)
    return did


def push_loop(interval: int = 60) -> None:
    if not push_ready():
        logger.info("native: no APNs key configured, so Live Activities update only from the app")
        return
    while True:
        try:
            did = push_once()
            if any(did.values()):
                logger.info("native: Live Activity pushes %s", did)
        except Exception:
            logger.exception("native: Live Activity push pass failed")
        time.sleep(interval)


def start() -> None:
    threading.Thread(target=push_loop, daemon=True, name="native-push").start()
    if push_ready():
        from procmon import jobs
        threading.Thread(target=jobs.loop, daemon=True, name="job-cards").start()


# ---- routes ----------------------------------------------------------------------------------------------------

@bp.route("/api/app/sign-in", methods=["POST"])
def app_sign_in():
    b = request.get_json(silent=True) or {}
    ok, error = _check((b.get("username") or "").strip(), b.get("password") or "", (b.get("pin") or "").strip())
    if not ok:
        return jsonify({"error": error or "Incorrect username, password or PIN."}), 401
    return jsonify({"token": issue_token(b.get("device") or "iPhone"), "days": TOKEN_DAYS})


@bp.route("/api/app/sign-out", methods=["POST"])
def app_sign_out():
    revoke(bearer())
    return jsonify({"ok": True})


def _app_only(view):
    """The app's own routes take only an app token (the web pages never call them)."""
    import functools

    @functools.wraps(view)
    def wrapped(*a, **k):
        if not token_ok(bearer()):
            return jsonify({"error": "signed out"}), 401
        return view(*a, **k)
    return wrapped


@bp.route("/api/app/glance")
@_app_only
def app_glance():
    return jsonify(glance())


@bp.route("/api/app/weekly")
@_app_only
def app_weekly():
    return jsonify(weekly())


@bp.route("/api/app/process/<uuid:process_id>")
@_app_only
def app_process(process_id):
    from procmon import process_detail
    from procmon.db import get_session
    with get_session() as db:
        d = process_detail.detail(db, str(process_id))
    return jsonify(d) if d else (jsonify({"error": "That process isn't in procmon anymore."}), 404)


@bp.route("/api/app/project/<uuid:project_id>")
@_app_only
def app_project(project_id):
    from procmon import process_detail
    from procmon.db import get_session
    with get_session() as db:
        d = process_detail.project(db, str(project_id))
    return jsonify(d) if d else (jsonify({"error": "That project isn't in procmon anymore."}), 404)


@bp.route("/api/app/process/<uuid:process_id>/events")
@_app_only
def app_process_events(process_id):
    from procmon import process_detail
    from procmon.db import get_session
    with get_session() as db:
        return jsonify(process_detail.history(db, str(process_id), only=request.args.get("only", ""),
                                              offset=request.args.get("offset", 0, type=int)))


@bp.route("/api/app/activity", methods=["POST", "DELETE"])
@_app_only
def app_activity():
    b = request.get_json(silent=True) or {}
    tok = (b.get("token") or "").strip()
    if not tok or not all(c in "0123456789abcdefABCDEF" for c in tok):
        return jsonify({"error": "token is required"}), 400
    if request.method == "DELETE":
        forget_activity(tok, "start" if b.get("kind") == "start" else "update")
    else:
        env = b.get("environment") if b.get("environment") in HOSTS else "production"
        register_activity(tok, env, "start" if b.get("kind") == "start" else "update")
    return jsonify({"ok": True, "push": push_ready()})


@bp.route("/api/app/job-card", methods=["POST", "DELETE"])
@_app_only
def app_job_card():
    from procmon import jobs
    return jobs.route()


def register(app, check: Callable[[str, str, str], tuple]) -> None:
    global _check
    _check = check
    app.register_blueprint(bp)
