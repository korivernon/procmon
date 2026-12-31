# ----------------------------------------------------------------------------
# Module     : procmon/standby.py
# Description: A second computer that can take a project over. Asked 12/29: "I should also be able to run hot, cold, or hot, hot for load
#              balancing and disaster recovery", with "Alert me, I tap"; 12/30: "i should be able to choose what server i want".
#
#   Hot/cold: the project runs on its main computer. The hub copies its files, settings and database to the standby every few minutes
#   (move.py's own copying, encrypted, only what changed), where it is set up and kept stopped. When the main one stops answering for
#   DOWN_FOR seconds the owner gets one text and email, and switches with a tap on the project's page. Nothing switches by itself.
#
#   switch     main one reachable: stopped there, the last changes copied, started here, web address pointed here, checked. Goes back
#              by itself if that fails. Not reachable: started from the last copy; what was saved after it stays on the old computer,
#              which is told to stop its own the moment it checks in again (fence), so two never run as the main one.
#   after it   the old main computer becomes the standby. Its earlier files and database are set aside there, not overwritten.
#
#   The hub does the copying, watching and switching, so none of it happens while the hub is off. The hub is never a standby itself: its
#   project folders are where code is edited, and a copy would overwrite that.
#
#   State: ~/.config/procmon/moves/standby/<project>.json. A copy on its way is in moves/spool, encrypted, and removed once it's there.
#     python3.11 -m procmon.standby [PROJECT]            how it stands
#     python3.11 -m procmon.standby PROJECT set COMPUTER MINUTES     asks the running procmon to set it up
#     python3.11 -m procmon.standby COMPUTER update-node             asks it to update procmon on a linked computer
#     python3.11 -m procmon.standby PROJECT hot on|off   both computers at once (hot.py), or one again
# ----------------------------------------------------------------------------

from __future__ import annotations

import logging
import os
import re
import secrets
import shutil
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from flask import jsonify, request

from procmon import move
from procmon.move import Side, Stop

log = logging.getLogger("procmon.standby")
EVERY = (5, 15, 60)                     # minutes between copies
DOWN_FOR = 120                          # seconds without an answer before it's called down
MOST_DB = 2 * 1000 ** 3                 # the whole database travels each time
LATE = 3                                # copies missed before it's said to be behind
_keeping = threading.Lock()


# ---- what's kept ----

def _file(project: str) -> Path:
    return move.DIR / "standby" / (re.sub(r"[^A-Za-z0-9_-]", "_", project) + ".json")


def get(project: str) -> dict:
    return move._read(_file(project))


def _keep(project: str, /, **more) -> dict:
    with _keeping:
        s = {**get(project), **more}
        move._write(_file(project), s)
        return s


def everyone() -> list[dict]:
    at = move.DIR / "standby"
    return [s for p in sorted(at.glob("*.json")) if (s := move._read(p)).get("project")] if at.is_dir() else []


def lane(mid: str) -> dict | None:
    """The standby whose copy this is, in the shape of a move: pieces are only taken and given while one is on its way."""
    s = next((s for s in everyone() if s.get("lane") == mid), None)
    return s and {"status": "running" if s.get("copying") else "idle", "from": s["from"], "to": s["to"], "kept": mid}


class Spool:
    """Pieces between two computers, encrypted, on the hub only until they've arrived."""

    def _at(self, folder: str, name: str) -> Path:
        if not re.fullmatch(r"[a-z0-9-]{6,40}", folder) or not re.fullmatch(r"[a-z]+-\d{3,4}", name):
            raise Stop("bad piece name")
        return move.DIR / "spool" / folder / name

    def put(self, folder: str, name: str, data: bytes) -> None:
        to = self._at(folder, name)
        to.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(to, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)

    def get(self, folder: str, name: str) -> bytes:
        try:
            return self._at(folder, name).read_bytes()
        except FileNotFoundError:
            raise Stop("that piece isn't here") from None

    def clear(self, folder: str) -> None:
        shutil.rmtree(move.DIR / "spool" / folder, ignore_errors=True)


SPOOL = Spool()


def _new_lane() -> str:
    mid = datetime.now().strftime("%m%d%H%M%S-") + secrets.token_hex(3)
    move._write(move._work(mid) / "key.json", {"key": os.urandom(32).hex()})
    return mid


