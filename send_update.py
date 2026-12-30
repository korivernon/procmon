# ----------------------------------------------------------------------------
# Module     : procmon/send_update.py
# Description: New code for a project that was moved to another computer (move.py). Asked 12/29: "how's updated code handled when there
#              is a move over? ... where do the updates take place? ... How is this reconciliation handled?"
#
#   Code goes one way: from the project's git folder on the hub (the MacBook), where it's edited, to the computer it runs on. Only
#   commits are sent, and only the files they change. Data, settings (.env) and files the app writes never come along.
#   A file is replaced only if the other computer still has the version it was last sent; if somebody changed it there, nothing is sent
#   and the files are named. After the files: packages if requirements.txt changed, a restart, and a check that it answers. If it
#   doesn't, the previous files go back and it's restarted with those. (A change the new code made to its database stays.)
#
#   auto: sent by itself after each commit on the branch it was switched on for. A commit that failed isn't tried again until the next.
#
#     python3.11 -m procmon.send_update PROJECT              what's waiting to be sent
#     python3.11 -m procmon.send_update PROJECT send         asks the running procmon to send it
#     python3.11 -m procmon.send_update PROJECT auto on|off
# ----------------------------------------------------------------------------

from __future__ import annotations

import base64
import hashlib
import io
import logging
import os
import re
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

from flask import jsonify, request

from procmon import machine, move
from procmon.move import Stop

log = logging.getLogger("procmon.send")
MOST = 15 * 1024 * 1024
NONE = "0" * 40
_busy = threading.Lock()


# ============================================================================ on the computer it runs on

