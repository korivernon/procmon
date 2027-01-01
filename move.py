#!/usr/bin/python3
# ----------------------------------------------------------------------------
# Module     : procmon/move.py
# Description: Moves a project from one of the owner's computers to another. Asked 12/29: "i want you to make my projects so that i
#              can run them on any machines that i have connected to helm ... for example, i should be able to move a project over
#              from macbookpro to verserver ... seamlessly have it leverage harbor, helm to move it over".
#
#   The hub (the MacBook) runs a move as a list of steps (Move.run). The work on each side is an "op" (OPS) that runs on that
#   computer: here directly, on a linked one as a link command ("move": begin, then poll, since installing can take minutes).
#
#     check      both sides: can it run there, is there room, is its port and its database schema free
#     prepare    files, settings and database copied, python set up there. The app keeps running where it is.
#     switch     stopped here, what changed since is copied, started there, its web address pointed there, and checked.
#                Only this part is downtime. If anything in it fails, everything goes back and it starts here again.
#
#   The old copy is stopped and marked moved_to, never deleted; procmon refuses to start it there, so two copies can't run.
#   Moving back is the same move the other way; what is there gets set aside (<project>.before-<move>), not overwritten.
#
#   Files travel as encrypted pieces (AES-GCM, a key per move) kept in Harbor, Drive › Moves (harbor/moves.py). A linked computer
#   reaches them through this hub with its own link token, only while it is part of that move. Harbor never has the key; it is in
#   ~/.config/procmon/moves on the hub and on the other computer, so either can open the kept copy.
#
#     python3.11 -m procmon.move start PROJECT MACHINE     asks the running procmon to do it (a file only this user can write)
#     python3.11 -m procmon.move show
# ----------------------------------------------------------------------------

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path

import psutil
from flask import Blueprint, Response, jsonify, request

from procmon import machine

log = logging.getLogger("procmon.move")
bp = Blueprint("move", __name__)

DIR = Path(os.path.expanduser(os.environ.get("PROCMON_MOVE_DIR") or "~/.config/procmon/moves"))
PIECE = 48 * 1024 * 1024
SKIP = {".venv", "venv", ".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".claude", ".DS_Store", "node_modules"}
STAY = {"procmon", "helm", "harbor", "ahia-id"}        # what a move itself needs, or what everything signs in with
START_WAIT = 90
_app = None
_routes: list = []
_lock = threading.Lock()


class Stop(Exception):
    """Why a move can't go on, in words for the owner."""


# ============================================================================ on either computer

TRIES = 20 if os.name == "nt" else 1                    # a second in all


def _patient(do):
    """Windows won't replace a file another program is just reading, nor open one that is just being replaced ("Access is denied"). It's
    over in a moment. On 1/1/2027 at 2:17 the first refusal ended the program behind Top Gun's site, and the site was down until 5:47."""
    for left in range(TRIES - 1, -1, -1):
        try:
            return do()
        except PermissionError:
            if not left:
                raise
            time.sleep(0.05)


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        path.parent.chmod(0o700)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1)
    _patient(lambda: os.replace(tmp, path))


def _read(path: Path) -> dict:
    try:
        return json.loads(_patient(path.read_text))
    except (OSError, ValueError):
        return {}


def _work(mid: str) -> Path:
    if not re.fullmatch(r"[a-z0-9-]{6,40}", mid):
        raise Stop("bad move id")
    return DIR / mid


def _db():
    from procmon.db import get_session
    return get_session()


def _db_url() -> str:
    from procmon import db
    return re.sub(r"^postgresql\+\w+://", "postgresql://", db.DATABASE_URL)


def _sql(statement: str, **kw) -> list:
    from sqlalchemy import text
    with _db() as s:
        r = s.execute(text(statement), kw)
        return list(r) if r.returns_rows else []


def _schemas() -> set[str]:
    return {r[0] for r in _sql("SELECT nspname FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname NOT IN "
                               "('information_schema','public','procmon')")}


def _pg(tool: str) -> tuple[str, dict]:
    """(path, environment) of pg_dump or psql, version 16 or newer first: procmon's own copy, Postgres.app, then the PATH."""
    exe = tool + (".exe" if os.name == "nt" else "")
    node = Path(os.environ.get("LOCALAPPDATA", "")) / "procmon-node" if os.name == "nt" else Path.home() / ".local/share/procmon-node"
    spots = [node / "pgsql/bin" / exe, node / "pg/usr/lib/postgresql/16/bin" / exe,
             Path("/Applications/Postgres.app/Contents/Versions/16/bin") / exe]
    spots += sorted(Path("/usr/lib/postgresql").glob("*/bin/" + exe), reverse=True) if os.name != "nt" else []
    for p in spots:
        if p.is_file():
            env = dict(os.environ)
            libs = node / "pg/usr/lib"
            if libs in p.parents:
                env["LD_LIBRARY_PATH"] = os.pathsep.join(str(d) for d in {x.parent for x in libs.rglob("libpq.so*")} | {libs})
            return str(p), env
    got = shutil.which(tool)
    if not got:
        raise Stop(f"{tool} isn't on {machine.name()}")
    return got, dict(os.environ)


def _run(args: list, what: str, env=None, cwd=None, timeout=900, stdin=None) -> str:
    r = subprocess.run(args, capture_output=True, text=True, errors="replace", env=env, cwd=cwd, timeout=timeout, stdin=stdin or subprocess.DEVNULL,
                       creationflags=0x08000000 if os.name == "nt" else 0)
    if r.returncode:
        raise Stop(f"{what} failed on {machine.name()}: {(r.stderr or r.stdout).strip()[-400:]}")
    return r.stdout


def _project(db, name: str):
    from procmon.models import Project
    p = db.query(Project).filter_by(name=name).one_or_none()
    if p is None:
        raise Stop(f"There is no project {name} on {machine.name()}")
    return p


def _folder(p) -> str:
    """The project's folder, relative to the projects folder, with forward slashes. All its processes must share it."""
    root, found = machine.root(), set()
    for proc in p.processes:
        d = machine.expand(proc.working_dir) if proc.working_dir else next(iter(machine.project_dirs(proc.command, None)), None)
        if not d:
            raise Stop(f"{proc.name} doesn't say which folder it runs in")
        rel = os.path.relpath(os.path.realpath(d), os.path.realpath(root)).replace("\\", "/")
        if rel == "." or rel.startswith("..") or os.path.isabs(rel):
            raise Stop(f"{proc.name} runs outside the projects folder")
        found.add(rel)
    if len(found) != 1:
        raise Stop("its processes don't share one folder" if found else "it has no processes")
    return found.pop()


def _files(folder: str):
    """(relative path, full path, stat) of what travels."""
    for at, dirs, names in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in SKIP and not os.path.islink(os.path.join(at, d))]
        for n in names:
            full = os.path.join(at, n)
            if n in SKIP or n.endswith(".pyc") or ".procmon-" in n:
                continue
            try:
                st = os.stat(full)
            except OSError:
                continue
            if os.path.isfile(full):
                yield os.path.relpath(full, folder).replace("\\", "/"), full, st


LITE = (".db", ".sqlite", ".sqlite3")
LITE_SIDE = ("-wal", "-shm", "-journal")


def _lite_copy(full: str, to: str) -> bool:
    """A whole copy of a SQLite file that may be in use, its write-ahead log included."""
    import sqlite3
    try:
        a, b = sqlite3.connect(Path(full).as_uri() + "?mode=ro", uri=True, timeout=20), sqlite3.connect(to)
        try:
            a.backup(b)
        finally:
            a.close()
            b.close()
        return True
    except sqlite3.Error:
        return False


def _source_text(folder: str) -> str:
    out = []
    for rel, full, st in _files(folder):
        if rel.endswith((".py", ".sql")) and not rel.startswith(("tests/", "test/")) and st.st_size < 2_000_000:
            out.append(Path(full).read_text(encoding="utf-8", errors="replace"))
    return "\n".join(out)


def _tables() -> dict:
    """{schema: its tables}, for every app's tables in this computer's database."""
    out = {s: set() for s in _schemas()}
    for s, t in _sql("SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('r','p','v','m')"):
        if s in out:
            out[s].add(t)
    return out


