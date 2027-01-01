#!/usr/bin/env python3
# ----------------------------------------------------------------------------
# Module     : procmon/jobs.py
# Description: A Lock Screen card on the iPhone for a long job: its title, how
#              many are done, how many are left, when that was last heard.
#              Asked 1/1/2027, for the Vitals reading queue: "keep alive
#              activity open for it to stay at the top".
#
#   Any program on this Mac says how far its job is, at least every 15 minutes
#   (once a minute is fine; saying the same numbers again keeps the card up):
#
#     python3 ~/Development/procmon/jobs.py vitals-reading 4 216 "Vitals: reading documents" --now "3 readers working"
#     python3 ~/Development/procmon/jobs.py vitals-reading finish
#
#   --now is what it's doing at the moment, up to 60 characters; left out, the line goes. When it should finish is
#   worked out from the last hour's pace, or said with --eta (seconds since 1970).
#
#   That only writes ~/.config/procmon/jobs/<id>.json. It's a command and not a
#   web route on purpose: procmon is behind a Cloudflare tunnel, so a visit
#   from outside also looks like one from this Mac.
#
#   COUNTS AND PLAIN WORDS ONLY. The title and the now line go to Apple's push
#   service and show on a locked phone: never a name, a file's name or anything
#   from a record. Neither is ever written to the log.
#
#   The running procmon looks at those files every 10 seconds (loop): it starts
#   a card by push (the app can be closed), updates it as the count moves, and
#   ends it when the job finishes or hasn't been heard from for 20 minutes. iOS
#   ends any card after 8 hours, so a longer job gets a fresh one just before.
#   A card that was swiped away stays away for that run.
#
#   The app (apple/Procmon/JobCards.swift) sends its push-to-start token and
#   each card's own token to POST /api/app/job-card. Kept in app_jobs.json.
# ----------------------------------------------------------------------------

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from pathlib import Path

DIR = Path.home() / ".config/procmon/jobs"
STATE = Path(__file__).resolve().parent / "app_jobs.json"
QUIET = 20 * 60             # not heard from for this long: the card ends
STALE = 15 * 60             # the card itself says "not updated" after this long without a push
LEAST = 60                  # seconds between two updates of one card: iOS allows each app only so many (239 left after one, 1/1)
REFRESH = 5 * 60            # the same count is sent again this often, so "updated" stays true
RENEW = 7.5 * 3600          # iOS ends a card at 8 hours
STAYS = 15 * 60             # how long an ended card stays on the Lock Screen
FORGET = 24 * 3600
PACE = 3600                 # the finish is estimated from this much of the past
PACE_LEAST = 5 * 60         # ...and not before there's this much of it, and three done in it

_lock = threading.Lock()


# ---- what a job says (this half needs nothing but Python, and runs as a command) ----

def _read(path: Path) -> dict:
    try:
        d = json.loads(path.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path: Path, data: dict) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def _file(job: str) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", job):
        raise ValueError("the job's id is small letters, digits and dashes, at most 40")
    return DIR / f"{job}.json"


def _finish_at(seen: list, left: int) -> float:
    """When it should be done at the pace of the last hour; 0 while there's too little to go by."""
    (t0, d0), (t1, d1) = seen[0], seen[-1]
    if left <= 0 or t1 - t0 < PACE_LEAST or d1 - d0 < 3:
        return 0
    return t1 + left * (t1 - t0) / (d1 - d0)


def post(job: str, done: int, total: int, title: str = "", doing: str = "", eta: float = 0, now: float | None = None) -> dict:
    """How far it is. A job that had finished or gone quiet starts a new run, and so a new card."""
    now = now or time.time()
    f = _file(job)
    was = _read(f)
    title = " ".join(str(title).split())[:60] or was.get("title") or ""
    if not title:
        raise ValueError("the first time, give it a title")
    if total < 1 or not 0 <= done <= total:
        raise ValueError("done is between 0 and the total, and the total is at least 1")
    new = not was or was.get("finished") or now - was.get("at", 0) > QUIET
    DIR.mkdir(parents=True, exist_ok=True)
    seen = [] if new or done < was["done"] else [x for x in was.get("seen", []) if now - x[0] <= PACE]
    seen.append([round(now), done])
    row = {"title": title, "done": done, "total": total, "at": now, "run": int(now) if new else was["run"], "finished": False,
           "now": " ".join(str(doing).split())[:60], "eta": eta or _finish_at(seen, total - done), "seen": seen}
    _write(f, row)
    return row