def _code(project: str, source: Side) -> str | None:
    """The commit it runs, so updates count from the right one after a switch."""
    from procmon import send_update
    if not source.hub:
        return move._read(send_update._file(project)).get("commit")
    try:
        with move._db() as db:
            folder = os.path.join(move.machine.root(), move._folder(move._project(db, project)))
        return send_update._git(folder, "rev-parse", "HEAD")
    except (Stop, OSError):
        return None


# ---- setting one up ----

def options(project: str) -> dict:
    """Which computers could be its standby: the ones that are on, except the hub and the one it runs on."""
    from procmon import link
    here, others = move.computers_for(project)
    on = {s["name"] for s in link.statuses() if s["ok"]}
    s = get(project)
    return {"from": here, "computers": [n for n in others if n != move.hub_name() and (n in on or n == s.get("to"))],
            "hub": move.hub_name(), "every": list(EVERY), "stays": project in move.STAY, "standby": public(s) if s else None}


def check(project: str, to: str) -> dict:
    if to == move.hub_name():
        raise Stop(f"{to} is where its code is edited, so a copy there would overwrite your work")
    s = get(project)
    if s and s["to"] == to:
        raise Stop(f"{to} is already its standby")
    p = move.plan(project, to, update=True, keep=False)
    move.ready(Side(p["from"]))
    if p["facts"]["db_bytes"] > MOST_DB:
        p["block"].append(f"its database is {p['facts']['db_bytes'] / 1e9:.1f} GB, too much to copy every few minutes")
    return p


def set_up(project: str, to: str, every: int) -> dict:
    if every not in EVERY:
        raise Stop("pick 5, 15 or 60 minutes")
    old = get(project)
    if old and old["to"] == to:
        return _keep(project, every=every)
    p = check(project, to)
    if p["block"]:
        raise Stop("; ".join(p["block"]))
    if old:
        turn_off(project)
    return _keep(project, project=project, kind="cold", to=to, every=every, lane=_new_lane(), ready=False, set_up_at=time.time(),
                 **{"from": p["from"]}, ports=p["facts"]["ports"], schemas=p["facts"]["schemas"], links=p["links"], ran=p["ran"],
                 host=p["host"], notes=p["notes"])


def _forget(project: str) -> None:
    s = get(project)
    _file(project).unlink(missing_ok=True)
    if s.get("lane"):
        SPOOL.clear(s["lane"])
        shutil.rmtree(move._work(s["lane"]), ignore_errors=True)


def turn_off(project: str) -> dict:
    """Stops copying and throws the copy away on the standby. Where it runs isn't touched."""
    from procmon import send_update
    s = get(project)
    if not s:
        raise Stop(f"{project} has no standby")
    if s.get("fence"):
        raise Stop(f"{s['fence']} still has to be told that {project} moved. Wait until it's back on")
    if not send_update._busy.acquire(timeout=1):
        raise Stop("A copy or an update is being sent right now: try again in a minute")
    try:
        _busy_move()
        left = ""
        if s.get("hot"):
            from procmon import hot
            if s["hot"].get("status") in ("on", "starting", "stopping"):
                raise Stop("It runs on both computers: turn that off first")
            if got := hot.clean(project):
                left = f"Still to clean up in Cloudflare: {got}. "
        try:
            Side(s["to"]).ask("drop", wait=60, mid=s["lane"], project=project)
        except Stop as e:
            left += f"Its copy is still on {s['to']}: {e}"
        _forget(project)
        return {"left": left}
    finally:
        send_update._busy.release()


def _busy_move() -> None:
    if any(m.get("status") == "running" for m in move.all_moves()):
        raise Stop("A project is being moved right now")


def after_move(project: str, now_on: str) -> None:
    """It was moved for good (move.py): a standby it moved onto is used up, another one follows the new computer."""
    s = get(project)
    if not s:
        return
    if s["to"] == now_on or now_on == s["from"]:
        _forget(project)
        return
    try:
        Side(s["to"]).ask("drop", wait=60, mid=s["lane"], project=project)
    except Stop as e:
        log.warning("standby copy of %s on %s: %s", project, s["to"], e)
    SPOOL.clear(s["lane"])
    _keep(project, **{"from": now_on}, lane=_new_lane(), ready=False, whole=False, error=None, copied_at=None, tried_at=None)


# ---- copying ----