def _blob(path: Path) -> str | None:
    """The file's git id, so both sides compare the same thing."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _safe(folder: str, rel: str) -> Path:
    parts = rel.split("/")
    to = os.path.realpath(os.path.join(folder, *parts))
    if not to.startswith(os.path.realpath(folder) + os.sep) or parts[-1].startswith(".env") and parts[-1] != ".env.example" \
            or any(p in move.SKIP - {".claude"} or p in ("", "..") for p in parts):
        raise Stop(f"{rel} can't be sent")
    return Path(to)


def _put(path: Path, data: bytes | None, run: bool | None = None) -> None:
    if data is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".procmon-new")
    tmp.write_bytes(data)
    if os.name != "nt":
        tmp.chmod(0o755 if run else 0o644 if run is not None or not path.exists() else path.stat().st_mode & 0o777)
    os.replace(tmp, path)


def op_code(project: str, files: dict, data: str, **_) -> dict:
    """files: path -> [the version it should have here, the new one, runnable]; a missing file is None."""
    from procmon import app as A
    with move._db() as db:
        p = move._project(db, project)
        if any(r.moved_to for r in p.processes):
            raise Stop(f"{project} doesn't run on {machine.name()}")
        folder = os.path.join(machine.root(), move._folder(p))
        running = [(r.id, r.name) for r in p.processes if r.run_mode != "scheduled" and A._is_alive(r)]
        ports = move._ports(p.processes)
    todo, changed = [], []
    for rel, (old, new, run) in files.items():
        path = _safe(folder, rel)
        now = _blob(path)
        if now == new:
            continue
        if now != old:
            changed.append(rel)
        todo.append((rel, path, new, run))
    if changed:
        return {"changed_there": sorted(changed)}
    if not todo:
        return {"files": 0, "restarted": False}
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(data))) as z:
        fresh = {rel: z.read(rel) if new else None for rel, _, new, _ in todo}
    for rel, _, new, _ in todo:
        if new and hashlib.sha1(b"blob %d\0" % len(fresh[rel]) + fresh[rel]).hexdigest() != new:
            raise Stop(f"{rel} arrived damaged, so nothing was changed")
    before = {rel: path.read_bytes() if path.exists() else None for rel, path, _, _ in todo}
    packages = "requirements.txt" in fresh and fresh["requirements.txt"] is not None

    def restart():
        for pid, name in running:
            got = move._act(pid, "restart")
            if not got.get("ok"):
                raise Stop(f"{name} didn't start: {got.get('error')}")
        if running:
            move._answers(project, [n for _, n in running], ports)

    def install():
        py = move._venv(folder)
        if py:
            move._run([py, "-m", "pip", "install", "-q", "--disable-pip-version-check", "-r", os.path.join(folder, "requirements.txt")],
                      "Installing its packages", cwd=folder, timeout=1500)
    try:
        for rel, path, _, run in todo:
            _put(path, fresh[rel], bool(run))
        if packages:
            install()
        restart()
    except Exception as e:  # noqa: BLE001
        why = str(e) if isinstance(e, Stop) else type(e).__name__
        try:
            for rel, path, _, _ in todo:
                _put(path, before[rel])
            if packages and before["requirements.txt"] is not None:
                install()
            restart()
        except Exception as e2:  # noqa: BLE001
            raise Stop(f"{why}. Putting the previous version back didn't work either: {e2 if isinstance(e2, Stop) else type(e2).__name__}") from None
        raise Stop(f"{why}. The previous version is back and running.") from None
    return {"files": len(todo), "restarted": bool(running)}


# ============================================================================ on the hub

def _file(project: str) -> Path:
    return move.DIR / "code" / (re.sub(r"[^A-Za-z0-9_-]", "_", project) + ".json")


def _keep(project: str, **more) -> dict:
    s = {**move._read(_file(project)), "project": project, **more}
    move._write(_file(project), s)
    return s


def _git(folder: str, *args, raw=False):
    r = subprocess.run(["git", "-C", folder, *args], capture_output=True, timeout=60)
    if r.returncode:
        raise Stop(f"git: {r.stderr.decode(errors='replace').strip()[:200]}")
    return r.stdout if raw else r.stdout.decode(errors="replace").strip()


def _home(project: str) -> tuple[str, str]:
    """(its folder here, the computer it was moved to)."""
    with move._db() as db:
        p = move._project(db, project)
        at = next((r.moved_to for r in p.processes if r.moved_to), None)
        folder = os.path.join(machine.root(), move._folder(p))
    if not at:
        raise Stop(f"{project} runs right here, so its code is already the one you edit")
    try:
        top = _git(folder, "rev-parse", "--show-toplevel")
    except (Stop, OSError):
        top = ""
    if os.path.realpath(top or "/") != os.path.realpath(folder):
        raise Stop("its folder isn't a git repository of its own, so there are no commits to send")
    return folder, at


def _base(project: str, folder: str) -> str:
    """The commit the other computer has: the last one sent, or what was committed when it moved."""
    got = move._read(_file(project)).get("commit")
    if got:
        return got
    m = next((m for m in move.all_moves() if m.get("project") == project and m.get("status") == "done"), None)
    got = m and _git(folder, "rev-list", "-1", f"--before={int(m['started'])}", "HEAD")
    if not got:
        raise Stop("which version the other computer has isn't known")
    return got


def moved(project: str, to_hub: bool, started: float, from_hub: bool = True) -> None:
    """After a move: what's sent from now on counts from what was committed then. Between two other computers it has what it had."""
    if not to_hub and not from_hub:
        return
    _keep(project, commit=None, last=None, failed=None)
    if not to_hub:
        try:
            folder, _ = _home(project)
            _keep(project, commit=_git(folder, "rev-list", "-1", f"--before={int(started)}", "HEAD") or None)
        except Stop:
            pass