def finish(job: str, now: float | None = None) -> bool:
    f = _file(job)
    was = _read(f)
    if not was or was.get("finished"):
        return False
    _write(f, {**was, "finished": True, "at": now or time.time()})
    return True


def main(argv: list[str]) -> int:
    try:
        more = {}
        for flag, key, kind in (("--now", "doing", str), ("--eta", "eta", float)):
            if flag in argv[:-1]:
                i = argv.index(flag)
                more[key] = kind(argv[i + 1])
                argv = argv[:i] + argv[i + 2:]
        if len(argv) == 2 and argv[1] == "finish" and not more:
            print("finished" if finish(argv[0]) else "nothing was running under that id")
            return 0
        if len(argv) in (3, 4):
            r = post(argv[0], int(argv[1]), int(argv[2]), *argv[3:], **more)
            print(f"{r['done']} of {r['total']}, {r['total'] - r['done']} left")
            return 0
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    print('usage: jobs.py ID DONE TOTAL ["Title"] [--now "What it is doing"] [--eta SECONDS_SINCE_1970]   |   jobs.py ID finish', file=sys.stderr)
    return 2


# ---- the cards ----
# app_jobs.json: {"phones": {device: {token, environment}}, "cards": {"job|run|device": {...}}}

def _edit(change) -> None:
    """One change to what's kept, on a fresh read: the app can send a token while a push is on its way."""
    with _lock:
        s = _read(STATE)
        s.setdefault("phones", {}), s.setdefault("cards", {})
        change(s)
        _write(STATE, s)


def _mark(key: str, **what) -> None:
    _edit(lambda s: s["cards"].setdefault(key, {}).update(what))


def phone(device: str, token: str, environment: str) -> None:
    _edit(lambda s: s["phones"].update({device: {"token": token, "environment": environment}}))


def card(device: str, job: str, run: int, token: str, environment: str) -> None:
    """A card's own token. A new one means the count is sent to it again."""
    def change(s):
        c = s["cards"].setdefault(f"{job}|{run}|{device}", {"started": time.time()})
        if c.get("token") != token:
            c.update(token=token, environment=environment, sent=0, shown=None)
    _edit(change)


def swiped(device: str, job: str, run: int) -> None:
    _mark(f"{job}|{run}|{device}", over=True)


def forget(device: str) -> None:
    """Signed out, or the switch turned off: nothing more is sent to this phone. The app takes its own cards down."""
    def change(s):
        s["phones"].pop(device, None)
        for k, c in s["cards"].items():
            if k.endswith("|" + device):
                c["over"] = True
    _edit(change)


def _state(j: dict, phase: str) -> dict:
    """What the card draws (Swift: JobAttributes.ContentState)."""
    return {"title": j["title"], "done": j["done"], "total": j["total"], "updated": j["at"], "phase": phase,
            "now": j.get("now") or "", "eta": j.get("eta") or 0}