def _copy(project: str, final: bool = False) -> None:
    """One copy, main to standby. The caller holds send_update's lock."""
    s = get(project)
    a, b, at = Side(s["from"]), Side(s["to"]), time.time()
    key = move._read(move._work(s["lane"]) / "key.json")["key"]
    stage = "final" if s.get("ready") else "prepare"
    code = _code(project, a)
    common = {"mid": s["lane"], "project": project, "key": key, "stage": stage}
    _keep(project, copying=True, tried_at=at)
    try:
        if stage == "prepare":                  # an earlier try may have left half a copy
            b.ask("drop", wait=60, mid=s["lane"], project=project)
        whole = bool(s.get("whole")) and stage == "final"
        got = a.ask("pack", wait=3600, schemas=s["schemas"], whole=whole, unless_same=not final, **common)
        if not got.get("same"):
            _keep(project, whole=True)          # until it's in place there
            b.ask("unpack", wait=3600, pieces=got["pieces"], origin=a.name, links=s["links"], **common)
        size = s.get("size") if got.get("same") else got["bytes"]
        _keep(project, ready=True, whole=False, copied_at=at, code=code, error=None, size=size)
    except Exception as e:  # noqa: BLE001
        why = str(e) if isinstance(e, Stop) else type(e).__name__
        if not isinstance(e, Stop):
            log.exception("standby copy of %s", project)
        _keep(project, error=why)
        raise Stop(why) from None
    finally:
        _keep(project, copying=False)
        SPOOL.clear(s["lane"])


def copy_now(project: str) -> None:
    from procmon import send_update
    if not send_update._busy.acquire(timeout=1):
        raise Stop("A copy or an update is being sent right now")
    try:
        _busy_move()
        if get(project):
            _copy(project)
    finally:
        send_update._busy.release()


def new_code(project: str) -> None:
    """An update went to the main one (send_update.py): the copy gets it right away."""
    if get(project):
        _keep(project, tried_at=0)


def asked() -> None:
    """What was asked for on the command line: files only this user can write."""
    at = move.DIR / "asked-standby"
    for f in sorted(at.glob("*.json")) if at.is_dir() else []:
        got = move._read(f)
        f.unlink()
        try:
            if "node" in got:                           # what its Update button does, when it isn't this version yet
                from procmon import link
                if got["node"] not in link.linked_names():
                    raise Stop(f"{got['node']} isn't a linked computer")
                move.ready(Side(got["node"]))
                said = f"procmon on {got['node']} is this version"
            elif "hot" in got:
                from procmon import hot
                (hot.turn_on if got["hot"] else hot.turn_off)(got["project"])
                said = f"hot/hot is being turned {'on' if got['hot'] else 'off'}"
            else:
                set_up(got["project"], got["to"], got["every"])
                said = f"{got['to']} is set as the standby"
        except (Stop, KeyError) as e:
            said = f"not set up: {e}"
        log.info("asked for %s: %s", got.get("project") or got.get("node"), said)
        move._write(move.DIR / "asked-standby" / "last.txt", {"project": got.get("project") or got.get("node"), "said": said, "at": time.time()})


def copies() -> None:
    """The ones that are due, one after the other."""
    from procmon import link
    asked()
    on = {s["name"] for s in link.statuses() if s["ok"]} | {move.hub_name()}
    for s in everyone():
        wait = s["every"] * 60 if s.get("ready") and not s.get("error") else 60 if not s.get("error") else 300
        if s.get("fence") or s.get("down_since") or s["from"] not in on or s["to"] not in on or time.time() - (s.get("tried_at") or 0) < wait:
            continue
        try:
            copy_now(s["project"])
        except Stop as e:
            log.info("standby copy of %s: %s", s["project"], e)


# ---- is the main one up ----

def _online() -> bool:
    """Whether this computer itself has internet: if not, nothing can be said about the others."""
    return move._http("https://www.cloudflare.com/cdn-cgi/trace") is not None


def down(s: dict) -> str | None:
    """Why it counts as down right now, '' when it's fine, None when that can't be told."""
    from procmon import link
    from procmon.models import Project
    if s["from"] == move.hub_name():
        from procmon import app as A
        with move._db() as db:
            p = db.query(Project).filter_by(name=s["project"]).one_or_none()
            procs = [{"name": r.name, "desired_state": r.desired_state, "status": A._process_status(r)} for r in p.processes] if p else []
        there = True
    else:
        n = next((n for n in link.statuses() if n["name"] == s["from"]), None)
        there = bool(n and n["ok"])
        procs = [r for q in (n or {}).get("projects", []) if q["name"] == s["project"] for r in q["processes"]]
    mine = [r for r in procs if r["name"] in s.get("ran", [])]
    if there and mine and all(r.get("desired_state") == "stopped" for r in mine):
        return None                             # the owner stopped it
    if s.get("host"):
        code = move._http(f"https://{s['host']}/")
        if code and code < 500:
            return ""
        if not _online():
            return None
        return f"{s['host']} {'answers with an error' if code else 'does not answer'}" + ("" if there else f", and {s['from']} isn't checking in")
    if not there:
        return f"{s['from']} isn't checking in" if _online() else None
    bad = [r["name"] for r in mine if r["status"] == "red"]
    return f"{', '.join(bad)} stopped on {s['from']}" if bad else ""