def _plain_name(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def whose(project: str, folder: str, text: str, env: dict, tables: dict, projects: list) -> tuple[list, dict]:
    """(the project's own set of tables, {another app's set: the tables of it that it names}). An app's name in quotes alone ("everything", a
    link to "ahia_id") says nothing about tables: that kept Spotter from moving (12/31)."""
    q = r"[\"']?"
    said = {v.strip() for k, v in env.items() if "SCHEMA" in k.upper()} | {m for v in env.values() for m in re.findall(r"search_path(?:=|%3D)(\w+)", v)}
    default = set(re.findall(r"""(?:environ\.get|getenv)\(\s*["']\w*SCHEMA\w*["']\s*,\s*["'](\w+)["']""", text))
    named = set(re.findall(rf"\bSCHEMA\s+(?:IF\s+(?:NOT\s+)?EXISTS\s+)?{q}(\w+)", text, re.I)) | set(re.findall(rf"search_path\s*(?:=|%3D|TO)\s*{q}(\w+)", text, re.I))
    named |= set(re.findall(r"""schema\w{0,30}["']?\]?\s*(?::\s*str\s*)?(?:=|,|:|\bor\b)\s*["'](\w+)["']""", text, re.I)) | said | default
    used: dict = {}
    for s, t in re.findall(rf"\b(?:FROM|JOIN|INTO|UPDATE|TABLE|EXISTS|ON|ONLY|REFERENCES)\s+{q}(\w+){q}\.{q}(\w+)", text, re.I):
        if t in tables.get(s, ()):
            used.setdefault(s, set()).add(t)
    here = {_plain_name(project), _plain_name(folder)}
    theirs = {_plain_name(p) for p in projects} - here          # another project's own set is never this one's
    named = {s for s in named if s in tables}
    mine = {s for s in named if _plain_name(s) not in theirs}
    own = next((x for x in (mine & said, mine & default, {s for s in mine if _plain_name(s) in here}, mine) if x), set())
    return sorted(own), {s: sorted(used.get(s, ())) for s in sorted((named | set(used)) - own)}


def _env(folder: str) -> dict:
    return machine._env_file(os.path.join(folder, ".env"))


def _venv(folder: str) -> str | None:
    for v in (".venv", "venv"):
        py = os.path.join(folder, v, "Scripts" if os.name == "nt" else "bin", "python.exe" if os.name == "nt" else "python")
        if os.path.exists(py):
            return py
    return None


def _ports(procs) -> list[int]:
    out = []
    for p in procs:
        out += [int(m) for m in re.findall(r"(?:--port|-p|--bind\s+\S*:)[ =]?(\d{2,5})\b", p.command)]
        try:
            top = psutil.Process(p.pid) if p.pid else None
            for q in [top] + top.children(recursive=True) if top else []:
                get = getattr(q, "net_connections", None) or q.connections
                out += [c.laddr.port for c in get(kind="inet") if c.status == psutil.CONN_LISTEN]
        except (psutil.Error, OSError):
            pass
    return list(dict.fromkeys(out))


def op_ping(**_) -> dict:
    return {"platform": machine.platform(), "python": ".".join(map(str, sys.version_info[:3]))}


def op_facts(project: str, **_) -> dict:
    """What the project is, on the computer it runs on. Never a setting's value."""
    from procmon import app as A
    block, notes = [], []
    with _db() as db:
        p = _project(db, project)
        rel = _folder(p)
        folder = os.path.join(machine.root(), rel)
        procs = [{"name": r.name, "command": r.command, "run_mode": r.run_mode, "running": A._is_alive(r),
                  "script": plain(folder, r.command, r.env_vars)} for r in p.processes]
        ports = _ports(p.processes)
        if any(r.moved_to for r in p.processes):
            block.append(f"it isn't running on {machine.name()}: it was moved to {next(r.moved_to for r in p.processes if r.moved_to)}")
        for r in p.processes:
            if r.live_only:
                block.append(f"{r.name} is marked live only (it may trade or must exist once), so it never moves")
            if r.only_platform:
                block.append(f"{r.name} is set to run only on {r.only_platform}")
            if r.run_mode == "scheduled" and A._is_alive(r):
                block.append(f"{r.name} is in the middle of a run: try again when it's done")
        url = p.public_url
        from procmon.models import Project
        names = [n for n, in db.query(Project.name)]
    if project in STAY:
        block.append("the other apps and the move itself depend on it")
    size = count = 0
    lite = []
    for f, full, st in _files(folder):
        size, count = size + st.st_size, count + 1
        if f.endswith(LITE) and st.st_size:
            lite.append(f)
    text = _source_text(folder)
    env = _env(folder)
    pg = {k: v for k, v in env.items() if machine._PG_URL.match(v)}
    away = [k for k, v in pg.items() if machine._PG_URL.match(v).group(3).lower() not in machine._LOCAL]
    schemas, borrowed = whose(project, rel, text, env, _tables(), names) if (pg or "postgresql" in text) else ([], {})
    for s in schemas:
        others = [d.name for d in Path(machine.root()).iterdir()
                  if d.is_dir() and d.name not in SKIP and d.name != rel.split("/")[0] and (d / ".env").is_file()
                  and any(re.search(rf"search_path(=|%3D){s}\b", v) for v in _env(str(d)).values())]
        if others:
            notes.append(f"{', '.join(others)} also uses its database tables ({s})")
    if len(schemas) > 1:
        block.append(f"it has more than one set of database tables ({', '.join(schemas)}), and which are its own couldn't be told")
    for s, some in borrowed.items():
        block.append(f"it also uses {s}'s database tables" + (f" ({', '.join(some[:3])}{' and more' if len(some) > 3 else ''})" if some else "")
                     + f", which stay on {machine.name()}: it couldn't reach them from there")
    if away:
        notes.append(f"its database is on another computer and stays there ({', '.join(away)})")
    if (pg or "postgresql" in text) and not schemas and not borrowed and not away:
        block.append("it uses Postgres, but which tables are its own couldn't be told")
    if not _venv(folder) and any("venv" in r["command"] for r in procs):
        block.append("its python environment is missing")
    if os.path.exists(os.path.join(folder, "package.json")):
        block.append("it's a Node project, and only Python ones can move so far")
    mac = sorted({w for w in ("osascript", "launchctl", "scutil", "/Applications/", "mdfind") if w in text})
    links = sorted({int(m) for v in env.values() for m in re.findall(r"https?://(?:localhost|127\.0\.0\.1):(\d+)", v)} - set(ports))
    files = sorted(k for k, v in env.items() if k.endswith(("_PATH", "_FILE")) and v.startswith(("/", "~")))
    dbsize = sum(int(r[0] or 0) for s in schemas for r in _sql(
        "SELECT sum(pg_total_relation_size(c.oid)) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname=:s AND c.relkind IN ('r','m')", s=s))
    return {"platform": machine.platform(), "folder": rel, "processes": procs, "ports": ports, "public_url": url, "files": count,
            "bytes": size, "db_bytes": dbsize, "schemas": schemas, "sqlite": lite, "mac_only": mac, "links": links, "outside_files": files,
            "block": block, "notes": notes, "python": ".".join(map(str, sys.version_info[:3]))}


def op_room(project: str, folder: str, ports: list, schemas: list, need: int, programs: list = (), **_) -> dict:
    """Whether the computer it goes to can take it."""
    from procmon.models import Project
    block, notes = [], []
    with _db() as db:
        p = db.query(Project).filter_by(name=project).one_or_none()
        known = bool(p and p.processes and all(r.moved_to for r in p.processes))
        if p and p.processes and not known:
            block.append(f"{machine.name()} already has its own {project}")
    at = os.path.join(machine.root(), *folder.split("/"))
    if os.path.exists(at) and not known:
        block.append(f"there is already a folder {folder} on {machine.name()}")
    clash = sorted(set(schemas) & _schemas())
    if clash and not known:
        block.append(f"{machine.name()}'s database already has {', '.join(clash)}")
    for port in ports:
        with socket.socket() as s:
            s.settimeout(1)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                block.append(f"port {port} is already in use on {machine.name()}")
    free = shutil.disk_usage(machine.root()).free
    if free < need + 3 * 1024 ** 3:
        block.append(f"{machine.name()} has only {free / 1e9:.0f} GB free")
    if schemas:
        try:
            _pg("psql")
        except Stop as e:
            block.append(str(e))
    try:
        import cryptography  # noqa: F401
    except ImportError:
        block.append(f"procmon on {machine.name()} is missing the cryptography package")
    return {"platform": machine.platform(), "known": known, "free": free, "missing": [x for x in programs if not _has_program(x)], "block": block, "notes": notes,
            "python": ".".join(map(str, sys.version_info[:3]))}


# ---- the package ----

def _seal(key: bytes, mid: str, stage: str, n: int, data: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, data, f"{mid}/{stage}/{n}".encode())


def _open(key: bytes, mid: str, stage: str, n: int, data: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    return AESGCM(key).decrypt(data[:12], data[12:], f"{mid}/{stage}/{n}".encode())


def _piece_put(mid: str, stage: str, n: int, data: bytes) -> None:
    if not os.environ.get("PROCMON_HUB_URL"):
        return shelf(mid).put(folder_of(mid), f"{stage}-{n:03d}", data)
    _hub("PUT", mid, stage, n, data)


def _piece_get(mid: str, stage: str, n: int) -> bytes:
    if not os.environ.get("PROCMON_HUB_URL"):
        return shelf(mid).get(folder_of(mid), f"{stage}-{n:03d}")
    return _hub("GET", mid, stage, n)


def _hub(method: str, mid: str, stage: str, n: int, data: bytes | None = None) -> bytes:
    import requests
    from procmon.link import UA
    url = f"{os.environ['PROCMON_HUB_URL'].rstrip('/')}/node-link/move/{mid}/{stage}/{n}"
    for attempt in range(5):
        try:
            r = requests.request(method, url, data=data, timeout=300,
                                 headers={**UA, "Authorization": "Bearer " + os.environ["PROCMON_HUB_TOKEN"]})
            if r.status_code < 400:
                return r.content
            why = f"{r.status_code}"
            if r.status_code in (400, 401, 403, 404):
                break
        except requests.RequestException as e:
            why = type(e).__name__
        time.sleep(2 * (attempt + 1))
    raise Stop(f"{machine.name()} couldn't {'send' if data else 'fetch'} a piece through procmon ({why})")


def _same_dump(dump: Path) -> str:
    """What's in a database copy, without the lines pg_dump makes up anew each time."""
    import hashlib
    h = hashlib.sha256()
    with open(dump, "rb") as f:
        for line in f:
            if not line.startswith((b"\\restrict", b"\\unrestrict")):
                h.update(line)
    return h.hexdigest()


def op_pack(mid: str, stage: str, project: str, key: str, schemas: list, whole: bool = False, unless_same: bool = False, **_) -> dict:
    """Files, settings, processes and database of the project, encrypted and sent. The "final" stage sends only the files that
    changed since "prepare", which ones are gone, and the whole database again. whole: every file, and a list of them all, for when
    the last copy may not have arrived. unless_same: nothing is sent when nothing changed since the last one (standby.py)."""
    work = _work(mid)
    work.mkdir(parents=True, exist_ok=True)
    before = _read(work / "sent.json") if stage == "final" and not whole else {}
    seen = _read(work / "seen.json") if unless_same and stage == "final" and not whole else {}
    with _db() as db:
        p = _project(db, project)
        rel = _folder(p)
        about = {"project": project, "public_url": p.public_url, "folder": rel, "platform": machine.platform(), "schemas": schemas,
                 "processes": [{k: getattr(r, k) for k in ("name", "command", "working_dir", "env_vars", "autostart", "run_mode",
                                                           "schedule_cron", "db_tables")} for r in p.processes]}
        from procmon import app as A
        for r, said in zip(p.processes, about["processes"]):
            said["script"], said["wanted"] = plain(os.path.join(machine.root(), rel), r.command, r.env_vars), A._is_alive(r) or r.desired_state != "stopped"
    folder = os.path.join(machine.root(), rel)
    now, sent, looks = {}, 0, {}
    path = work / f"{stage}.zip"
    try:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=1, allowZip64=True) as z:
            for f, full, st in _files(folder):
                if f.endswith(tuple(x + y for x in LITE for y in LITE_SIDE)):
                    continue                            # inside the copy of the file it belongs to
                now[f] = [st.st_size, st.st_mtime_ns]
                lite = f.endswith(LITE) and st.st_size
                if lite and os.path.exists(full + "-wal"):
                    w = os.stat(full + "-wal")
                    now[f] += [w.st_size, w.st_mtime_ns]
                if before.get(f) == now[f]:
                    continue
                try:
                    copy = work / "lite.tmp"
                    copy.unlink(missing_ok=True)
                    z.write(copy if lite and _lite_copy(full, str(copy)) else full, "files/" + f)
                    copy.unlink(missing_ok=True)
                    sent += 1
                except FileNotFoundError:
                    now.pop(f)
            about["gone"] = sorted(set(before) - set(now))
            if whole:
                about["all"] = sorted(now)
            if stage == "prepare":
                py = _venv(folder)
                if py:
                    try:
                        z.writestr("freeze.txt", _run([py, "-m", "pip", "freeze", "--exclude-editable"], "pip freeze", timeout=120))
                    except (Stop, subprocess.TimeoutExpired):
                        pass
            if schemas:
                exe, env = _pg("pg_dump")
                dump = work / f"{stage}.sql"
                _run([exe, "--no-owner", "--no-privileges", "-f", str(dump)] + [x for s in schemas for x in ("-n", s)] + ["-d", _db_url()],
                     "Copying its database", env=env)
                looks["db"] = _same_dump(dump)
                z.write(dump, "db.sql")
                dump.unlink()
            z.writestr("project.json", json.dumps(about, default=str))
            looks["about"] = json.dumps(about, default=str, sort_keys=True)
        if seen and seen == looks and not sent and not about["gone"]:
            return {"pieces": 0, "bytes": 0, "files": 0, "gone": 0, "same": True}
        pieces = 0
        with open(path, "rb") as f:
            while data := f.read(PIECE):
                _piece_put(mid, stage, pieces, _seal(bytes.fromhex(key), mid, stage, pieces, data))
                pieces += 1
        size = path.stat().st_size
    finally:
        path.unlink(missing_ok=True)
    _write(work / "sent.json", now)
    _write(work / "seen.json", looks)
    return {"pieces": pieces, "bytes": size, "files": sent, "gone": len(about["gone"])}


SCRIPT = re.compile(r"""^(?:(?:/bin/)?(?:sh|bash|zsh)\s+)?(\S+\.sh)\s*$""")


def plain(folder: str, command: str, has: dict | None = None) -> dict | None:
    """What a start script comes down to, when it only sets settings and then starts one program: {"command", "env"}. Windows can run
    that. None for anything else (asked 12/30, Practice Automation's ollama.sh: "should be able to convert it so it can run")."""
    m = SCRIPT.match(command.strip())
    if not m:
        return None
    path = os.path.realpath(os.path.join(folder, machine.expand(m[1])))
    if not path.startswith(os.path.realpath(folder) + os.sep):
        return None
    try:
        lines = Path(path).read_text(encoding="utf-8").replace("\\\n", " ").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    env, last = {}, None

    def value(v: str) -> str | None:
        v = re.sub(r"\s+#.*$", "", v.strip())
        if v[:1] == "'" == v[-1:] and len(v) > 1:
            return v[1:-1] if "'" not in v[1:-1] else None
        if v[:1] == '"' == v[-1:] and len(v) > 1:
            v = v[1:-1]
        elif re.search(r"\s", v):
            return None
        d = re.fullmatch(r"\$\{(\w+):?-([^${}`\"]*)\}", v)
        if d:                                           # "this unless it's set": what the process has set wins
            return (has or {}).get(d[1]) or d[2]
        return None if re.search(r"[$`\"\\;|&<>]", v) else v
    for line in (x.strip() for x in lines):
        if not line or line.startswith("#") or re.fullmatch(r"set\s+-[a-z]+(\s+pipefail)?", line):
            continue
        if last is not None:
            return None                                 # something after the program: more than a start script
        if s := re.fullmatch(r"(?:export\s+)?([A-Za-z_]\w*)=(.*)", line):
            v = value(s[2])
            if v is None:
                return None
            env[s[1]] = v
            continue
        last = re.sub(r"^exec\s+", "", line)
        # "$(command -v ollama || echo /opt/homebrew/bin/ollama)" is just: ollama, wherever it is
        last = re.sub(r"""^"?\$\(command -v ([\w.-]+)(?:\s*\|\|\s*echo\s+[\w./-]+)?\)"?""", r"\1", last)
        if re.search(r"[$`;|&<>()\\]", last):
            return None
    return {"command": last, "env": env} if last else None


def _program(command: str) -> str | None:
    """The program a command starts, when it's one that has to be installed on the computer."""
    first = command.split()[0].strip("\"'")
    return None if re.search(r"[/\\{]", first) or first.startswith("python") else first


def _has_program(name: str) -> bool:
    home = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / name / f"{name}.exe" if os.name == "nt" else Path.home() / ".local/bin" / name
    return bool(shutil.which(name)) or home.is_file()


def translate(command: str, source: str, target: str, script: dict | None = None) -> tuple[str, dict]:
    """A stored command for the other kind of computer: (command, settings it carried in front). venv/bin/x is venv\\Scripts\\x.exe
    on Windows, and its shell has no NAME=value in front of a command."""
    env = {}
    win = target == "windows"
    if (source == "windows") == win:
        return command, env
    if win and script:
        command, env = script["command"], dict(script["env"])
    if win:
        while m := re.match(r"""([A-Za-z_]\w*)=("[^"]*"|'[^']*'|\S*)\s+""", command):
            env[m[1]] = m[2].strip("\"'")
            command = command[m.end():]
        command = re.sub(r"(?<!\S)(\S*?)(\.?venv)/bin/([\w.-]+)", lambda m: m[1].replace("/", "\\") + m[2] + "\\Scripts\\"
                         + ("python" if m[3].startswith("python") else m[3]) + ".exe", command)
        command = re.sub(r"\{root\}/\S*", lambda m: m[0].replace("/", "\\"), command)
        if re.search(r"[;|&`$]|(?<!\S)(sh|bash|zsh|exec|nohup)\s|\.sh\b", command):
            raise Stop("its start script does more than set settings and start one program, so it couldn't be converted for Windows")
    else:
        command = re.sub(r"(?<!\S)(\S*?)(\.?venv)\\Scripts\\([\w.-]+?)\.exe", lambda m: m[1].replace("\\", "/") + m[2] + "/bin/" + m[3], command)
        command = re.sub(r"\{root\}\\\S*", lambda m: m[0].replace("\\", "/"), command)
    return command, env


def settings(text: str, links: dict) -> str:
    """The .env for the computer it goes to: its Postgres is that computer's, and an app that was on localhost is reached at its web
    address (links: port -> address)."""
    ours = machine._PG_URL.match(_db_url())
    out = []
    for line in text.splitlines():
        m = re.match(r"""(\s*(?:export\s+)?[A-Za-z_]\w*\s*=\s*)(["']?)(.*?)(["']?)\s*$""", line)
        if m and not line.lstrip().startswith("#"):
            value = m[3]
            pg = machine._PG_URL.match(value)
            if pg and pg.group(3).lower() in machine._LOCAL:
                value = f"{pg.group(1)}{ours.group(2) or pg.group(2) or ''}{ours.group(3)}:{ours.group(4) or 5432}{pg.group(5)}"
            else:
                value = re.sub(r"https?://(?:localhost|127\.0\.0\.1):(\d+)", lambda u: links.get(u[1], u[0]), value)
            line = f"{m[1]}{m[2]}{value}{m[4]}"
        out.append(line)
    return "\n".join(out) + "\n"


def op_unpack(mid: str, stage: str, project: str, key: str, pieces: int, origin: str, links: dict, **_) -> dict:
    from procmon.models import Process, Project
    work = _work(mid)
    work.mkdir(parents=True, exist_ok=True)
    mine = _read(work / "here.json")                    # what this very move already put here
    _write(work / "key.json", {"project": project, "key": key})     # so the copy kept in Harbor can be opened from here too
    path = work / f"{stage}.in.zip"
    with open(path, "wb") as f:
        for n in range(pieces):
            f.write(_open(bytes.fromhex(key), mid, stage, n, _piece_get(mid, stage, n)))
    try:
        with zipfile.ZipFile(path) as z:
            about = json.loads(z.read("project.json"))
            rel = about["folder"]
            root = os.path.realpath(machine.root())
            folder = os.path.realpath(os.path.join(root, *rel.split("/")))
            if not folder.startswith(root + os.sep):
                raise Stop("that folder is outside the projects folder")
            with _db() as db:
                p = db.query(Project).filter_by(name=project).one_or_none()
                if p and any(not r.moved_to for r in p.processes):
                    raise Stop(f"{project} belongs to {machine.name()} right now")
                known = bool(p and p.processes)
            if not mine:
                if os.path.exists(folder):
                    if not known:
                        raise Stop(f"there is already a folder {rel} on {machine.name()}")
                    aside = f"{folder}.before-{mid}"        # its earlier copy: set aside, except what never travels
                    os.makedirs(aside)
                    for n in os.listdir(folder):
                        if n not in SKIP:
                            os.replace(os.path.join(folder, n), os.path.join(aside, n))
                mine = {"folder": rel, "schemas": [], "aside": known}
                _write(work / "here.json", mine)
            elif stage == "prepare":
                raise Stop("this move was already prepared here")
            for i in z.infolist():
                if not i.filename.startswith("files/") or i.is_dir():
                    continue
                to = os.path.realpath(os.path.join(folder, *i.filename[6:].split("/")))
                if not to.startswith(folder + os.sep):
                    raise Stop("a file in the package points outside the project")
                os.makedirs(os.path.dirname(to), exist_ok=True)
                with z.open(i) as src, open(to, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
                mode = (i.external_attr >> 16) & 0o777
                if mode and os.name != "nt":
                    os.chmod(to, mode)
                if i.filename == "files/.env":
                    Path(to).write_text(settings(Path(to).read_text(encoding="utf-8"), links), encoding="utf-8", newline="\n")
                    if os.name != "nt":
                        os.chmod(to, 0o600)
            for f in about["gone"]:
                to = os.path.realpath(os.path.join(folder, *f.split("/")))
                if to.startswith(folder + os.sep) and os.path.isfile(to):
                    os.unlink(to)
            if about.get("all") is not None:
                for f, full, _st in list(_files(folder)):
                    if f not in set(about["all"]):
                        os.unlink(full)
            for f in (i.filename[6:] for i in z.infolist() if i.filename.startswith("files/") and i.filename.endswith(LITE)):
                for side in LITE_SIDE:                  # belongs to the file that was just replaced
                    Path(os.path.join(folder, *f.split("/")) + side).unlink(missing_ok=True)
            if stage == "prepare" or "files/requirements.txt" in z.namelist():
                _python(z, folder, about, work)
            if about["schemas"]:
                _restore(z, about["schemas"], mid, mine, work)
            files = any(i.startswith("files/") for i in z.namelist()) or bool(about["gone"])
        _register(about, project, origin)
        if files:
            from procmon import hot
            hot.changed(project)
    finally:
        path.unlink(missing_ok=True)
    return {"folder": rel}


def _python(z, folder: str, about: dict, work: Path) -> None:
    if not any("venv" in r["command"] for r in about["processes"]):
        return
    name = "venv" if re.search(r"(?<!\.)\bvenv/|(?<!\.)\bvenv\\", " ".join(r["command"] for r in about["processes"])) else ".venv"
    if not _venv(folder):
        _run([machine.python(), "-m", "venv", os.path.join(folder, name)], "Making its python environment")
    pip = [_venv(folder), "-m", "pip", "install", "-q", "--disable-pip-version-check"]
    freeze = work / "freeze.txt"
    frozen = z.read("freeze.txt").decode() if "freeze.txt" in z.namelist() else ""
    freeze.write_text("\n".join(x for x in frozen.splitlines() if re.match(r"[\w.\[\]-]+==", x)) + "\n")
    needs = os.path.join(folder, "requirements.txt")
    want = ["-r", needs] if os.path.exists(needs) else ["-r", str(freeze)]
    try:                                               # the very versions it runs with now; else what it asks for
        _run(pip + want + ["-c", str(freeze)], "Installing its packages", cwd=folder, timeout=1500)
    except Stop:
        if want[1] != needs:
            raise
        _run(pip + want, "Installing its packages", cwd=folder, timeout=1500)


OLD = "_procmon_old"


def _restore(z, schemas: list, mid: str, mine: dict, work: Path) -> None:
    for s in schemas:
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", s):
            raise Stop("a schema has a name that can't be used")
        if s in mine["schemas"]:                        # the copy this same move made before: kept until the new one is in
            if s in _schemas():
                _sql(f'DROP SCHEMA IF EXISTS "{s}{OLD}" CASCADE')
                _sql(f'ALTER SCHEMA "{s}" RENAME TO "{s}{OLD}"')
        elif s in _schemas():
            if not mine["aside"]:
                raise Stop(f"{machine.name()}'s database already has {s}")
            _sql(f'ALTER SCHEMA "{s}" RENAME TO "{s}_before_{mid.replace("-", "_")}"')
        mine["schemas"] = sorted({*mine["schemas"], s})
        _write(work / "here.json", mine)
    dump = work / "db.sql"
    with z.open("db.sql") as src, open(dump, "wb") as dst:
        shutil.copyfileobj(src, dst, 1 << 20)
    try:
        exe, env = _pg("psql")
        _run([exe, "-w", "-q", "-X", "-v", "ON_ERROR_STOP=1", "-1", "-f", str(dump), _db_url()], "Putting its database in place", env=env)
    except Exception:
        for s in schemas:
            if f"{s}{OLD}" in _schemas():
                _sql(f'DROP SCHEMA IF EXISTS "{s}" CASCADE')
                _sql(f'ALTER SCHEMA "{s}{OLD}" RENAME TO "{s}"')
        raise
    finally:
        dump.unlink(missing_ok=True)
    for s in schemas:
        _sql(f'DROP SCHEMA IF EXISTS "{s}{OLD}" CASCADE')


def _register(about: dict, project: str, origin: str) -> None:
    """Its processes in this computer's procmon, still marked as running on the other one."""
    from procmon.models import Process, Project
    with _db() as db:
        p = db.query(Project).filter_by(name=project).one_or_none()
        if p is None:
            p = Project(name=project)
            db.add(p)
            db.flush()
        p.public_url = about.get("public_url")
        have = {r.name: r for r in p.processes}
        for r in about["processes"]:
            row = have.get(r["name"])
            try:
                command, extra = translate(r["command"], about["platform"], machine.platform(), r.get("script"))
            except Stop:
                if r.get("wanted", True):
                    raise
                command, extra = r["command"], {}       # stopped there too: comes along as it is
            own = row and machine.platform() != "windows" and plain(os.path.join(machine.root(), about["folder"]), row.command, row.env_vars)
            if own and own["command"] == command:       # back from Windows: its own start script again
                command, r = row.command, {**r, "env_vars": {k: v for k, v in (r["env_vars"] or {}).items() if k not in own["env"]}}
            if machine.platform() == "windows":     # else its python reads files as cp1252: Top Gun's own page broke it, 12/29
                extra = {"PYTHONUTF8": "1", **extra}
            if row is None:
                row = Process(project_id=p.id, name=r["name"], command=command, desired_state="stopped")
                db.add(row)
                db.flush()
                row.log_path = os.path.join(machine.log_dir(), f"{project}__{r['name']}__{row.id}.log")
            row.command, row.run_mode, row.schedule_cron = command, r["run_mode"], r["schedule_cron"]
            row.working_dir = (r["working_dir"] or "").replace("\\", "/") or None
            if row.working_dir and machine.platform() == "windows":
                row.working_dir = row.working_dir.replace("/", "\\")
            row.env_vars, row.db_tables, row.autostart = {**(r["env_vars"] or {}), **extra}, r["db_tables"] or [], bool(r["autostart"])
            row.moved_to = origin


def _act(process_id: str, action: str) -> dict:
    from procmon import nodes
    with _app.test_request_context():
        out = nodes._run_action(process_id, action)
    out = out[0] if isinstance(out, tuple) else out
    return out.get_json()


def op_park(project: str, to: str, **_) -> dict:
    """Stops it here and marks it as living on the other computer. Says what was running."""
    from procmon import app as A
    from procmon import hot
    hot.stop_local(project)
    ran = []
    with _db() as db:
        rows = [(r.id, r.name, r.run_mode, A._is_alive(r)) for r in _project(db, project).processes]
    for pid, name, mode, alive in rows:
        if mode != "scheduled" and alive:
            ran.append(name)
            got = _act(pid, "stop")
            if not got.get("ok"):
                raise Stop(f"{name} couldn't be stopped: {got.get('error')}")
    with _db() as db:
        for r in _project(db, project).processes:
            r.moved_to = to
    with _db() as db:
        still = [r.name for r in _project(db, project).processes if A._is_alive(r)]
    if still:
        raise Stop(f"{', '.join(still)} didn't stop on {machine.name()}")
    return {"ran": ran}


def op_live(project: str, start: list, ports: list, **_) -> dict:
    """It lives here now: starts it and waits until it answers."""
    from procmon import app as A
    with _db() as db:
        rows = []
        for r in _project(db, project).processes:
            r.moved_to = None
            rows.append((r.id, r.name, r.run_mode, r.schedule_cron))
    for pid, name, mode, cron in rows:
        if mode == "scheduled" and cron:
            A._register_scheduled_job(pid, cron)
        elif name in start:
            got = _act(pid, "start")
            if not got.get("ok"):
                raise Stop(f"{name} didn't start on {machine.name()}: {got.get('error')}")
    return {"status": _answers(project, start, ports)}


def _answers(project: str, start: list, ports: list) -> int | None:
    """Waits until what was started stays up and answers without an error."""
    from procmon import app as A
    end = time.time() + START_WAIT
    status, bad = None, None
    while True:
        with _db() as db:
            down = [r.name for r in _project(db, project).processes if r.name in start and not A._is_alive(r)]
        if ports and not down:
            status = _http(f"http://127.0.0.1:{ports[0]}/")
        if not down and (not ports or (status or 0) and status < 500):
            return status
        bad = (bad or time.time()) if status and status >= 500 else None
        if time.time() > end or bad and time.time() - bad > 15:         # it's up and answers with errors: waiting won't help
            raise Stop(f"{', '.join(down) or project} {'keeps stopping' if down else ('answers with an error' if bad else 'did not answer')} on {machine.name()} (its log there says why)")
        time.sleep(1)


def _http(url: str) -> int | None:
    class Stay(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    try:
        with urllib.request.build_opener(Stay).open(urllib.request.Request(url, headers={"User-Agent": "procmon"}), timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (OSError, ValueError):
        return None


def op_drop(mid: str, project: str, **_) -> dict:
    """Throws away the copy one move or standby put on this computer. Never one that lives here; what was set aside before it stays."""
    from procmon.models import ProcessEvent, Project, UsageSample
    from procmon import hot
    hot.stop_local(project)
    work = _work(mid)
    mine = _read(work / "here.json")
    if not mine:
        return {"dropped": False}
    with _db() as db:
        p = db.query(Project).filter_by(name=project).one_or_none()
        if p and any(not r.moved_to for r in p.processes):
            raise Stop(f"{project} lives on {machine.name()} now, so its files stay")
    root = os.path.realpath(machine.root())
    folder = os.path.realpath(os.path.join(root, *mine["folder"].split("/")))
    if folder.startswith(root + os.sep) and os.path.isdir(folder):
        if os.path.exists(os.path.join(folder, ".git")):
            raise Stop("its folder there is a git repository, so it stays")
        shutil.rmtree(folder)
    for s in mine["schemas"]:
        if re.fullmatch(r"[a-z_][a-z0-9_]*", s):
            _sql(f'DROP SCHEMA IF EXISTS "{s}" CASCADE')
    with _db() as db:
        p = db.query(Project).filter_by(name=project).one_or_none()
        ids = [r.id for r in p.processes] if p else []
        ran = ids and (db.query(ProcessEvent).filter(ProcessEvent.process_id.in_(ids)).first() or db.query(UsageSample).filter(UsageSample.process_id.in_(ids)).first())
        if p and not ran:                       # one that ran here before keeps its history, and stays marked as living elsewhere
            for r in list(p.processes):
                db.delete(r)
            db.flush()
            db.delete(p)
    shutil.rmtree(work, ignore_errors=True)
    return {"dropped": True}


def _hot(op: str):
    def go(**args):
        from procmon import hot
        return hot.OPS[op](**args)
    return go


OPS = {f.__name__[3:]: f for f in (op_ping, op_facts, op_room, op_pack, op_unpack, op_park, op_live, op_drop)}
OPS |= {op: _hot(op) for op in ("hot_facts", "hot_main", "hot_second", "hot_state", "hot_off")}
_jobs: dict[str, dict] = {}


def _do_op(op: str, args: dict) -> dict:
    from procmon import send_update
    try:
        with _app.app_context():
            return {"ok": True, **(send_update.op_code if op == "code" else OPS[op])(**args)}
    except Stop as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:  # noqa: BLE001
        log.error("move: %s failed: %s", op, "".join(traceback.format_exception_only(type(e), e))[:300])
        log.debug("", exc_info=True)
        return {"ok": False, "error": f"{op} failed on {machine.name()}: {type(e).__name__}"}


def command(app, cmd: dict) -> dict:
    """The linked computer's side of a "move" link command. Long work runs beside the link, so it keeps checking in."""
    global _app
    _app = app
    if cmd.get("do") == "poll":
        job = _jobs.get(cmd.get("job"))
        return job or {"ok": False, "state": "lost", "error": f"procmon on {machine.name()} restarted in the middle"}
    if cmd.get("op") not in OPS and cmd.get("op") != "code":
        return {"ok": False, "error": "unknown op"}
    jid = cmd["job"]
    if jid in _jobs:
        return {"ok": True, "state": "going"}
    _jobs[jid] = {"ok": True, "state": "going"}

    def go():
        _jobs[jid] = {**_do_op(cmd["op"], cmd.get("args") or {}), "state": "done"}
    threading.Thread(target=go, daemon=True, name="move-op").start()
    return {"ok": True, "state": "going"}


# ============================================================================ on the hub

class Harbor:
    """Keeps the pieces in Drive › Moves, as the owner, vouched for by ahïa ID."""
    token, until = None, 0.0

    def __init__(self):
        self.base = os.environ.get("HARBOR_URL", "http://127.0.0.1:1270").rstrip("/")

    def _auth(self) -> dict:
        import requests
        from procmon import ahia_id_client as ids
        if not self.token or self.until < time.time() + 60:
            try:
                r = ids.make_assertion(os.environ.get("PROCMON_OWNER", "soccermomkori"), "harbor", "moves:store")
            except ids.Unreachable:
                raise Stop("ahïa ID can't be reached, so Harbor can't be opened") from None
            if not r.ok:
                raise Stop(f"ahïa ID wouldn't vouch for procmon with Harbor: {r.error}")
            got = requests.post(self.base + "/api/apps/trust/exchange", json={"assertion": r.data["assertion"]}, timeout=30)
            body = got.json() if got.headers.get("Content-Type", "").startswith("application/json") else {}
            if not body.get("token"):
                raise Stop(f"Harbor said no: {body.get('error') or got.status_code}")
            self.token, self.until = body["token"], time.time() + float(body.get("expires_in") or 600)
        return {"Authorization": "Bearer " + self.token}

    def _call(self, method: str, folder: str, name: str, data=None):
        import requests
        why = ""
        for attempt in range(5):
            try:
                r = requests.request(method, f"{self.base}/api/apps/procmon/moves/{folder}/{name}", data=data, headers=self._auth(), timeout=300)
                if r.status_code < 400:
                    return r
                why = f"it answered {r.status_code}"
                if r.status_code == 401:
                    self.token = None
                elif r.status_code in (400, 403, 404, 413, 507):
                    break
            except requests.RequestException as e:
                why = type(e).__name__
            time.sleep(3 * (attempt + 1))
        raise Stop(f"Harbor couldn't {'keep' if method == 'PUT' else 'give back'} a piece ({why})")

    def ready(self) -> str:
        import requests
        try:
            r = requests.get(f"{self.base}/api/apps/procmon/moves/check", headers=self._auth(), timeout=20)
            return "" if r.status_code == 200 else f"Harbor doesn't take moves yet ({r.status_code}): it needs its update"
        except Stop as e:
            return str(e)
        except requests.RequestException:
            return "Harbor isn't answering"

    def put(self, folder, name, data):
        import hashlib
        if self._call("PUT", folder, name, data).json().get("sha256") != hashlib.sha256(data).hexdigest():
            raise Stop("Harbor kept a piece that isn't what was sent")

    def get(self, folder, name):
        return self._call("GET", folder, name).content


_store = None


def store():
    global _store
    if _store is None:
        _store = Harbor()
    return _store


def shelf(mid: str):
    """Harbor for a move; a standby's copies, made every few minutes, only pass through the hub (standby.py)."""
    from procmon import standby
    return standby.SPOOL if standby.lane(mid) else store()


def folder_of(mid: str) -> str:
    from procmon import standby
    if standby.lane(mid):
        return mid
    return _read(DIR / f"{mid}.json").get("kept") or mid


class Tunnels:
    """Which Cloudflare tunnel answers for a web address, and moving it to another computer's (cf-tunnels/cftunnel's own calls)."""

    def __init__(self):
        from importlib.machinery import SourceFileLoader
        from importlib.util import module_from_spec, spec_from_loader
        at = os.path.join(machine.root(), "cf-tunnels", "cftunnel")
        spec = spec_from_loader("cftunnel_tool", SourceFileLoader("cftunnel_tool", at))
        self.cf = module_from_spec(spec)
        sys.dont_write_bytecode = True
        spec.loader.exec_module(self.cf)
        self.all = [(a["id"], t) for a in self.cf.accounts() for t in self.cf.tunnels(a["id"])]

    def rules(self) -> list[dict]:
        out = []
        for acct, t in self.all:
            if t.get("remote_config"):
                for r in self.cf.get_config(acct, t["id"])["ingress"]:
                    if r.get("hostname"):
                        out.append({"host": r["hostname"], "service": r["service"], "tunnel": t["id"], "name": t["name"], "acct": acct})
        return out

    def of(self, computer: str, hub: bool) -> dict | None:
        """A computer's tunnel: named after it, or cftunnel's default for the hub."""
        flat = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())  # noqa: E731
        default = self.cf.settings().get("tunnel")
        for acct, t in self.all:
            if (hub and t["id"] == default) or (not hub and flat(t["name"]) == flat(computer)):
                return {"acct": acct, "id": t["id"], "name": t["name"], "ok": t.get("status") == "healthy" and bool(t.get("remote_config"))}
        return None

    def point(self, host: str, service: str, to: dict, keep: str | None = None) -> None:
        """New tunnel first, then the name, then the old tunnel, so there's always somewhere for it to go. keep: a tunnel whose own rule
        stays. Some of Cloudflare's servers go on using the old tunnel for minutes after the name changed: on 12/30 one visit in five
        to Top Gun got a 404 that way."""
        cf = self.cf
        cfg = cf.get_config(to["acct"], to["id"])
        rules = [r for r in cfg["ingress"] if r.get("hostname") != host]
        rules.insert(len(rules) - 1, {"hostname": host, "service": service, "originRequest": {}})
        cf.put_config(to["acct"], to["id"], {**cfg, "ingress": rules})
        zone = cf.zone_for(host)
        target = f"{to['id']}.cfargotunnel.com"
        found = cf.call("GET", f"/zones/{zone['id']}/dns_records", query={"name": host})["result"]
        if len(found) != 1 or found[0]["type"] != "CNAME" or not found[0]["content"].endswith(".cfargotunnel.com"):
            raise Stop(f"{host} isn't a plain tunnel address in Cloudflare")
        if found[0]["content"] != target:
            cf.call("PATCH", f"/zones/{zone['id']}/dns_records/{found[0]['id']}", {"content": target})
        for r in self.rules():
            if r["host"] == host and r["tunnel"] not in (to["id"], keep):
                old = cf.get_config(r["acct"], r["tunnel"])
                old["ingress"] = [x for x in old["ingress"] if x.get("hostname") != host]
                cf.put_config(r["acct"], r["tunnel"], old)


    # ---- for hot/hot (hot.py): a tunnel of the project's own, and an address for the door to its database

    def make(self, name: str) -> dict:
        acct = next(a for a, t in self.all)
        for a, t in self.all:
            if t["name"] == name:                       # left by one that was cut off
                self.drop({"acct": a, "id": t["id"]})
        t = self.cf.call("POST", f"/accounts/{acct}/cfd_tunnel", {"name": name, "config_src": "cloudflare"})["result"]
        token = self.cf.call("GET", f"/accounts/{acct}/cfd_tunnel/{t['id']}/token")["result"]
        return {"acct": acct, "id": t["id"], "name": name, "ok": True, "token": token}

    def connectors(self, t: dict) -> int:
        """How many computers are in it."""
        return len(self.cf.call("GET", f"/accounts/{t['acct']}/cfd_tunnel/{t['id']}/connections")["result"] or [])

    def drop(self, t: dict) -> None:
        at = f"/accounts/{t['acct']}/cfd_tunnel/{t['id']}"
        for wait in (3, 5, 10, None):
            try:
                self.cf.call("DELETE", at + "/connections")
                self.cf.call("DELETE", at)
                return
            except self.cf.CFError as e:
                if wait is None:
                    raise Stop(f"the tunnel couldn't be deleted ({e})") from None
                time.sleep(wait)

    def door_name(self, project: str, host: str) -> str:
        return f"{re.sub(r'[^a-z0-9]+', '-', project.lower()).strip('-')}-door.{self.cf.zone_for(host)['name']}"

    def open_door(self, host: str, port: int, to: dict) -> str:
        cf, target = self.cf, f"{to['id']}.cfargotunnel.com"
        zone = cf.zone_for(host)
        found = cf.call("GET", f"/zones/{zone['id']}/dns_records", query={"name": host})["result"]
        if any(r["type"] != "CNAME" or not r["content"].endswith(".cfargotunnel.com") for r in found):
            raise Stop(f"{host} is already used for something else")
        cfg = cf.get_config(to["acct"], to["id"])
        rules = [r for r in cfg["ingress"] if r.get("hostname") != host]
        rules.insert(len(rules) - 1, {"hostname": host, "service": f"http://localhost:{port}", "originRequest": {}})
        cf.put_config(to["acct"], to["id"], {**cfg, "ingress": rules})
        if found:
            cf.call("PATCH", f"/zones/{zone['id']}/dns_records/{found[0]['id']}", {"content": target})
        else:
            cf.call("POST", f"/zones/{zone['id']}/dns_records", {"type": "CNAME", "name": host, "content": target, "proxied": True,
                                                                "comment": "procmon hot/hot: private database connection"})
        return f"wss://{host}/"

    def shut_door(self, host: str) -> None:
        cf = self.cf
        zone = cf.zone_for(host)
        for r in cf.call("GET", f"/zones/{zone['id']}/dns_records", query={"name": host})["result"]:
            if r["type"] == "CNAME" and r["content"].endswith(".cfargotunnel.com"):
                cf.call("DELETE", f"/zones/{zone['id']}/dns_records/{r['id']}")
        for r in self.rules():
            if r["host"] == host:
                old = cf.get_config(r["acct"], r["tunnel"])
                old["ingress"] = [x for x in old["ingress"] if x.get("hostname") != host]
                cf.put_config(r["acct"], r["tunnel"], old)


tunnels = Tunnels


def also(rules: list, rule: dict) -> list[str]:
    """The project's other addresses: the same app on the same tunnel (Harbor answers at drive. and photos.)."""
    return [r["host"] for r in rules if r["tunnel"] == rule["tunnel"] and r["service"] == rule["service"] and r["host"] != rule["host"]]


def hub_name() -> str:
    from procmon import computers
    return computers.hub_name()


class Side:
    """One of the two computers: runs an op there."""

    def __init__(self, name: str):
        self.name, self.hub = name, name == hub_name()

    def ask(self, op: str, wait: float = 120, **args) -> dict:
        if self.hub:
            got = _do_op(op, args)
        else:
            got = self._far(op, wait, args)
        if not got.get("ok"):
            raise Stop(got.get("error") or f"{self.name} didn't do it")
        return got

    def _far(self, op: str, wait: float, args: dict) -> dict:
        from procmon import link
        job, end = secrets.token_hex(8), time.time() + wait
        cmd = {"type": "move", "do": "begin", "job": job, "op": op, "args": args}
        got = {}
        while time.time() < end:
            got = link.send(self.name, dict(cmd), timeout=20)
            if got.get("state") == "done" or got.get("state") == "lost" or "unknown" in (got.get("error") or ""):
                return got
            if got.get("state") == "going":
                cmd = {"type": "move", "do": "poll", "job": job}
                time.sleep(1)
            else:
                time.sleep(3)               # not checking in right now: asked again until the time is up
        return {"ok": False, "error": f"{self.name} took too long ({op})" if got.get("state") else got.get("error") or f"{self.name} didn't answer"}


def computers_for(project: str) -> tuple[str, list[str]]:
    """(where it lives, the others it could go to)."""
    from procmon import link
    from procmon.models import Project
    names = [hub_name()] + [n for n in link.linked_names() if not link.excluded(n)]
    with _db() as db:
        p = db.query(Project).filter_by(name=project).one_or_none()
        at = next((r.moved_to for r in p.processes if r.moved_to), None) if p else None
        on_hub = bool(p and p.processes) and not at
    if not on_hub and at not in names:
        at = next((s["name"] for s in link.statuses() for q in s["projects"] if q["name"] == project
                   and any(not r.get("off_here") for r in q["processes"])), None)
    here = hub_name() if on_hub else at
    if not here:
        raise Stop(f"No computer says it runs {project}")
    return here, [n for n in names if n != here]


def plan(project: str, to: str, update: bool = False, keep: bool = True) -> dict:
    """What would happen, changing nothing: {from, to, block, notes, facts, ...}."""
    from procmon import link
    here, others = computers_for(project)
    if link.excluded(to):
        raise Stop(f"{to} shows patient records, so nothing is ever moved there")
    if to not in others:
        raise Stop(f"{project} is already on {to}" if to == here else f"{to} isn't linked to procmon")
    a, b = Side(here), Side(to)
    if update:
        ready(b)
    for side in (a, b):
        try:
            side.ask("ping", wait=40)
        except Stop as e:
            raise Stop(f"procmon on {side.name} needs its Update first (Projects, Computers)" if "unknown" in str(e) else str(e)) from None
    facts = a.ask("facts", project=project)
    room = b.ask("room", project=project, folder=facts["folder"], ports=facts["ports"], schemas=facts["schemas"],
                 need=2 * (facts["bytes"] + facts["db_bytes"]), programs=sorted({x for r in facts["processes"] if (x := _program((r.get("script") or r)["command"]))}))
    block, notes = facts["block"] + room["block"], facts["notes"] + room["notes"]
    for r in facts["processes"]:
        needed = r["running"] or r["run_mode"] == "scheduled"
        try:
            translate(r["command"], facts["platform"], room["platform"], r.get("script"))
            if room["platform"] == "windows" and r.get("script"):
                notes.append(f"{r['name']}'s start script is converted for Windows")
        except Stop as e:
            (block if needed else notes).append(f"{r['name']}: {e}" + ("" if needed else ". It's stopped now, and stays stopped there"))
        program = _program((r.get("script") or r)["command"])
        if program in (room.get("missing") or []):
            if needed:
                block.append(f"{r['name']} needs {program}, which isn't installed on {to}")
            else:
                notes.append(f"{r['name']} is stopped now and stays stopped. To start it on {to}, install {program} there first")
    if room["platform"] != "darwin" and facts["mac_only"]:
        notes.append(f"its code uses things only a Mac has ({', '.join(facts['mac_only'])}), so check those parts after")
    if facts["outside_files"]:
        notes.append(f"these settings point at files outside the project, which don't travel: {', '.join(facts['outside_files'])}")
    from procmon import send_update
    if b.hub and (why := send_update.unsent(project)):
        block.append(why)
    host = service = new = None
    others, links = [], {}
    from procmon import hot
    if keep and hot.of(project).get("status") in ("on", "starting", "stopping"):
        block.append("it runs on two computers: turn hot/hot off first")
    if keep and (store_problem := store().ready()):
        block.append(store_problem)
    if facts["public_url"] or facts["links"]:
        try:
            t = tunnels()
            rules = t.rules()
            m = re.match(r"https://([^/:]+)/?$", facts["public_url"] or "")
            rule = next((r for r in rules if m and r["host"] == m[1]), None)
            if m and not rule:
                block.append(f"{m[1]} isn't on one of your tunnels, so its address can't follow it")
            elif rule:
                host, service, others = rule["host"], rule["service"], also(rules, rule)
                new = t.of(to, b.hub)
                if not new or not new["ok"]:
                    block.append(f"{to} has no working Cloudflare tunnel, so {host} couldn't reach it")
            same = {r["service"].rstrip("/").rsplit(":", 1)[-1]: "https://" + r["host"] for r in rules if rule is None or r["tunnel"] == rule["tunnel"]}
            links = {str(p): same[str(p)] for p in facts["links"] if str(p) in same}
        except Stop:
            raise
        except Exception as e:  # noqa: BLE001
            block.append(f"Cloudflare couldn't be asked about its address ({type(e).__name__})")
    lost = [str(p) for p in facts["links"] if str(p) not in links]
    if lost:
        notes.append(f"it talks to something on {here} at port {', '.join(lost)} that has no web address, and won't reach it from {to}")
    return {"project": project, "from": here, "to": to, "block": block, "notes": notes, "facts": facts, "host": host, "also": others, "service": service,
            "tunnel": new, "links": links, "ran": [r["name"] for r in facts["processes"] if r["running"] and r["run_mode"] != "scheduled"]}


def lives(project: str, at: str) -> None:
    """The hub's own rows for a project that went from one linked computer to another say where it is now."""
    if at == hub_name():
        return
    with _db() as db:
        for r in _project(db, project).processes:
            if r.moved_to:
                r.moved_to = at


def ready(side: Side) -> None:
    """The other procmon has to be this version: another one is updated first, the way its Update button does it."""
    from procmon import link
    if side.hub:
        return
    try:
        side.ask("ping", wait=60)
        st = next((x for x in link.statuses() if x["name"] == side.name), {})
        if st.get("version") == st.get("hub_version"):
            return
    except Stop as e:
        if "unknown" not in str(e):
            raise
    got = link.send(side.name, {"type": "update"}, timeout=120)
    if not got.get("ok") and "didn't answer" not in (got.get("error") or ""):     # its answer can get lost as it restarts (12/29): asked below
        raise Stop(f"procmon on {side.name} is another version and couldn't be updated: {got.get('error')}")
    end = time.time() + 420
    while time.time() < end:
        time.sleep(5)
        try:
            side.ask("ping", wait=30)
            return
        except Stop:
            continue
    raise Stop(f"procmon on {side.name} was updated but isn't answering yet")


def _state(mid: str) -> dict:
    return _read(DIR / f"{mid}.json")


def all_moves() -> list[dict]:
    return sorted((_read(p) for p in DIR.glob("*.json")), key=lambda m: m.get("started", 0), reverse=True) if DIR.is_dir() else []


def _public(m: dict) -> dict:
    return {k: m.get(k) for k in ("id", "project", "from", "to", "status", "steps", "error", "started", "finished", "downtime", "notes", "host", "kind")}


class Move:
    def __init__(self, state: dict):
        self.s = state

    def save(self, **more) -> None:
        self.s.update(more)
        _write(DIR / f"{self.s['id']}.json", self.s)

    def step(self, text: str) -> None:
        log.info("move %s: %s", self.s["project"], text)
        self.s["steps"].append({"at": time.time(), "text": text})
        self.save()

    def run(self) -> None:
        s = self.s
        a, b = Side(s["from"]), Side(s["to"])
        key = _read(_work(s["id"]) / "key.json").get("key")
        try:
            self.step(f"Checking {a.name} and {b.name}")
            p = plan(s["project"], s["to"], update=True)
            if p["block"]:
                raise Stop("; ".join(p["block"]))
            f = p["facts"]
            self.save(notes=p["notes"], host=p["host"], also=p["also"], service=p["service"], tunnel=p["tunnel"], ports=f["ports"], ran=p["ran"])
            common = {"mid": s["id"], "project": s["project"], "key": key}
            self.step(f"Copying {f['files']} files and its database to Harbor, encrypted. It keeps running on {a.name}.")
            sent = a.ask("pack", wait=7200, stage="prepare", schemas=f["schemas"], **common)
            self.step(f"Setting it up on {b.name}")
            b.ask("unpack", wait=7200, stage="prepare", pieces=sent["pieces"], origin=a.name, links=p["links"], **common)

            self.save(phase="switch", down_at=time.time())
            self.step(f"Stopping it on {a.name}")
            self.save(ran=sorted({*a.ask("park", wait=120, project=s["project"], to=b.name)["ran"], *p["ran"]}))
            self.step("Copying what changed since")
            sent = a.ask("pack", wait=7200, stage="final", schemas=f["schemas"], **common)
            b.ask("unpack", wait=7200, stage="final", pieces=sent["pieces"], origin=a.name, links=p["links"], **common)
            self.step(f"Starting it on {b.name}")
            self.save(phase="live")
            b.ask("live", wait=START_WAIT + 60, project=s["project"], start=s["ran"], ports=f["ports"])
            if s["host"]:
                self.step(f"Pointing {s['host']} at {b.name}")
                self.save(phase="address")
                self._point(tunnels(), s["tunnel"])
                self._answers()
            from procmon import send_update, standby
            send_update.moved(s["project"], b.hub, s["started"], a.hub)
            lives(s["project"], b.name)
            standby.after_move(s["project"], b.name)
            self.save(status="done", phase=None, finished=time.time(), downtime=round(time.time() - s["down_at"]))
            self.step(f"Done. It runs on {b.name} now. The copy on {a.name} is stopped and kept.")
        except Exception as e:  # noqa: BLE001
            why = str(e) if isinstance(e, Stop) else f"{type(e).__name__}"
            if not isinstance(e, Stop):
                log.exception("move %s", s["id"])
            self.back(why)

    def _point(self, t, to: dict) -> None:
        """Every address it has, to that computer's Cloudflare tunnel."""
        for host in [self.s["host"], *self.s.get("also", [])]:
            t.point(host, self.s["service"], to)

    def _answers(self) -> None:
        end, good = time.time() + 120, 0
        while time.time() < end:
            code = _http(f"https://{self.s['host']}/")
            good = good + 1 if code and code < 500 else 0
            if good >= 3:
                return
            time.sleep(2)
        raise Stop(f"{self.s['host']} doesn't answer from {self.s['to']}")

    def back(self, why: str) -> None:
        """Whatever had been switched goes back, and it starts where it was."""
        s = self.s
        phase = s.get("phase")
        if not phase:
            self.save(status="failed", error=why, finished=time.time())
            self.step(f"Not moved: {why}. It never stopped running on {s['from']}.")
            return
        a, b, trouble = Side(s["from"]), Side(s["to"]), []
        self.step(f"{why}. Going back to {s['from']}.")

        def attempt(fn):
            try:
                fn()
            except Exception as e:  # noqa: BLE001
                trouble.append(str(e) if isinstance(e, Stop) else type(e).__name__)
        if phase in ("live", "address"):
            attempt(lambda: b.ask("park", wait=180, project=s["project"], to=a.name))
        if phase == "address":
            def address():
                t = tunnels()
                self._point(t, t.of(a.name, a.hub))
            attempt(address)
        attempt(lambda: a.ask("live", wait=START_WAIT + 60, project=s["project"], start=s["ran"], ports=s["ports"]))
        self.save(status="failed" if trouble else "back", error=why, phase=None, finished=time.time(), downtime=round(time.time() - s["down_at"]))
        self.step(f"It needs a look: {'; '.join(trouble)}" if trouble else f"It runs on {a.name} again, as before.")


def begin(project: str, to: str) -> dict:
    with _lock:
        from procmon import send_update
        if any(m.get("status") == "running" for m in all_moves()):
            raise Stop("Another project is being moved right now")
        if send_update._busy.locked():
            raise Stop("An update or a standby copy is being sent right now: try again in a minute")
        here, others = computers_for(project)
        if to not in others:
            raise Stop(f"{to} can't take it")
        mid = datetime.now().strftime("%m%d%H%M%S-") + secrets.token_hex(3)
        safe = re.sub(r"[^A-Za-z0-9_-]+", "-", project).strip("-_") or "project"
        s = {"id": mid, "project": project, "from": here, "to": to, "status": "running", "phase": None, "steps": [], "started": time.time(),
             "kept": f"{safe} {datetime.now():%Y-%m-%d %H.%M.%S} to {re.sub(r'[^A-Za-z0-9_-]+', '-', to)}"}
        _write(_work(mid) / "key.json", {"project": project, "key": os.urandom(32).hex()})
        m = Move(s)
        m.save()
    threading.Thread(target=m.run, daemon=True, name="move").start()
    return s


def watch(app) -> None:
    """In the running procmon only: a move cut off by a restart goes back, and `procmon.move start` is picked up."""
    global _app
    _app = app
    time.sleep(20)
    from procmon import standby
    for m in all_moves():
        if m.get("status") == "running":
            (standby.Switch if m.get("kind") == "switch" else Move)(m).back("procmon restarted in the middle of the move")
    from procmon import send_update
    threading.Thread(target=send_update.watch, daemon=True, name="send-update-watch").start()
    from procmon import hot
    hot.start()
    hot.resume()
    standby.start()
    asked = DIR / "asked"
    while True:
        for f in sorted(asked.glob("*.json")) if asked.is_dir() else []:
            got = _read(f)
            f.unlink()
            try:
                begin(got["project"], got["to"])
            except (Stop, KeyError) as e:
                log.warning("move asked for %s: %s", got.get("project"), e)
                now = time.time()
                _write(DIR / f"{f.stem}.json", {"id": f.stem, "project": got.get("project"), "from": "", "to": got.get("to"), "status": "failed",
                                                "steps": [], "error": str(e), "started": now, "finished": now})
        time.sleep(3)


# ---- routes ----

@bp.route("/node-link/move/<mid>/<stage>/<int:n>", methods=["GET", "PUT"])
def piece(mid, stage, n):
    from procmon import link
    name = link._linked_name()
    if not name:
        return jsonify({"error": "bad token"}), 401
    from procmon import standby
    m = (standby.lane(mid) or _state(mid)) if re.fullmatch(r"[a-z0-9-]{6,40}", mid) else {}
    if m.get("status") != "running" or stage not in ("prepare", "final") or n > 9999 or name != (m["from"] if request.method == "PUT" else m["to"]):
        return jsonify({"error": "not part of a move"}), 403
    try:
        if request.method == "GET":
            return Response(shelf(mid).get(m["kept"], f"{stage}-{n:03d}"), mimetype="application/octet-stream")
        if (request.content_length or 0) > PIECE + 1024:
            return jsonify({"error": "too big"}), 413
        shelf(mid).put(m["kept"], f"{stage}-{n:03d}", request.get_data(cache=False))
        return jsonify({"ok": True})
    except Stop as e:
        return jsonify({"error": str(e)}), 502


def register(app) -> None:
    global _app
    from procmon.auth import login_required
    _app = _app or app
    if _routes:                                 # procmon runs as __main__, and its own modules import procmon.app a second time
        app.register_blueprint(bp)
        return
    _routes.append(True)

    def answer(fn):
        try:
            return jsonify({"ok": True, **fn()})
        except Stop as e:
            return jsonify({"ok": False, "error": str(e)}), 409

    def options(project):
        def go():
            from procmon import link
            here, others = computers_for(project)
            on = {s["name"]: s["ok"] for s in link.statuses()}
            last = next((m for m in all_moves() if m.get("project") == project), None)
            return {"from": here, "computers": [{"name": n, "online": True} for n in others if n == hub_name() or on.get(n)],
                    "stays": project in STAY, "move": _public(last) if last else None}
        return answer(go)

    def check():
        b = request.get_json(silent=True) or {}

        def go():
            p = plan(str(b.get("project")), str(b.get("to")))
            f = p["facts"]
            return {**{k: p[k] for k in ("project", "from", "to", "block", "notes", "host")}, "files": f["files"], "bytes": f["bytes"],
                    "db_bytes": f["db_bytes"], "schemas": f["schemas"]}
        return answer(go)

    def start():
        b = request.get_json(silent=True) or {}
        return answer(lambda: {"move": _public(begin(str(b.get("project")), str(b.get("to"))))})

    def show(mid):
        m = _state(mid) if re.fullmatch(r"[a-z0-9-]{6,40}", mid) else {}
        return (jsonify({"ok": True, "move": _public(m)}) if m else (jsonify({"ok": False, "error": "No such move"}), 404))

    for rule, fn, method in (("/api/move/options/<project>", options, "GET"), ("/api/move/check", check, "POST"),
                             ("/api/move/start", start, "POST"), ("/api/move/<mid>", show, "GET")):
        bp.add_url_rule(rule, "move_" + fn.__name__, login_required(fn), methods=[method])
    from procmon import send_update
    send_update.routes(bp, login_required)
    from procmon import standby
    standby.routes(bp, login_required, answer)
    app.register_blueprint(bp)


def main(argv: list[str]) -> int:
    if argv[:1] == ["show"]:
        for m in all_moves()[:5]:
            print(f"{m['id']}  {m['project']}: {m['from']} -> {m['to']}  {m['status']}" + (f"  down {m['downtime']} s" if m.get("downtime") else ""))
            for x in m["steps"]:
                print("   ", datetime.fromtimestamp(x["at"]).strftime("%H:%M:%S"), x["text"])
            if m.get("error"):
                print("    !", m["error"])
        return 0
    if len(argv) == 3 and argv[0] == "start":
        name = datetime.now().strftime("%m%d%H%M%S-") + "ask"
        _write(DIR / "asked" / f"{name}.json", {"project": argv[1], "to": argv[2]})
        print("asked; see: python3.11 -m procmon.move show")
        return 0
    print(__doc__ or "python3.11 -m procmon.move start PROJECT MACHINE | show")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