def push_once(now: float | None = None, send=None) -> dict:
    """One pass over the jobs and the cards. Returns what it did: counts only, for the log and the check."""
    from procmon import native
    send = send or native._send
    now = now or time.time()
    did = {"started": 0, "updated": 0, "ended": 0, "failed": 0}
    jobs = {}
    for f in DIR.glob("*.json") if DIR.is_dir() else []:
        j = _read(f)
        if not {"title", "done", "total", "at", "run"} <= set(j):
            continue
        if now - j["at"] > FORGET:
            f.unlink(missing_ok=True)
            continue
        jobs[f.stem] = {**j, "phase": "done" if j.get("finished") else "quiet" if now - j["at"] > QUIET else "running"}
    with _lock:
        s = _read(STATE)
    phones, cards = s.get("phones", {}), s.get("cards", {})

    def end(key, c, j, phase, stays):
        """False while Apple hasn't taken it, so it's tried again."""
        if not c.get("token"):
            return False                    # its token can still be on its way from the phone
        code, why = send(c["token"], c["environment"], {"aps": {
            "timestamp": int(now), "event": "end", "content-state": _state(j, phase), "dismissal-date": int(now + stays)}}, 10)
        if code == 200 or code == 410 or why in native._DEAD:
            did["ended"] += 1
            return True
        did["failed"] += 1
        return False

    # ---- the cards that are up
    for key, c in cards.items():
        job, run, device = key.split("|", 2)
        if now - c.get("started", 0) > FORGET:
            _edit(lambda s, key=key: s["cards"].pop(key, None))
            continue
        if c.get("over") or now < c.get("again", 0):
            continue
        j = jobs.get(job)
        if not j or str(j["run"]) != run or j["phase"] != "running":
            mine = j and str(j["run"]) == run
            last = j if mine else {"title": "Finished", "done": 1, "total": 1, "at": now}
            if end(key, c, last, j["phase"] if mine else "done", STAYS if mine else 0):
                _mark(key, over=True)
            elif c.get("token"):
                _mark(key, again=now + 60)
            continue
        if not c.get("token"):
            continue
        if now - c.get("started", now) > RENEW and device in phones:
            if end(key, c, j, "renewed", 0):          # the app knows by that word that it wasn't swiped away
                _edit(lambda s, key=key: s["cards"].pop(key, None))     # so the part below starts a fresh one
                cards = {k: v for k, v in cards.items() if k != key}
            continue
        shown, line = [j["title"], j["done"], j["total"]], j.get("now") or ""
        moved, since = shown != c.get("shown"), now - c.get("sent", 0)
        if not ((moved or line != c.get("line", "")) and since >= LEAST or since >= REFRESH):
            continue
        # a move goes out at high priority: iOS sits on low-priority ones (seen in the simulator 12/21)
        code, why = send(c["token"], c["environment"], {"aps": {
            "timestamp": int(now), "event": "update", "content-state": _state(j, "running"),
            "stale-date": int(now) + STALE}}, 10 if moved else 5)
        if code == 200:
            did["updated"] += 1
            _mark(key, sent=now, shown=shown, line=line)
        elif code == 410 or why in native._DEAD:
            did["ended"] += 1
            _mark(key, over=True)           # gone from the phone
        else:
            did["failed"] += 1
            _mark(key, again=now + 60)

    # ---- a card for each running job on each phone that hasn't had one
    for job, j in jobs.items():
        for device, p in phones.items() if j["phase"] == "running" else []:
            key = f"{job}|{j['run']}|{device}"
            if key in cards or now < p.get("again", 0):
                continue
            code, why = send(p["token"], p["environment"], {"aps": {
                "timestamp": int(now), "event": "start", "content-state": _state(j, "running"), "stale-date": int(now) + STALE,
                "attributes-type": "JobAttributes", "attributes": {"job": job, "run": j["run"]}, "input-push-token": 1,
                "alert": {"title": j["title"], "body": f"{j['total'] - j['done']} of {j['total']} left"}}}, 10)
            if code == 200:
                did["started"] += 1
                _edit(lambda s, key=key: s["cards"].setdefault(key, {}).setdefault("started", now))
            elif code == 410 or why in native._DEAD:
                did["failed"] += 1
                _edit(lambda s, d=device, t=p["token"]: s["phones"].pop(d, None) if s["phones"].get(d, {}).get("token") == t else None)
            else:
                did["failed"] += 1
                _edit(lambda s, d=device: s["phones"].get(d, {}).update(again=now + 60))
    return did


def loop(interval: int = 10) -> None:
    import logging
    log = logging.getLogger(__name__)
    while True:
        try:
            did = push_once()
            if any(did.values()):
                log.info("jobs: cards %s", did)
        except Exception:  # noqa: BLE001
            log.exception("jobs: card pass failed")
        time.sleep(interval)


# ---- the app's route (registered by native.py) ----

def route():
    """POST {device, token, environment}: a phone's push-to-start token; with {job, run} too, a card's own.
    DELETE {device}: nothing more to this phone; with {job, run}, that card was swiped away."""
    from flask import jsonify, request
    from procmon import native
    b = request.get_json(silent=True) or {}
    device, job, run = (str(b.get(k) or "") for k in ("device", "job", "run"))
    if not re.fullmatch(r"[A-Za-z0-9-]{8,64}", device) or job and not (re.fullmatch(r"[a-z0-9-]{1,40}", job) and run.isdigit()):
        return jsonify({"error": "device is required"}), 400
    if request.method == "DELETE":
        swiped(device, job, int(run)) if job else forget(device)
        return jsonify({"ok": True})
    token = str(b.get("token") or "")
    if not re.fullmatch(r"[0-9a-fA-F]{2,512}", token):
        return jsonify({"error": "token is required"}), 400
    env = b.get("environment") if b.get("environment") in native.HOSTS else "production"
    card(device, job, int(run), token, env) if job else phone(device, token, env)
    return jsonify({"ok": True, "push": native.push_ready()})


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