def status(project: str) -> dict:
    folder, at = _home(project)
    s = move._read(_file(project))
    base, head = _base(project, folder), _git(folder, "rev-parse", "HEAD")
    waiting = [dict(zip(("commit", "text"), x.split("\t", 1))) for x in _git(folder, "log", "--format=%h\t%s", f"{base}..{head}").splitlines()]
    dirty = [x[3:] for x in _git(folder, "status", "--porcelain", raw=True).decode(errors="replace").splitlines()]
    return {"project": project, "to": at, "has": base[:7], "head": head[:7], "same": base == head, "waiting": waiting, "uncommitted": len(dirty),
            "branch": _git(folder, "branch", "--show-current"), "auto": bool(s.get("auto")), "auto_branch": s.get("auto_branch"), "last": s.get("last"),
            "sending": bool((s.get("last") or {}).get("status") == "sending"), "failed": s.get("failed") == head}


def unsent(project: str) -> str:
    """Why bringing it home now would leave edits here behind, or ''."""
    try:
        s = status(project)
    except Stop:
        return ""
    if not s["same"]:
        return "there are commits here that weren't sent to it yet: send the update first"
    return "its folder here has edits that aren't committed: commit and send them first" if s["uncommitted"] else ""


def send(project: str) -> dict:
    if not _busy.acquire(blocking=False):
        raise Stop("Another update is being sent right now")
    try:
        if any(m.get("status") == "running" for m in move.all_moves()):
            raise Stop("A project is being moved right now")
        folder, at = _home(project)
        base, head = _base(project, folder), _git(folder, "rev-parse", "HEAD")
        side = move.Side(at)
        side.ask("ping", wait=45)               # not there: nothing is noted, and auto tries again
        if base == head:
            return _keep(project, last={"at": time.time(), "status": "done", "commit": head[:7], "text": "Nothing new to send"})["last"]
        _keep(project, last={"at": time.time(), "status": "sending", "commit": head[:7], "text": f"Sending {head[:7]} to {at}"})
        try:
            files, parts = {}, _git(folder, "diff", "--raw", "-z", "--no-renames", "--abbrev=40", base, head, raw=True).decode().split("\0")
            for info, rel in zip(parts[::2], parts[1::2]):
                old_mode, new_mode, old, new, _ = info.lstrip(":").split(" ")
                if new_mode in ("120000", "160000"):
                    raise Stop(f"{rel} is a link, which can't be sent")
                files[rel] = [None if old == NONE else old, None if new == NONE else new, new_mode == "100755"]
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                for rel, (_, new, _) in files.items():
                    if new:
                        z.writestr(rel, _git(folder, "cat-file", "blob", new, raw=True))
            if buf.tell() > MOST:
                raise Stop(f"it's {buf.tell() / 1e6:.0f} MB of changes, more than the 15 MB an update can carry")
            args = {"project": project, "files": files, "data": base64.b64encode(buf.getvalue()).decode()}
            try:
                got = side.ask("code", wait=1900, **args)
            except Stop as e:
                if "unknown op" not in str(e):
                    raise
                move.ready(side)                # its procmon is from before this existed
                got = side.ask("code", wait=1900, **args)
            if got.get("changed_there"):
                raise Stop(f"nothing was sent, because these files were changed on {at}: {', '.join(got['changed_there'][:8])}")
        except Exception as e:  # noqa: BLE001
            why = str(e) if isinstance(e, Stop) else type(e).__name__
            if not isinstance(e, Stop):
                log.exception("send %s", project)
            _keep(project, failed=head, last={"at": time.time(), "status": "failed", "commit": head[:7], "text": why})
            raise Stop(why) from None
        n = got["files"]
        from procmon import standby
        standby.new_code(project)
        return _keep(project, commit=head, failed=None, last={
            "at": time.time(), "status": "done", "commit": head[:7],
            "text": f"{n} file{'' if n == 1 else 's'} sent to {at}" + (", restarted and answering" if got["restarted"] else "")})["last"]
    finally:
        _busy.release()


def set_auto(project: str, on: bool) -> None:
    folder, _ = _home(project)
    branch = _git(folder, "branch", "--show-current")
    if on and not branch:
        raise Stop("its folder here isn't on a branch right now")
    _keep(project, auto=on, auto_branch=branch if on else None)


