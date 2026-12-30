"""The standby half of move_check (python3.11 -m procmon.tests.move_check standby): standby.py on three throwaway computers."""
import json
import os
import sqlite3
import time

import psycopg2

from procmon import computers, link, move, standby
from procmon import send_update as up


def run(m) -> None:
    T, check, toy, home, wait_for = m.T, m.check, m.toy, m.home, m.wait_for
    told = []
    standby._tell = lambda subject, text: told.append(text)
    standby._online = lambda: True

    def refuses(label, fn, why):
        try:
            fn()
            check(label, False)
        except move.Stop as e:
            check(label, why in str(e), e)

    def on(pg, sql):
        c = psycopg2.connect(host="127.0.0.1", port=pg, user="admin", dbname="postgres")
        try:
            q = c.cursor()
            q.execute(sql)
            return q.fetchall()
        finally:
            c.close()

    def copied():
        standby._keep("toy", tried_at=0)
        before = standby.get("toy").get("copied_at") or 0
        standby.copies()
        s = standby.get("toy")
        return s.get("ready") and (s.get("copied_at") or 0) > before

    def switched():
        s = standby.switch("toy")
        wait_for(lambda: move._state(s["id"])["status"] != "running", 120)
        return move._state(s["id"])

    # ---- choosing one
    o = standby.options("toy")
    check("offers every other computer that is on, never the hub", o["from"] == "hub" and sorted(o["computers"]) == ["other", "third"], o)
    refuses("the hub is never a standby", lambda: standby.check("toy", "hub"), "overwrite your work")
    refuses("nor one with patient records", lambda: standby.set_up("toy", "KVMDPROVIDER", 15), "patient")
    refuses("only the offered times", lambda: standby.set_up("toy", "other", 1), "minutes")
    lite = sqlite3.connect(home / "data/app.db")
    lite.execute("PRAGMA journal_mode=WAL")
    lite.execute("CREATE TABLE t(x)")
    lite.execute("INSERT INTO t VALUES ('one')")
    lite.commit()
    standby.set_up("toy", "other", 15)
    refuses("no switch before there's a copy", lambda: standby.switch("toy"), "no full copy")

    # ---- the copy
    check("first copy", copied(), standby.get("toy"))
    far = T / "other/toy"
    check("it keeps running on the hub, and is stopped on the standby", toy()["on"] == "hub" and
          on(m.pg_b, "SELECT moved_to, pid FROM procmon.processes WHERE name='server'") == [("hub", None)])
    check("files, settings and database are there", (far / "data/notes.txt").read_text() == "one" and f":{m.pg_b}/" in (far / ".env").read_text()
          and on(m.pg_b, "SELECT count(*) FROM toy.visits") == [(2,)])
    check("a SQLite file in use is copied whole", sqlite3.connect(far / "data/app.db").execute("SELECT x FROM t").fetchall() == [("one",)])
    check("nothing is left on the hub on its way", not list((move.DIR / "spool").glob("*/*")))
    sent = []
    put = standby.Spool.put
    standby.Spool.put = lambda self, f, n, d: (sent.append(d), put(self, f, n, d))[1]
    check("nothing changed: nothing is sent", copied() and not sent, len(sent))
    toy("/add")
    (home / "data/notes.txt").write_text("two")
    (home / "data/gone.txt").unlink()
    lite.execute("INSERT INTO t VALUES ('two')")
    lite.commit()
    check("only what changed is sent, encrypted", copied() and 0 < sum(map(len, sent)) < 400_000 and b"toy.visits" not in b"".join(sent), sum(map(len, sent)))
    check("and arrives", (far / "data/notes.txt").read_text() == "two" and not (far / "data/gone.txt").exists()
          and on(m.pg_b, "SELECT count(*) FROM toy.visits") == [(3,)]
          and sqlite3.connect(far / "data/app.db").execute("SELECT count(*) FROM t").fetchone() == (2,))
    ask = move.Side.ask

    def lost(self, op, wait=120, **a):
        if op == "unpack":
            raise move.Stop("the line dropped")
        return ask(self, op, wait, **a)
    (home / "data/late.txt").write_text("late")
    move.Side.ask = lost
    check("a copy that doesn't arrive is said", not copied() and "line dropped" in standby.get("toy")["error"])
    move.Side.ask = ask
    (home / "data/late2.txt").write_text("late2")
    (far / "data/stray.txt").write_text("x")
    check("the next one makes up for it", copied() and (far / "data/late.txt").read_text() == "late" and (far / "data/late2.txt").exists()
          and not (far / "data/stray.txt").exists() and not standby.get("toy")["error"], standby.get("toy"))
    check("pieces are closed between copies", standby.lane(standby.get("toy")["lane"])["status"] == "idle")
    check("not a key or setting in its notes", m.password not in standby._file("toy").read_text() and
          json.loads((move.DIR / standby.get("toy")["lane"] / "key.json").read_text())["key"] not in standby._file("toy").read_text())

    # ---- a planned switch, hub -> other
    toy("/add")
    got = switched()
    now = toy()
    check("switched, the last changes included", got["status"] == "done" and (now["on"], now["n"], now["notes"]) == ("other", 4, "two"), (got.get("error"), got["steps"], now))
    check("its address follows", m.Cloud.at == "other")
    check("the hub isn't made a standby", not standby.get("toy"))
    check("updates count from the right commit", up.status("toy")["same"], up.status("toy"))

    # ---- other -> third
    standby.set_up("toy", "third", 5)
    check("a copy between two others", copied() and on(m.pg_c, "SELECT count(*) FROM toy.visits") == [(4,)], standby.get("toy"))
    standby.look()
    check("up: nothing is said", not told and not standby.get("toy").get("down_since"))
    toy("/add")                                             # saved after the last copy
    m.node.kill()
    m.node.wait()
    pid = on(m.pg_b, "SELECT pid FROM procmon.processes WHERE name='server'")[0][0]
    os.killpg(os.getpgid(pid), 9)
    wait_for(lambda: move._http(f"http://127.0.0.1:{m.web}/") is None, 10)
    link._nodes["other"]["seen"] = 1
    standby.look()
    check("down is noticed, and not called out right away", standby.get("toy")["down_since"] and not told)
    standby._keep("toy", down_since=time.time() - 200)
    standby.look()
    standby.look()
    check("one message, with the copy's time and where to tap", len(told) == 1 and "third has a copy from" in told[0] and "/projects/" in told[0], told)
    check("nothing switches by itself", m.Cloud.at == "other" and not wait_for(lambda: toy(), 1))
    got = switched()
    now = toy()
    check("the standby takes over from the last copy", got["status"] == "done" and (now["on"], now["n"]) == ("third", 4), (got.get("error"), got["steps"], now))
    check("and says what stayed behind", "still there, not here" in got["steps"][-1]["text"], got["steps"][-1])
    check("its address follows there too", m.Cloud.at == "third")
    check("procmon knows where it is", move.computers_for("toy")[0] == "third" and up.status("toy")["to"] == "third" and up.status("toy")["same"])
    s = standby.get("toy")
    check("the old one is its standby now, once it's told", (s["from"], s["to"], s["fence"], s["ready"]) == ("third", "other", "other", False), s)
    refuses("can't be turned off before that", lambda: standby.turn_off("toy"), "back on")

    # ---- the old main computer comes back
    m.node = m.start_node("other", m.pg_b, m.token)
    wait_for(lambda: next(n for n in link.statuses() if n["name"] == "other")["ok"])
    standby.look()
    check("it's told to stay off", standby.get("toy")["fence"] is None and on(m.pg_b, "SELECT DISTINCT moved_to FROM procmon.processes") == [("third",)])
    check("and gets a copy", copied() and on(m.pg_b, "SELECT count(*) FROM toy.visits") == [(4,)], standby.get("toy"))
    kept = [r[0] for r in on(m.pg_b, "SELECT nspname FROM pg_namespace WHERE nspname LIKE 'toy_before%'")]
    check("what it had saved last is kept", kept and any(on(m.pg_b, f'SELECT count(*) FROM "{k}".visits') == [(5,)] for k in kept) and list((T / "other").glob("toy.before-*")), kept)

    # ---- it won't start on the standby
    (T / "third/toy/fail").write_text("")
    check("copy with a fault in it", copied())
    got = switched()
    now = toy("/add")
    check("a switch that fails goes back by itself", got["status"] == "back" and (now["on"], now["n"]) == ("third", 5) and standby.get("toy")["to"] == "other", (got["status"], got["steps"]))
    (T / "third/toy/fail").unlink()
    check("and the next copy is whole", copied() and not (T / "other/toy/fail").exists() and on(m.pg_b, "SELECT count(*) FROM toy.visits") == [(5,)], standby.get("toy"))

    # ---- turned off
    row = next(n for n in computers.everyone() if n["name"] == "third")
    check("the copy isn't counted as running anywhere else", row["online"])
    check("off: the copy is thrown away, what runs isn't touched", standby.turn_off("toy") == {"left": ""} and not (T / "other/toy").exists()
          and on(m.pg_b, "SELECT count(*) FROM pg_namespace WHERE nspname='toy'") == [(0,)] and toy()["on"] == "third" and not standby.get("toy"))
    import requests
    base = f"http://127.0.0.1:{m.hub_port}"
    check("routes need sign-in", all(requests.post(f"{base}/api/standby/toy/{x}", json={}, allow_redirects=False).status_code in (302, 401) for x in ("set", "switch", "off", "copy", "check")))
