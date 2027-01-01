"""Hot/hot: a project with a standby (standby.py) runs on both computers at once, and visitors go to whichever one works. Asked 12/30:
"also build in hot/hot", and "yes" to a private connection to the main computer's database and a tunnel both computers share.

    visitor -> Cloudflare -> the project's own tunnel -> cloudflared on the main computer   -> the app there -> the database there
                                                      -> cloudflared on the second computer -> the app there -> door -> that same database

On each computer one small program (`python -m procmon.hot run PROJECT`, started and kept up by procmon there) asks its app and the
database every few seconds. While either doesn't answer, it takes its own cloudflared down, so Cloudflare sends everyone to the other.
Cloudflare picks who goes where (mostly the nearest); it isn't an even split.

The door: Postgres itself is never on the internet. The second computer's program listens on 127.0.0.1 there and carries each
conversation over an encrypted websocket, with a key, through the main computer's own tunnel to the program there. That one lets
through one database user only, made for this, which reaches the project's own tables and nothing else. The hub keeps neither key.

There's one database, so nothing can disagree; but if the main computer dies it goes with it. The copy every few minutes keeps running
underneath for that: Switch, as with any standby, which also ends hot/hot.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil

from procmon import machine, move
from procmon.move import Side, Stop

log = logging.getLogger("procmon.hot")

EVERY = 3                       # seconds between looks at the app
MISSES = 2                      # looks in a row that must fail before it's taken out
QUIET = 120                     # seconds one side is out before a message
MAX_OPEN = 60                   # conversations at once through a door
CANCEL, SSL, GSS = 80877102, 80877103, 80877104
ENV_NAME = re.compile(r"""environ(?:\.get\(|\[)\s*["'](\w+)["']\s*(?:,\s*["'](postgres[^"']+)["'])?""")


# ============================================================================ on either computer

def _dir() -> Path:
    return move.DIR / "hot"


def _conf(project: str) -> Path:
    if not re.fullmatch(r"[\w.-]{1,80}", project):
        raise Stop("bad project name")
    return _dir() / f"{project}.json"


def _status(project: str) -> Path:
    return _dir() / f"{project}.status"


MOST_OUT = 60


def _out(project: str) -> bool:
    """Asked to stay out of the tunnel until a time, a minute at most (tests/failover_live.py): a file only this user can write. The
    program does it itself, because Windows lets no other logon end its connector (12/30: "Access is denied", 91 times)."""
    try:
        return 0 < float((_dir() / f"{project}.out").read_text().strip().lstrip("\ufeff")) - time.time() <= MOST_OUT
    except (OSError, ValueError):
        return False


def cloudflared() -> str | None:
    exe = "cloudflared.exe" if os.name == "nt" else "cloudflared"
    spots = [os.environ.get("PROCMON_CLOUDFLARED"), shutil.which("cloudflared"), Path.home() / ".local/bin" / exe, f"/opt/homebrew/bin/{exe}",
             f"/usr/local/bin/{exe}", Path(os.environ.get("LOCALAPPDATA", "")) / "procmon-node" / exe if os.name == "nt" else None]
    return next((str(p) for p in spots if p and os.path.isfile(p)), None)


def _alive(who: list | None) -> psutil.Process | None:
    try:
        p = psutil.Process(who[0])
        return p if abs(p.create_time() - who[1]) < 2 and p.status() != psutil.STATUS_ZOMBIE else None
    except (psutil.Error, TypeError, IndexError):
        return None


def _who(pid: int) -> list:
    return [pid, psutil.Process(pid).create_time()]


def _end(who: list | None) -> None:
    """That program and everything it started."""
    p = _alive(who)
    if not p:
        return
    try:
        every = [p, *p.children(recursive=True)]
    except psutil.Error:
        every = [p]
    for q in every:
        try:
            q.terminate()
        except psutil.Error:
            pass
    for q in psutil.wait_procs(every, timeout=8)[1]:
        try:
            q.kill()
        except psutil.Error:
            pass


def _stop_all(project: str) -> None:
    # The program first and by itself, so it takes its own parts down. Told to stop together with them, a busy one started a new
    # connector in its last second and left it behind (seen in the test, 12/30).
    said, kids = move._read(_status(project)), []
    p = _alive(said.get("runner"))
    if p:
        try:
            kids = [[q.pid, q.create_time()] for q in p.children(recursive=True)]
            p.terminate()
            p.wait(20)
        except psutil.TimeoutExpired:
            try:
                kids += [[q.pid, q.create_time()] for q in p.children(recursive=True)]
            except psutil.Error:
                pass
            _end(said["runner"])
        except psutil.AccessDenied:                     # Windows: started before procmon was, in another logon. It ends by itself
            try:                                        # once its settings are gone (Runner.run)
                p.wait(40)
            except psutil.Error:
                pass
        except psutil.Error:
            pass
    now = move._read(_status(project))
    for who in [*kids, said.get("connector"), now.get("connector"), *(said.get("app") or []), *(now.get("app") or [])]:
        _end(who)


def stop_local(project: str) -> bool:
    """Ends this computer's part. The database user goes too, where there is one."""
    c = move._read(_conf(project))
    if not c:
        return False
    _conf(project).unlink(missing_ok=True)              # first, so it isn't started again
    _stop_all(project)
    _status(project).unlink(missing_ok=True)
    if c["part"] == "main":
        _no_user(c["user"])
    return True


def _no_user(user: str) -> None:
    if re.fullmatch(r"hot_[a-z0-9_]+", user) and move._sql("SELECT 1 FROM pg_roles WHERE rolname=:u", u=user):
        me = move._sql("SELECT current_user")[0][0]
        move._sql(f'REASSIGN OWNED BY "{user}" TO "{me}"')     # a table an update made through the door stays
        move._sql(f'DROP OWNED BY "{user}"')
        move._sql(f'DROP ROLE "{user}"')


def _user(schema: str) -> str:
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", schema):
        raise Stop("its schema has a name that can't be used")
    user = f"hot_{schema}"[:60]
    _no_user(user)
    dbname = move._sql("SELECT current_database()")[0][0]
    for q in (f'CREATE ROLE "{user}" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION CONNECTION LIMIT 60',
              f'GRANT CREATE ON DATABASE "{dbname}" TO "{user}"',            # "CREATE SCHEMA IF NOT EXISTS" asks for it even when it's there
              f'GRANT ALL ON SCHEMA "{schema}" TO "{user}"',
              f'GRANT ALL ON ALL TABLES IN SCHEMA "{schema}" TO "{user}"',
              f'GRANT ALL ON ALL SEQUENCES IN SCHEMA "{schema}" TO "{user}"',
              f'GRANT ALL ON ALL FUNCTIONS IN SCHEMA "{schema}" TO "{user}"',
              f'ALTER DEFAULT PRIVILEGES IN SCHEMA "{schema}" GRANT ALL ON TABLES TO "{user}"',
              f'ALTER DEFAULT PRIVILEGES IN SCHEMA "{schema}" GRANT ALL ON SEQUENCES TO "{user}"'):
        move._sql(q)
    return user


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _db_names(folder: str, text: str) -> list[str]:
    """The settings that hold the address of its database."""
    env = move._env(folder)
    local = lambda v: (m := machine._PG_URL.match(v or "")) and m.group(3).lower() in machine._LOCAL  # noqa: E731
    used = ENV_NAME.findall(text)
    return sorted({k for k, v in used if local(env.get(k) or v)})


def _http(url: str) -> int | None:
    return move._http(url)


# ---- what the hub asks for (move.py's OPS) ----

def op_hot_facts(project: str, main: bool, **_) -> dict:
    block, notes, names = [], [], []
    if not cloudflared():
        block.append(f"cloudflared isn't on {machine.name()}")
    if main:
        f = move.op_facts(project)
        block += f["block"]
        if any(r["run_mode"] == "scheduled" for r in f["processes"]):
            block.append("it has scheduled jobs, which would be done twice")
        if f["sqlite"]:
            block.append(f"it keeps data in a file ({f['sqlite'][0]}), and each computer would have its own")
        if len(f["schemas"]) != 1:
            block.append("it has no Postgres tables of its own that both could share")
        if not f["ports"]:
            block.append("it has no web address on its computer")
        folder = os.path.join(machine.root(), f["folder"])
        text = move._source_text(folder)
        names = _db_names(folder, text)
        if f["schemas"] and not names:
            block.append("its code doesn't take its database's address from a setting, so the second one couldn't be pointed at it")
        if re.search(r"\b(apscheduler|BackgroundScheduler|import schedule)\b", text):
            block.append("it does work by itself at set times, which would be done twice")
        elif re.search(r"threading\.Thread\(|\bThread\(target", text):
            notes.append("it does some work in the background, which each of the two does for itself")
        if re.search(r"""open\([^)\n]*,\s*["'][wax]b?["']|\.write_(text|bytes)\(""", text):
            notes.append("its code writes files: a file saved on one computer isn't on the other")
        return {"block": block, "notes": notes, "names": names, "schemas": f["schemas"], "ports": f["ports"],
                "ran": [r["name"] for r in f["processes"] if r["running"]]}
    return {"block": block, "notes": notes}


def op_hot_main(project: str, schema: str, port: int, token: str, key_hash: str, **_) -> dict:
    """The main computer's part: its database user, the door, and its end of the tunnel."""
    stop_local(project)
    user = _user(schema)
    door = _free_port()
    move._write(_conf(project), {"part": "main", "project": project, "port": port, "token": token, "door": door, "key_hash": key_hash, "user": user})
    keep()
    return {"door": door, "user": user}


def op_hot_second(project: str, port: int, token: str, key: str, url: str, user: str, names: list, start: list, **_) -> dict:
    """The second computer's part: the app here, on the main computer's database."""
    stop_local(project)
    with move._db() as db:
        rows = move._project(db, project).processes
        if any(not r.moved_to for r in rows):
            raise Stop(f"{project} runs on {machine.name()} by itself")
        run = [{"id": str(r.id), "command": r.command, "working_dir": r.working_dir, "env_vars": r.env_vars or {}} for r in rows if r.name in start]
    move._write(_conf(project), {"part": "second", "project": project, "port": int(os.environ.get("PROCMON_HOT_TEST_PORT") or port), "token": token,
                                 "door": _free_port(), "key": key, "url": url, "user": user, "names": names, "run": run})
    keep()
    return {}


def op_hot_state(project: str, **_) -> dict:
    if not _conf(project).exists():
        return {"on": False, "well": False, "why": f"not set up on {machine.name()}"}
    s = move._read(_status(project))
    if not _alive(s.get("runner")) or time.time() - s.get("at", 0) > 60:
        return {"on": True, "well": False, "why": f"starting on {machine.name()}"}
    return {"on": True, "well": bool(s.get("in")), "why": s.get("why") or ""}


def op_hot_off(project: str, **_) -> dict:
    return {"was": stop_local(project)}


OPS = {f.__name__[3:]: f for f in (op_hot_facts, op_hot_main, op_hot_second, op_hot_state, op_hot_off)}


def changed(project: str) -> None:
    """New files arrived for the copy that runs here (standby.py's copy): the program restarts the app."""
    if _conf(project).exists():
        (_dir() / f"{project}.new").write_text(str(time.time()))


_keeping = threading.Lock()


def keep() -> None:
    """Every project set up here has its program running."""
    if not _dir().is_dir():
        return
    with _keeping:
        for f in _dir().glob("*.json"):
            project = f.stem
            if _alive(move._read(_status(project)).get("runner")):
                continue
            from procmon.process_manager import _popen_group_kwargs
            _stop_all(project)                          # what an ended one left behind
            os.makedirs(machine.log_dir(), exist_ok=True)
            with open(os.path.join(machine.log_dir(), f"hot-{project}.log"), "a") as out:
                p = subprocess.Popen([sys.executable, "-m", "procmon.hot", "run", project], cwd=Path(__file__).resolve().parents[1],
                                     stdin=subprocess.DEVNULL, stdout=out, stderr=out, **_popen_group_kwargs())
            threading.Thread(target=p.wait, daemon=True).start()        # so an ended one isn't left as a zombie
            move._write(_status(project), {"runner": _who(p.pid), "at": time.time()})
            log.info("hot/hot: started %s", project)


def start() -> None:
    def loop():
        while True:
            try:
                keep()
            except Exception:  # noqa: BLE001
                log.exception("hot/hot")
            time.sleep(10)
    threading.Thread(target=loop, daemon=True, name="hot-keep").start()


# ============================================================================ the program on each computer

class Refused(Exception):
    pass


def _error(text: str) -> bytes:
    """Postgres's own way of saying no, so the app over there shows the reason."""
    body = b"SFATAL\0VFATAL\0C28000\0M" + text.encode() + b"\0\0"
    return b"E" + struct.pack("!I", len(body) + 4) + body


def _login(packet: bytes, user: str) -> None:
    code = struct.unpack("!I", packet[4:8])[0]
    if code == CANCEL:                                  # stops a query, only with the secret the database gave that same program
        return
    if code >> 16 != 3:
        raise Refused("This door is only for Postgres.")
    parts = packet[8:].split(b"\0")
    said = [(k, v) for k, v in zip(parts[0::2], parts[1::2]) if k]
    if [v for k, v in said if k == b"user"] != [user.encode()] or any(k == b"replication" for k, _ in said):
        raise Refused("Only this project's own user can come through this door.")


async def _first(ws, user: str) -> bytes:
    """Reads the login, whole, and checks it. The line is encrypted already, so an ask for SSL gets "no"."""
    got = b""
    while True:
        while len(got) >= 8:
            size, code = struct.unpack("!II", got[:8])
            if not 8 <= size <= 10_000:
                raise Refused("This door is only for Postgres.")
            if len(got) < size:
                break
            if code not in (SSL, GSS):
                _login(got[:size], user)
                return got
            if len(got) > size:
                raise Refused("That came before the answer.")
            got = b""
            await ws.send(b"N")
        data = await ws.recv()
        if not isinstance(data, bytes):
            raise Refused("This door is only for Postgres.")
        got += data


async def _both(ws, reader, writer) -> None:
    """Carries both ways until either end is done."""
    async def out():
        while data := await reader.read(65536):
            await ws.send(data)

    async def back():
        async for msg in ws:
            if not isinstance(msg, bytes):
                return
            writer.write(msg)
            await writer.drain()
    tasks = [asyncio.create_task(out()), asyncio.create_task(back())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _postgres() -> tuple[str, int]:
    m = machine._PG_URL.match(move._db_url())
    return m.group(3).strip("[]") or "127.0.0.1", int(m.group(4) or 5432)


async def serve_door(c: dict):
    """On the main computer: from the tunnel to the database here."""
    from websockets.asyncio.server import serve
    from websockets.exceptions import ConnectionClosed
    count = [0]

    def guard(conn, request):
        key = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if not hmac.compare_digest(hashlib.sha256(key.encode()).hexdigest(), c["key_hash"]):
            return conn.respond(401, "no\n")
        if count[0] >= MAX_OPEN:
            return conn.respond(429, "too many at once\n")
        return None

    async def one(ws):
        count[0] += 1
        writer = None
        try:
            try:
                first = await asyncio.wait_for(_first(ws, c["user"]), 20)
                reader, writer = await asyncio.wait_for(asyncio.open_connection(*_postgres()), 10)
            except Refused as e:
                print(f"door: refused: {e}", flush=True)
                await ws.send(_error(str(e)))
                return
            except OSError:
                await ws.send(_error("The database isn't answering on the main computer."))
                return
            writer.write(first)
            await writer.drain()
            await _both(ws, reader, writer)
        except (ConnectionClosed, ConnectionError, asyncio.TimeoutError):
            pass
        finally:
            count[0] -= 1
            if writer:
                writer.close()
    return await serve(one, "127.0.0.1", c["door"], process_request=guard, compression=None, max_size=1 << 20, ping_interval=20, ping_timeout=20)


async def open_door(c: dict):
    """On the second computer: from 127.0.0.1 here to the main computer's door."""
    from websockets.asyncio.client import connect
    from websockets.exceptions import WebSocketException

    async def one(reader, writer):
        try:
            async with connect(c["url"], additional_headers={"Authorization": f"Bearer {c['key']}"}, user_agent_header="procmon-node/1.0",
                               compression=None, max_size=1 << 20, open_timeout=15, ping_interval=20, ping_timeout=20) as ws:
                await _both(ws, reader, writer)
        except (WebSocketException, OSError, asyncio.TimeoutError) as e:
            print(f"door: can't get through: {type(e).__name__}", flush=True)
        finally:
            writer.close()
    return await asyncio.start_server(one, "127.0.0.1", c["door"])


def _url(c: dict, host: str, port: int) -> str:
    m = machine._PG_URL.match(move._db_url())
    return f"postgresql://{c['user']}@{host}:{port}{m.group(5)}"


class Runner:
    def __init__(self, project: str):
        self.project, self.c = project, move._read(_conf(project))
        self.connector = None
        self.apps: list[subprocess.Popen] = []
        self.app_since = 0.0
        self.db = None
        self.why, self.bad, self.good = "starting", 0, 0

    # ---- its parts
    def run_app(self) -> None:
        from procmon import ai_env
        from procmon import process_manager as pm
        if self.c["part"] != "second":
            return
        self.end_app()
        for r in self.c["run"]:
            command, folder, extra = machine.expand(r["command"]), machine.expand(r["working_dir"]), r["env_vars"]
            env = {**pm._child_base_env(extra), **extra, **machine.env_for(command, folder, extra), **ai_env.env_for(r["id"], extra)}
            names = move._env(folder) if folder else {}
            for k in self.c["names"]:                   # the main computer's database, in the words this setting had
                m = machine._PG_URL.match(env.get(k) or names.get(k) or "")
                env[k] = (m.group(1) if m else "postgresql://") + _url(self.c, "127.0.0.1", self.c["door"]).split("://", 1)[1]
                if m:
                    env[k] = env[k].rsplit("/", 1)[0] + m.group(5)
            self.apps.append(subprocess.Popen(command, shell=True, cwd=folder or None, env=env, stdin=subprocess.DEVNULL, **pm._popen_group_kwargs()))
        self.app_since = time.time()

    def end_app(self) -> None:
        for p in self.apps:
            if p.poll() is None:
                _end(_who(p.pid))
            p.poll()
        self.apps = []

    def join(self) -> None:
        if self.connector and self.connector.poll() is None:
            return
        flags = {"creationflags": 0x08000000} if os.name == "nt" else {}
        self.connector = subprocess.Popen([cloudflared(), "tunnel", "--no-autoupdate", "run"], env={**os.environ, "TUNNEL_TOKEN": self.c["token"]},
                                          stdin=subprocess.DEVNULL, **flags)
        print("in the tunnel", flush=True)

    def leave(self) -> None:
        if self.connector and self.connector.poll() is None:
            print(f"out of the tunnel: {self.why}", flush=True)
            _end(_who(self.connector.pid))
            self.connector.poll()
        self.connector = None

    # ---- is it well
    def _ask_db(self) -> None:
        import psycopg2
        if self.db is None:
            host, port = _postgres() if self.c["part"] == "main" else ("127.0.0.1", self.c["door"])
            self.db = psycopg2.connect(_url(self.c, host, port), connect_timeout=10)
            self.db.autocommit = True
        with self.db.cursor() as q:
            q.execute("SELECT 1")

    def _own_db(self) -> bool:
        """The app here talks to this computer's own database: what it saved would be lost, so it must never serve anyone."""
        host, port = _postgres()
        for p in self.apps:
            try:
                top = psutil.Process(p.pid)
                for q in [top, *top.children(recursive=True)]:
                    if any(x.raddr and x.raddr.port == port for x in getattr(q, "net_connections", None)(kind="tcp")):
                        return True
            except (psutil.Error, OSError, TypeError):
                continue
        return False

    async def look(self) -> str:
        if self.c["part"] == "second" and any(p.poll() is not None for p in self.apps):
            if time.time() - self.app_since > 20:
                self.run_app()
            return "the app stopped"
        try:
            await asyncio.wait_for(asyncio.to_thread(self._ask_db), 12)
        except Exception as e:  # noqa: BLE001
            self.db = None
            print(f"database: {type(e).__name__}", flush=True)
            return "it can't reach the database"
        if self.c["part"] == "second" and await asyncio.to_thread(self._own_db):
            return f"it uses {machine.name()}'s own database"
        code = await asyncio.to_thread(_http, f"http://127.0.0.1:{self.c['port']}/")
        return "" if code and code < 500 else "the app answers with an error" if code else "the app doesn't answer"

    def say(self) -> None:
        def who(p):
            try:
                return _who(p.pid) if p and p.poll() is None else None
            except psutil.Error:
                return None
        said = {"runner": _who(os.getpid()), "at": time.time(), "in": bool(self.connector and self.connector.poll() is None),
                "why": self.why, "out": True, "connector": who(self.connector), "app": [w for p in self.apps if (w := who(p))]}
        try:
            move._write(_status(self.project), said)
        except OSError as e:                            # a note for procmon, written again in a moment: never worth ending the site for
            print(f"status not written: {e}", flush=True)

    async def run(self) -> None:
        self.say()
        stop = asyncio.Event()
        if os.name != "nt":
            for s in (signal.SIGTERM, signal.SIGINT):
                asyncio.get_running_loop().add_signal_handler(s, stop.set)
        door = await (serve_door if self.c["part"] == "main" else open_door)(self.c)
        new = _dir() / f"{self.project}.new"
        new.unlink(missing_ok=True)
        await asyncio.to_thread(self.run_app)
        try:
            while not stop.is_set() and _conf(self.project).exists():
                if self.c["part"] == "second" and new.exists():
                    new.unlink(missing_ok=True)
                    self.why = "new code: the app restarts"
                    await asyncio.to_thread(self.leave)
                    self.say()
                    await asyncio.to_thread(self.run_app)
                out = _out(self.project)
                why = "taken out for a moment, for a test" if out else await self.look()
                if stop.is_set() or not _conf(self.project).exists():
                    break                               # told to stop meanwhile: nothing is started anymore
                self.bad, self.good = (self.bad + 1, 0) if why else (0, self.good + 1)
                if not why:
                    self.why = ""
                    self.join()
                elif out or self.bad >= MISSES or not self.connector:
                    self.why = why
                    await asyncio.to_thread(self.leave)
                self.say()
                try:
                    await asyncio.wait_for(stop.wait(), EVERY)
                except asyncio.TimeoutError:
                    pass
        finally:
            self.why = "stopping"
            self.leave()
            self.end_app()
            door.close()


# ============================================================================ on the hub

def _mine(project: str, **more) -> dict:
    from procmon import standby
    h = {**(standby.get(project).get("hot") or {}), **more}
    standby._keep(project, hot=h)
    return h


def of(project: str) -> dict:
    from procmon import standby
    return standby.get(project).get("hot") or {}


def check(project: str) -> dict:
    """What's in the way, changing nothing."""
    from procmon import standby
    s = standby.get(project)
    if not s:
        raise Stop("Choose a standby first: that's the second computer")
    if of(project).get("status") in ("on", "starting"):
        raise Stop(f"{project} already runs on both")
    if s.get("fence") or s.get("down_since") or not s.get("ready"):
        raise Stop(f"{s['to']} needs a full, fresh copy first")
    if not s.get("host"):
        raise Stop(f"{project} has no web address, so there's nothing to share out")
    a, b = Side(s["from"]), Side(s["to"])
    for side in (a, b):
        move.ready(side)
    fa, fb = a.ask("hot_facts", project=project, main=True), b.ask("hot_facts", project=project, main=False)
    return {"from": a.name, "to": b.name, "block": list(dict.fromkeys(fa["block"] + fb["block"])), "notes": fa["notes"], "facts": fa}


def turn_on(project: str) -> None:
    """Starts it; its page follows along."""
    from procmon import send_update, standby
    standby._busy_move()
    if not standby.get(project):
        raise Stop("Choose a standby first: that's the second computer")
    if of(project).get("status") in ("on", "starting", "stopping"):
        raise Stop("It's already on, or on its way")
    if not send_update._busy.acquire(timeout=1):
        raise Stop("A copy or an update is being sent right now: try again in a minute")
    _mine(project, status="starting", step="Checking both computers", error=None, started=time.time(), told=None, sides={}, pointed=False)

    def go():
        try:
            _on(project)
        except Exception as e:  # noqa: BLE001
            why = str(e) if isinstance(e, Stop) else type(e).__name__
            if not isinstance(e, Stop):
                log.exception("hot/hot for %s", project)
            left = clean(project, linger=bool(of(project).get("pointed")))
            _mine(project, status="failed", step=None, error=why + (f". Left over: {left}" if left else ""))
        finally:
            send_update._busy.release()
    threading.Thread(target=go, daemon=True, name="hot-on").start()


def _on(project: str) -> None:
    from procmon import standby
    s = standby.get(project)
    p = check_again(project)
    if p["block"]:
        raise Stop("; ".join(p["block"]))
    f = p["facts"]
    a, b, t = Side(s["from"]), Side(s["to"]), move.tunnels()
    rule = next((r for r in t.rules() if r["host"] == s["host"]), None)
    home = t.of(a.name, a.hub)
    if not rule or not home or not home["ok"]:
        raise Stop(f"{a.name}'s Cloudflare tunnel isn't working")
    also = move.also(t.rules(), rule)
    _mine(project, step="Making a tunnel both computers share")
    shared = t.make(f"hot-{project}")
    _mine(project, tunnel={k: shared[k] for k in ("acct", "id", "name")}, service=rule["service"], also=also)
    key = secrets.token_urlsafe(32)
    _mine(project, step=f"Setting up {a.name}")
    got = a.ask("hot_main", wait=120, project=project, schema=f["schemas"][0], port=f["ports"][0], token=shared["token"],
                key_hash=hashlib.sha256(key.encode()).hexdigest())
    host = t.door_name(project, s["host"])
    _mine(project, door=host, step=f"Opening the private connection to {a.name}'s database")
    url = t.open_door(host, got["door"], home)
    _mine(project, step=f"Starting it on {b.name}")
    b.ask("hot_second", wait=120, project=project, port=f["ports"][0], token=shared["token"], key=key, url=url, user=got["user"], names=f["names"],
          start=f["ran"])
    end, said = time.time() + WAIT, {}
    while True:
        for side in (a, b):
            said[side.name] = side.ask("hot_state", wait=40, project=project)
        if all(x["well"] for x in said.values()) and t.connectors(shared) >= 2:
            break
        if time.time() > end:
            raise Stop("; ".join(f"{n}: {x['why']}" for n, x in said.items() if not x["well"]) or "Cloudflare doesn't see both computers yet")
        time.sleep(3)
    _mine(project, step=f"Pointing {s['host']} at both", pointed=True)
    for h in [s["host"], *also]:
        t.point(h, rule["service"], shared, keep=home["id"])        # the main one's own rule stays while both run: it's right either way
    _reaches(s["host"])
    _mine(project, status="on", step=None, since=time.time(), sides={n: {"ok": True, "why": ""} for n in said})


WAIT = 240
LINGER = 360                    # seconds the shared tunnel stays up after the address left it (see Tunnels.point)


def check_again(project: str) -> dict:
    """check, for the one that is being turned on."""
    h = of(project)
    from procmon import standby
    standby._keep(project, hot={})
    try:
        return check(project)
    finally:
        standby._keep(project, hot=h)


def _reaches(host: str) -> None:
    end, good = time.time() + 120, 0
    while time.time() < end:
        code = move._http(f"https://{host}/")
        good = good + 1 if code and code < 500 else 0
        if good >= 3:
            return
        time.sleep(2)
    raise Stop(f"{host} doesn't answer through the shared tunnel")


def clean(project: str, linger: bool = False) -> str:
    """Takes everything down again: the address back to the main computer first (unless a switch already took it), then both programs,
    the door and the tunnel. Says what couldn't be. linger: both go on serving until nobody is sent to the shared tunnel anymore."""
    from procmon import standby
    s, h, left = standby.get(project), of(project), []

    def attempt(what, fn):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            log.warning("hot/hot %s: %s: %s", project, what, e if isinstance(e, Stop) else type(e).__name__)
            left.append(what)
    t = attempt("Cloudflare", move.tunnels)
    if t and h.get("tunnel"):
        def back():
            home = None
            for r in t.rules():
                if r["tunnel"] == h["tunnel"]["id"] and r["host"] != h.get("door"):
                    a = Side(s["from"])
                    home = home or t.of(a.name, a.hub)
                    t.point(r["host"], r["service"], home, keep=h["tunnel"]["id"])
            return home
        if attempt("its web address", back) and linger:
            _mine(project, step="One computer again. The shared tunnel stays up a few minutes, for visitors still on their way through it")
            time.sleep(LINGER)
    for name in {s["from"], s["to"]}:
        try:
            Side(name).ask("hot_off", wait=60, project=project)
        except Stop:                                    # told when it's back (look)
            owed = move._read(_dir() / "owed.txt")
            move._write(_dir() / "owed.txt", {**owed, name: sorted({*owed.get(name, []), project})})
    if t and h.get("door"):
        attempt("the door's address", lambda: t.shut_door(h["door"]))
    if t and h.get("tunnel"):
        attempt("the shared tunnel", lambda: t.drop(h["tunnel"]))
    standby._keep(project, hot={"tunnel": h["tunnel"], "door": h.get("door")} if left and h.get("tunnel") else {})
    return ", ".join(left)


def turn_off(project: str) -> dict:
    """Back to the main computer alone, with the standby as before. Its page follows along."""
    from procmon import send_update
    if of(project).get("status") != "on":
        raise Stop("It isn't on")
    if not send_update._busy.acquire(timeout=1):
        raise Stop("A copy or an update is being sent right now: try again in a minute")
    _mine(project, status="stopping", step="Going back to one computer")

    def go():
        try:
            left = clean(project, linger=True)
            if left:
                _mine(project, status="failed", error=f"it's off, but still to clean up in Cloudflare: {left}")
        except Exception:  # noqa: BLE001
            log.exception("hot/hot off for %s", project)
            _mine(project, status="failed", step=None, error="turning it off stopped halfway")
        finally:
            send_update._busy.release()
    threading.Thread(target=go, daemon=True, name="hot-off").start()
    return {}


_looked: dict[str, float] = {}


def look(on: set) -> None:
    """From standby.look: how both are doing, one message when one of them is out, and what a computer that was away still has to be told."""
    from procmon import standby
    owed = move._read(_dir() / "owed.txt")
    for name in [n for n in owed if n in on]:
        for project in list(owed[name]):
            s = standby.get(project)
            if of(project).get("status") not in ("on", "starting") or name not in (s.get("from"), s.get("to")):
                Side(name).ask("hot_off", wait=60, project=project)
            owed[name].remove(project)
        owed = {k: v for k, v in owed.items() if v}
        move._write(_dir() / "owed.txt", owed)
    for s in standby.everyone():
        h, project = s.get("hot") or {}, s["project"]
        if h.get("status") != "on" or time.time() - _looked.get(project, 0) < 30:
            continue
        _looked[project] = time.time()
        sides = {}
        for name in (s["from"], s["to"]):
            old = (h.get("sides") or {}).get(name) or {}
            try:
                got = Side(name).ask("hot_state", wait=25, project=project) if name in on else {"well": False, "why": f"{name} isn't checking in"}
            except Stop as e:
                got = {"well": False, "why": str(e)}
            sides[name] = {"ok": got["well"], "why": got["why"], "since": None if got["well"] else old.get("since") or time.time()}
        out = [n for n, x in sides.items() if not x["ok"]]
        told = h.get("told")
        if len(out) == 1 and time.time() - sides[out[0]]["since"] >= QUIET and told != out[0]:
            other = next(n for n in sides if n != out[0])
            standby._tell(f"{project} runs on one computer", f"{project} is up, on {other} only. {out[0]} is out: {sides[out[0]]['why']}. "
                          "It joins again by itself when it works.")
            told = out[0]
        elif not out and told:
            standby._tell(f"{project} runs on both again", f"{project} runs on {' and '.join(sides)} again.")
            told = None
        if of(project).get("status") == "on":
            _mine(project, sides=sides, told=told)


def public(h: dict) -> dict:
    return {"status": h.get("status") or "off", "step": h.get("step"), "error": h.get("error"),
            "sides": [{"name": n, "ok": x["ok"], "why": x.get("why") or ""} for n, x in (h.get("sides") or {}).items()]}


def resume() -> None:
    """After a restart of the hub: one that was cut off on its way on or off is taken down."""
    from procmon import standby
    for s in standby.everyone():
        if (s.get("hot") or {}).get("status") in ("starting", "stopping"):
            left = clean(s["project"])
            _mine(s["project"], status="failed", error="procmon restarted in the middle" + (f". Left over: {left}" if left else ""))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "run":
        asyncio.run(Runner(sys.argv[2]).run())
    else:
        sys.exit("python -m procmon.hot run PROJECT")