def _tell(project: str, why: str) -> None:
    from procmon import emailer
    to = os.environ.get("PROCMON_NOTIFY_EMAIL")
    if to:
        try:
            emailer.send_email(to, f"procmon: the update to {project} didn't go out", f"{project}: {why}\n\nIt's tried again with your next commit, "
                               "or with Send update on its page in procmon.")
        except Exception:  # noqa: BLE001
            log.exception("couldn't email about %s", project)


def tick() -> None:
    """What's asked for on the command line, then the projects that send by themselves."""
    asked = move.DIR / "asked-code"
    for f in sorted(asked.glob("*.json")) if asked.is_dir() else []:
        got = move._read(f)
        f.unlink()
        try:
            set_auto(got["project"], got["auto"]) if "auto" in got else send(got["project"])
        except (Stop, KeyError) as e:
            log.warning("update asked for %s: %s", got.get("project"), e)
    for f in sorted((move.DIR / "code").glob("*.json")):
        s = move._read(f)
        if not s.get("auto"):
            continue
        try:
            now = status(s["project"])
            if now["same"] or now["failed"] or now["branch"] != s.get("auto_branch"):
                continue
            send(s["project"])
        except Stop as e:
            if move._read(f).get("failed") not in (None, s.get("failed")):
                _tell(s["project"], str(e))


def watch() -> None:
    for f in (move.DIR / "code").glob("*.json"):
        s = move._read(f)
        if (s.get("last") or {}).get("status") == "sending":            # procmon restarted meanwhile: sending again is safe
            _keep(s["project"], last={**s["last"], "status": "failed", "text": "procmon restarted while it was being sent"})
    while True:
        try:
            tick()
        except Exception:  # noqa: BLE001
            log.exception("updates")
        time.sleep(10)


def routes(app, guard) -> None:
    def answer(fn):
        try:
            return jsonify({"ok": True, **fn()})
        except Stop as e:
            return jsonify({"ok": False, "error": str(e)}), 409

    def code_status(project):
        return answer(lambda: status(project))

    def code_send(project):
        def go():
            status(project)
            _keep(project, last={"at": time.time(), "status": "sending", "commit": "", "text": "Starting"})

            def run():
                try:
                    send(project)
                except Stop as e:
                    _keep(project, last={"at": time.time(), "status": "failed", "commit": "", "text": str(e)})
            threading.Thread(target=run, daemon=True, name="send-update").start()
            return {}
        return answer(go)

    def code_auto(project):
        def go():
            set_auto(project, bool((request.get_json(silent=True) or {}).get("on")))
            return status(project)
        return answer(go)
    for rule, fn, method in (("/api/code/<project>", code_status, "GET"), ("/api/code/<project>/send", code_send, "POST"),
                             ("/api/code/<project>/auto", code_auto, "POST")):
        app.add_url_rule(rule, fn.__name__, guard(fn), methods=[method])


def main(argv: list[str]) -> int:
    if not argv or argv[1:] not in ([], ["send"], ["auto", "on"], ["auto", "off"]):
        print("python3.11 -m procmon.send_update PROJECT [send | auto on | auto off]")
        return 2
    project = argv[0]
    try:
        if len(argv) > 1:
            move._write(move.DIR / "asked-code" / f"{time.time():.3f}.json", {"project": project, **({"auto": argv[2] == "on"} if len(argv) == 3 else {})})
            print("asked")
            return 0
        s = status(project)
    except Stop as e:
        print(e)
        return 1
    print(f"{project} on {s['to']} has {s['has']}; here is {s['head']}. Automatic: {'on, ' + s['auto_branch'] if s['auto'] else 'off'}. "
          f"Uncommitted here: {s['uncommitted']}")
    for w in s["waiting"]:
        print("  waiting:", w["commit"], w["text"][:100])
    if s["last"]:
        print("  last:", time.strftime("%H:%M:%S", time.localtime(s["last"]["at"])), s["last"]["status"], s["last"]["commit"], s["last"]["text"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
