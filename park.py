"""Safe shutdown and restart for this machine's processes.

Asked 12/11: "build a safe reset for a computer ... shut down my MacBook as well as birkbluff ... restart it and have it
pick everything back up where it left off, at least regarding all my processes". Helm's Safe restart / Safe shut down
(helm/safe_power.py) runs this on the computer before it powers off.

  park    Write down which processes are meant to be running (parked.json), then stop each one the way procmon's
          Stop button does: desired_state 'stopped' first, so nothing is taken for a crash and no alert goes out.
          The trading engines (live_only) stop first, so they cancel their orders while everything else is still up.
          --keep-pid N leaves alone the process that is running N (Helm's own relay, which still has to send the
          power command); it is written down all the same, so it comes back after the restart.
  unpark  The power-off didn't happen: start everything that was parked, now.
  status  Where it stands: what was parked, what is running now, and how the last resume went.

resume_at_boot() runs inside procmon as it starts (app.create_app): when parked.json is there, the machine went down
safely, so exactly the processes that were running come back, and the ones that were stopped stay stopped even if
they're set to autostart. The outcome goes to parked.done.json, and parked.json is removed.

    cd <folder holding procmon> && python -m procmon.park park|unpark|status [--keep-pid N] [--reason restart] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
PARKED = HERE / "parked.json"
DONE = HERE / "parked.done.json"
VERSION = 1
STOP_AT_ONCE = 8            # processes stopped side by side (each can take procmon's 10 s grace, then a kill)


def _load_env() -> None:
    """The CLI runs outside procmon's own process, so it reads procmon's .env the way app.py does."""
    try:
        from dotenv import load_dotenv
        load_dotenv(HERE / ".env")
    except ImportError:
        pass


def _now() -> datetime:
    return datetime.utcnow()


def _stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def boot_time() -> float | None:
    try:
        import psutil
        return float(psutil.boot_time())
    except Exception:  # noqa: BLE001
        return None


def _write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, default=str))
    os.replace(tmp, path)


def _read(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _ancestors(pids) -> set[int]:
    """Every process that is one of `pids` or has one of them below it."""
    import psutil
    out: set[int] = set()
    for pid in pids:
        try:
            p = psutil.Process(int(pid))
        except (psutil.Error, ValueError, TypeError):
            continue
        out.add(p.pid)
        try:
            out.update(a.pid for a in p.parents())
        except psutil.Error:
            pass
    return out


class Park:
    """The work, against procmon's database and process manager (given, so the check can use a scratch database)."""

    def __init__(self, get_session=None, Process=None, Project=None, ProcessEvent=None, pm=None, allowed=None,
                 parked: Path = PARKED, done: Path = DONE):
        if get_session is None:
            from procmon.db import get_session
            from procmon.models import Process, Project, ProcessEvent
            from procmon import process_manager as pm
            from procmon import machine
            allowed = lambda p: machine.allowed(bool(p.live_only), p.only_platform)[0]  # noqa: E731
        self.get_session, self.Process, self.Project, self.Event = get_session, Process, Project, ProcessEvent
        self.pm, self.allowed = pm, allowed or (lambda p: True)
        self.parked, self.done = parked, done

    # ---- what is meant to run ----

    def _alive(self, p) -> bool:
        return bool(self.pm.is_actually_running(p.pid, p.process_start_time))

    def _label(self, p) -> str:
        project = p.project.name if getattr(p, "project", None) is not None else ""
        return f"{project} / {p.name}" if project and project != p.name else p.name

    def plan(self, keep_pids=()) -> dict:
        """What park would do, without doing it."""
        keep = _ancestors(keep_pids) if keep_pids else set()
        with self.get_session() as db:
            rows = db.query(self.Process).filter_by(run_mode="perpetual").all()
            procs = []
            for p in rows:
                if p.desired_state != "running" or not self.allowed(p):
                    continue
                procs.append({"id": p.id, "name": self._label(p), "live_only": bool(p.live_only),
                              "alive": self._alive(p), "kept": bool(p.pid and int(p.pid) in keep)})
            stopped = [self._label(p) for p in rows if p.desired_state != "running" and self.allowed(p)]
            busy = [self._label(p) for p in db.query(self.Process).filter_by(run_mode="scheduled").all()
                    if self._alive(p)]
            known = [p.id for p in rows]
        procs.sort(key=lambda x: (not x["live_only"], x["name"].lower()))
        return {"processes": procs, "stopped": sorted(stopped, key=str.lower), "scheduled_running": busy,
                "known": known, "parked": self.parked.exists()}

    # ---- park ----

    def _stop_one(self, pid_id: str, why: str) -> dict:
        with self.get_session() as db:
            p = db.get(self.Process, pid_id)
            if p is None:
                return {"id": pid_id, "ok": True, "gone": True}
            name = self._label(p)
            p.desired_state = "stopped"          # first, so the stop itself is never taken for a crash
            pid, ct = p.pid, p.process_start_time
            db.commit()
        clean = True
        if pid is not None and self.pm.is_actually_running(pid, ct):
            clean = bool(self.pm.stop_process(pid, ct))
        with self.get_session() as db:
            p = db.get(self.Process, pid_id)
            p.last_stopped_at = _now()
            p.awaiting_restart_confirmation = False
            if clean:
                p.pid = None
                p.process_start_time = None
            db.add(self.Event(process_id=pid_id, event_type="stopped",
                              detail=f"{why}: stopped cleanly" if clean else
                              f"{why}: did not confirm stopped -- may still be running"))
        return {"id": pid_id, "name": name, "ok": clean}

    def park(self, keep_pids=(), reason: str = "restart", by: str = "") -> dict:
        if self.parked.exists():
            old = _read(self.parked) or {}
            # parked already (a second press, or a retry after a failed power-off): stop whatever came back since
            plan = self.plan(keep_pids)
            record = old
            record.setdefault("processes", [])
            have = {x["id"] for x in record["processes"]}
            record["processes"] += [x for x in plan["processes"] if x["id"] not in have]
        else:
            plan = self.plan(keep_pids)
            record = {"version": VERSION, "at": _stamp(), "reason": reason, "by": by, "boot": boot_time(),
                      "known": plan["known"], "stopped_before": plan["stopped"], "processes": plan["processes"]}
        _write(self.parked, record)              # before stopping anything: a crash halfway still resumes
        why = f"safe {reason}"
        first = [x for x in plan["processes"] if x["live_only"] and not x["kept"]]
        rest = [x for x in plan["processes"] if not x["live_only"] and not x["kept"]]
        results = []
        for group in (first, rest):
            if not group:
                continue
            with ThreadPoolExecutor(max_workers=STOP_AT_ONCE) as ex:
                results += list(ex.map(lambda x: self._stop_one(x["id"], why), group))
        names = {x["id"]: x["name"] for x in plan["processes"]}
        return {"ok": True, "parked": len(record["processes"]),
                "stopped": [names.get(r["id"], r.get("name")) for r in results if r["ok"]],
                "failed": [names.get(r["id"], r.get("name")) for r in results if not r["ok"]],
                "kept": [x["name"] for x in plan["processes"] if x["kept"]],
                "stopped_before": record.get("stopped_before", []), "at": record["at"]}

    # ---- bring back ----

    def _start_one(self, pid_id: str, why: str) -> dict:
        with self.get_session() as db:
            p = db.get(self.Process, pid_id)
            if p is None:
                return {"id": pid_id, "ok": False, "error": "no longer in procmon"}
            name = self._label(p)
            if not self.allowed(p):
                return {"id": pid_id, "name": name, "ok": True, "skipped": "not meant to run on this machine"}
            if self._alive(p):
                p.desired_state = "running"
                return {"id": pid_id, "name": name, "ok": True, "already": True}
            killed = self.pm.kill_duplicate_processes(p.id, exclude_pid=p.pid)
            if killed:
                db.add(self.Event(process_id=p.id, event_type="stopped",
                                  detail=f"killed {len(killed)} duplicate process(es) already running this command: {killed}"))
            try:
                pid, ct = self.pm.start_process(p.command, p.working_dir, p.env_vars or {}, p.log_path, p.id)
            except Exception as e:  # noqa: BLE001
                db.add(self.Event(process_id=p.id, event_type="restart_failed", detail=f"{why}: {e}"))
                return {"id": pid_id, "name": name, "ok": False, "error": str(e)[:300]}
            p.pid, p.process_start_time = pid, ct
            p.desired_state = "running"
            p.last_started_at = _now()
            p.awaiting_restart_confirmation = False
            p.auto_restart_abandoned = False
            db.add(self.Event(process_id=p.id, event_type="started", detail=f"{why}, pid={pid}"))
            return {"id": pid_id, "name": name, "ok": True, "pid": pid}

    def _bring_back(self, how: str, why: str) -> tuple[dict | None, set]:
        record = _read(self.parked)
        if record is None:
            return None, set()
        results = [self._start_one(x["id"], why) for x in record.get("processes", [])]
        out = {"how": how, "at": _stamp(), "parked_at": record.get("at"), "reason": record.get("reason"),
               "boot_before": record.get("boot"), "boot": boot_time(),
               "started": [r.get("name") for r in results if r["ok"] and not r.get("already") and not r.get("skipped")],
               "already": [r.get("name") for r in results if r.get("already")],
               "skipped": [r.get("name") for r in results if r.get("skipped")],
               "failed": [{"name": r.get("name") or r["id"], "error": r.get("error")} for r in results if not r["ok"]],
               "ids": [x["id"] for x in record.get("processes", [])],
               "stopped_before": record.get("stopped_before", [])}
        _write(self.done, out)
        try:
            self.parked.unlink()
        except OSError:
            pass
        return out, set(record.get("known") or []) | set(out["ids"])

    def unpark(self) -> dict:
        out, _ = self._bring_back("unpark", "safe shutdown called off: started again")
        return {"ok": True, "nothing_parked": out is None, **(out or {})}

    def resume_at_boot(self) -> set:
        """procmon is starting. Ids handled here (autostart leaves them alone); empty when nothing was parked."""
        out, handled = self._bring_back("boot", "back after a safe restart")
        return handled

    # ---- where it stands ----

    def status(self) -> dict:
        record, done = _read(self.parked), _read(self.done)
        ids = [x["id"] for x in (record or {}).get("processes", [])] or (done or {}).get("ids", [])
        running, down = [], []
        with self.get_session() as db:
            for i in ids:
                p = db.get(self.Process, i)
                if p is None:
                    continue
                (running if self._alive(p) else down).append(self._label(p))
        return {"ok": True, "parked": record, "done": done, "running": running, "down": down, "boot": boot_time()}


def resume_at_boot() -> set:
    """For app.create_app. Never stops procmon from starting."""
    try:
        return Park().resume_at_boot()
    except Exception:  # noqa: BLE001
        import logging
        logging.getLogger("procmon.park").exception("resume after a safe restart")
        return set()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="procmon.park")
    ap.add_argument("cmd", choices=["plan", "park", "unpark", "status"])
    ap.add_argument("--keep-pid", type=int, action="append", default=[])
    ap.add_argument("--reason", default="restart")
    ap.add_argument("--by", default="")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    _load_env()
    pk = Park()
    t0 = time.time()
    if a.cmd == "plan":
        out = {"ok": True, **pk.plan(a.keep_pid)}
    elif a.cmd == "park":
        out = pk.park(a.keep_pid, a.reason, a.by)
    elif a.cmd == "unpark":
        out = pk.unpark()
    else:
        out = pk.status()
    out["seconds"] = round(time.time() - t0, 1)
    if a.json:
        print("PARKJSON:" + json.dumps(out, default=str) + ":END")
    else:
        print(json.dumps(out, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