def _tell(subject: str, text: str) -> None:
    from procmon import emailer, photon_client
    phone = os.environ.get("PROCMON_NOTIFY_PHONE", "")
    if phone and photon_client.PHOTON_SHARED_SECRET:
        try:
            photon_client.send_imessage(phone, text)
        except Exception as e:  # noqa: BLE001
            log.warning("standby text: %s", type(e).__name__)
    if emailer.PROCMON_NOTIFY_EMAIL:
        try:
            emailer.send_email(emailer.PROCMON_NOTIFY_EMAIL, "procmon: " + subject, text)
        except Exception as e:  # noqa: BLE001
            log.warning("standby email: %s", type(e).__name__)


def _clock(t: float | None) -> str:
    return datetime.fromtimestamp(t).strftime("%a %I:%M %p").replace(" 0", " ") if t else "never"


def _page(project: str) -> str:
    from procmon import app as A
    with move._db() as db:
        return f"{A.PROCMON_BASE_URL}/projects/{move._project(db, project).id}"


def look() -> None:
    """Every few seconds: which ones are down, and telling an old main computer that comes back to stop."""
    from procmon import hot, link, send_update
    on = {s["name"] for s in link.statuses() if s["ok"]}
    try:
        hot.look(on | {move.hub_name()})
    except Stop as e:
        log.info("hot/hot: %s", e)
    for s in everyone():
        name = s["project"]
        if s.get("fence"):
            if s["fence"] in on:
                try:
                    Side(s["fence"]).ask("park", wait=60, project=name, to=s["from"])
                    _keep(name, fence=None)
                except Stop as e:
                    log.warning("%s on %s: %s", name, s["fence"], e)
            continue
        if any(m.get("status") == "running" and m.get("project") == name for m in move.all_moves()) \
                or (send_update._busy.locked() and not s.get("down_since") and not s.get("copying")):
            continue                            # being moved or updated: a short stop is part of that
        why, now = down(s), time.time()
        if why is None:
            continue
        if not why:
            if s.get("told"):
                _tell(f"{name} is back", f"{name} answers again on {s['from']}. Nothing was switched.")
            if s.get("down_since"):
                _keep(name, down_since=None, down_why=None, told=False)
            continue
        since = s.get("down_since") or now
        _keep(name, down_since=since, down_why=why)
        if now - since >= DOWN_FOR and not s.get("told"):
            _keep(name, told=True)
            can = f"{s['to']} has a copy from {_clock(s['copied_at'])}. To switch to it, open {_page(name)}" if s.get("ready") else \
                f"{s['to']} has no full copy of it yet, so it can't be switched"
            _tell(f"{name} is down on {s['from']}", f"{name} is down: {why} (since {_clock(since)}). {can}")


# ---- switching ----

class Switch(move.Move):
    """The standby takes over. A move whose copying is already done."""

    def run(self) -> None:
        from procmon import hot, send_update
        s = self.s
        a, b = Side(s["from"]), Side(s["to"])
        try:
            self.step(f"Checking {b.name}")
            b.ask("ping", wait=40)
            sb = get(s["project"])
            self.save(ports=sb["ports"], ran=sb["ran"], host=sb.get("host"), copied_at=sb["copied_at"], was_down=bool(sb.get("down_since")))
            if s["host"]:
                t = move.tunnels()
                rule = next((r for r in t.rules() if r["host"] == s["host"]), None)
                to = t.of(b.name, b.hub)
                if not rule or not to or not to["ok"]:
                    raise Stop(f"{b.name}'s Cloudflare tunnel isn't working, so {s['host']} couldn't reach it")
                self.save(service=rule["service"], tunnel=to, also=move.also(t.rules(), rule))
            try:
                a.ask("ping", wait=25)
                dead = False
            except Stop:
                dead = True
            code = _code(s["project"], a)
            if not dead:
                self.save(phase="switch", down_at=time.time())
                self.step(f"Stopping it on {a.name}")
                self.save(ran=sorted({*a.ask("park", wait=120, project=s["project"], to=b.name)["ran"], *s["ran"]}))
                self.step("Copying the last changes")
                try:
                    with send_update._busy:
                        _copy(s["project"], final=True)
                except Stop as e:
                    if not s["was_down"]:
                        raise
                    code = sb.get("code")
                    self.step(f"The last changes couldn't be copied ({e}), so it uses the copy from {_clock(sb['copied_at'])}")
            else:
                code = sb.get("code")
                self.save(phase="switch", down_at=sb.get("down_since") or time.time(), dead=True)
                self.step(f"{a.name} isn't answering, so it uses the copy from {_clock(sb['copied_at'])}")
                _keep(s["project"], fence=a.name)
            if (sb.get("hot") or {}).get("tunnel"):
                b.ask("hot_off", wait=60, project=s["project"])
            self.step(f"Starting it on {b.name}")
            self.save(phase="live")
            b.ask("live", wait=move.START_WAIT + 60, project=s["project"], start=s["ran"], ports=s["ports"])
            late = ""
            if s["host"]:
                self.step(f"Pointing {s['host']} at {b.name}")
                self.save(phase="address")
                self._point(t, s["tunnel"])
                try:
                    self._answers()
                except Stop as e:
                    if not dead:
                        raise
                    late = str(e)               # there's nothing to go back to
            move.lives(s["project"], b.name)
            if a.hub:
                send_update.moved(s["project"], False, sb["copied_at"], True)
            if code:
                send_update._keep(s["project"], commit=code, failed=None)
            if (sb.get("hot") or {}).get("tunnel"):
                self.step("Closing the connection the two shared")
                hot.clean(s["project"])
            self._turn(a, b, dead)
            self.save(status="failed" if late else "done", error=late or None, phase=None, finished=time.time(), downtime=round(time.time() - s["down_at"]))
            self.step(f"It runs on {b.name}, but {late}" if late else f"Done. It runs on {b.name} now." + (
                f" Anything saved on {a.name} after {_clock(sb['copied_at'])} is still there, not here." if dead else ""))
        except Exception as e:  # noqa: BLE001
            why = str(e) if isinstance(e, Stop) else type(e).__name__
            if not isinstance(e, Stop):
                log.exception("switch %s", s["id"])
            self.back(why)

    def _turn(self, a: Side, b: Side, dead: bool) -> None:
        """The old main computer is the standby from here on."""
        name = self.s["project"]
        old = get(name)
        if a.hub:
            _forget(name)
            return
        SPOOL.clear(old["lane"])
        links = {}                              # its settings already carry web addresses
        _keep(name, **{"from": b.name, "to": a.name}, lane=_new_lane(), ready=False, whole=False, copied_at=None, tried_at=None, error=None,
              links=links, hot={}, down_since=None, down_why=None, told=False, fence=a.name if dead else None)

    def back(self, why: str) -> None:
        s = self.s
        shared = bool(s.get("phase") and (get(s["project"]).get("hot") or {}).get("tunnel"))
        if get(s["project"]):
            _keep(s["project"], whole=True)     # it may have run there for a moment
        if not s.get("dead"):
            super().back(why)
            if shared:
                self._unshare()
            return
        trouble = []
        try:
            Side(s["to"]).ask("park", wait=180, project=s["project"], to=s["from"])
        except Stop as e:
            trouble.append(str(e))
        _keep(s["project"], fence=None)
        if shared:
            self._unshare()
        self.save(status="failed", error=why, phase=None, finished=time.time())
        self.step("; ".join([f"Not switched: {why}", *trouble]) + f". {s['from']} isn't answering either, so it's still down.")


    def _unshare(self) -> None:
        from procmon import hot
        hot.clean(self.s["project"])
        self.step("Hot/hot is off. Turn it on again when both work.")


def switch(project: str) -> dict:
    from procmon import send_update
    with move._lock:
        s = get(project)
        if not s:
            raise Stop(f"{project} has no standby")
        if not s.get("ready"):
            raise Stop(f"{s['to']} has no full copy of it yet")
        _busy_move()
        if send_update._busy.locked():
            raise Stop("A copy or an update is being sent right now: try again in a minute")
        m = Switch({"id": datetime.now().strftime("%m%d%H%M%S-") + secrets.token_hex(3), "kind": "switch", "project": project, "from": s["from"],
                    "to": s["to"], "status": "running", "phase": None, "steps": [], "started": time.time(), "notes": []})
        m.save()
    threading.Thread(target=m.run, daemon=True, name="switch").start()
    return m.s


# ---- running, and the pages ----

def public(s: dict) -> dict:
    out = {k: s.get(k) for k in ("project", "kind", "from", "to", "every", "ready", "copying", "copied_at", "error", "size", "down_since", "down_why", "fence")}
    from procmon import hot
    out["hot"] = hot.public(s.get("hot") or {})
    out["behind"] = bool(s.get("ready") and time.time() - (s.get("copied_at") or 0) > LATE * s["every"] * 60)
    return out


def start() -> None:
    for s in everyone():
        if s.get("copying"):                    # cut off by a restart: the next one sends everything
            _keep(s["project"], copying=False, whole=True)
            SPOOL.clear(s["lane"])

    def loop(fn, wait):
        while True:
            try:
                fn()
            except Exception:  # noqa: BLE001
                log.exception("standby")
            time.sleep(wait)
    threading.Thread(target=loop, args=(copies, 15), daemon=True, name="standby-copies").start()
    threading.Thread(target=loop, args=(look, 15), daemon=True, name="standby-look").start()


def routes(bp, guard, answer) -> None:
    body = lambda: request.get_json(silent=True) or {}  # noqa: E731

    def standby_show(project):
        return answer(lambda: options(project))

    def standby_check(project):
        def go():
            p = check(project, str(body().get("to")))
            return {**{k: p[k] for k in ("from", "to", "block", "notes", "host")}, "files": p["facts"]["files"], "bytes": p["facts"]["bytes"],
                    "db_bytes": p["facts"]["db_bytes"], "schemas": p["facts"]["schemas"]}
        return answer(go)

    def standby_set(project):
        return answer(lambda: {"standby": public(set_up(project, str(body().get("to")), int(body().get("every") or 15)))})

    def standby_off(project):
        return answer(lambda: turn_off(project))

    def standby_copy(project):
        def go():
            if not get(project):
                raise Stop(f"{project} has no standby")
            _keep(project, tried_at=0, error=None)
            return {}
        return answer(go)

    def standby_switch(project):
        return answer(lambda: {"move": move._public(switch(project))})

    def standby_hot(project):
        def go():
            from procmon import hot
            want = body().get("on")
            if want is None:
                p = hot.check(project)
                return {k: p[k] for k in ("from", "to", "block", "notes")}
            return (hot.turn_on(project) or {}) if want is True else hot.turn_off(project)
        return answer(go)

    for rule, fn, method in (("/hot", standby_hot, "POST"), ("", standby_show, "GET"), ("/check", standby_check, "POST"), ("/set", standby_set, "POST"), ("/off", standby_off, "POST"),
                             ("/copy", standby_copy, "POST"), ("/switch", standby_switch, "POST")):
        bp.add_url_rule("/api/standby/<project>" + rule, fn.__name__, guard(fn), methods=[method])


def main(argv: list[str]) -> int:
    if len(argv) == 4 and argv[1] == "set" and argv[3].isdigit():
        move._write(move.DIR / "asked-standby" / f"{time.time():.3f}.json", {"project": argv[0], "to": argv[2], "every": int(argv[3])})
        print("asked")
        return 0
    if len(argv) == 2 and argv[1] == "update-node":
        move._write(move.DIR / "asked-standby" / f"{time.time():.3f}.json", {"node": argv[0]})
        print("asked")
        return 0
    if len(argv) == 3 and argv[1] == "hot" and argv[2] in ("on", "off"):
        move._write(move.DIR / "asked-standby" / f"{time.time():.3f}.json", {"project": argv[0], "hot": argv[2] == "on"})
        print("asked")
        return 0
    for s in everyone():
        if not argv or s["project"] == argv[0]:
            print(f"{s['project']}: runs on {s['from']}, standby {s['to']}, every {s['every']} min, last copy {_clock(s.get('copied_at'))}"
                  + (f", {s['size'] / 1e6:.1f} MB sent" if s.get("size") else "") + (f", down since {_clock(s['down_since'])}" if s.get("down_since") else "")
                  + (f"  ! {s['error']}" if s.get("error") else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
