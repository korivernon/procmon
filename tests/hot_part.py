"""The hot/hot half of move_check (python3.11 -m procmon.tests.move_check hot): hot.py on two throwaway computers."""
import json
import os
import time
import urllib.request

import psutil
import psycopg2

from procmon import hot, move, standby
from procmon.models import Process


def run(m) -> None:
    T, check, wait_for = m.T, m.check, m.wait_for
    port2 = int(os.environ["PROCMON_HOT_TEST_PORT"])
    told = []
    standby._tell = lambda subject, text: told.append(text)
    standby._online = lambda: True
    inside = lambda side: (T / f"in-{side}").exists()  # noqa: E731

    def get(port, path="/"):
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as r:
            return json.loads(r.read())

    def on(pg, sql, user="admin"):
        c = psycopg2.connect(host="127.0.0.1", port=pg, user=user, dbname="postgres", connect_timeout=8)
        c.autocommit = True
        try:
            q = c.cursor()
            q.execute(sql)
            return q.fetchall() if q.description else []
        finally:
            c.close()

    class Cloud(m.Cloud):
        """Which tunnel each address is on, and which computers are in the shared one."""
        at, doors, made, dropped = {"toy.example": "hub", "photos.example": "hub"}, {}, 0, 0
        def rules(self):
            return [{"host": h, "service": f"http://localhost:{m.web}", "tunnel": t, "name": t, "acct": "x"} for h, t in Cloud.at.items()] + [
                {"host": "friend.example", "service": "http://localhost:5999", "tunnel": "hub", "name": "x", "acct": "x"}]
        kept = {}
        def point(self, host, service, to, keep=None):
            Cloud.kept[host] = keep
            Cloud.at[host] = to["id"]
        def make(self, name):
            Cloud.made += 1
            return {"acct": "x", "id": name, "name": name, "ok": True, "token": "tok"}
        def connectors(self, t): return inside("hub") + inside("other")
        def drop(self, t): Cloud.dropped += 1
        def door_name(self, project, host): return f"{project}-door.example"
        def open_door(self, host, port, to):
            Cloud.doors[host] = port
            return f"ws://127.0.0.1:{port}/"
        def shut_door(self, host): Cloud.doors.pop(host, None)
    move.tunnels = Cloud
    real = m.real_http

    def visit(url):
        if not url.startswith("https://"):
            return real(url)
        at = Cloud.at["toy.example"]
        ports = {"hub": [m.web], "other": [m.web]}.get(at) or [p for s, p in (("hub", m.web), ("other", port2)) if inside(s)]
        return real(f"http://127.0.0.1:{ports[0]}/") if ports else 530
    move._http = visit

    def refuses(label, fn, why):
        try:
            fn()
            check(label, False)
        except move.Stop as e:
            check(label, why in str(e), e)

    def turned_on():
        hot.turn_on("toy")
        wait_for(lambda: hot.of("toy")["status"] != "starting", 150)
        return hot.of("toy")

    def seen():
        hot._looked.clear()
        standby.look()
        return {n: x["ok"] for n, x in (hot.of("toy").get("sides") or {}).items()}

    refuses("it needs a standby first", lambda: hot.check("toy"), "Choose a standby")
    standby.set_up("toy", "other", 15)
    refuses("and a copy there", lambda: hot.check("toy"), "fresh copy")
    standby.copies()
    p = hot.check("toy")
    check("scheduled jobs are in the way", any("scheduled" in b for b in p["block"]), p)
    with move._db() as db:
        db.query(Process).filter_by(name="nightly").delete()
    with move._db() as db:
        db.query(Process).first()
    p = hot.check("toy")
    check("nothing else is", p["block"] == [] and p["facts"]["names"] == ["TOY_DATABASE_URL"], p)

    # ---- on
    got = turned_on()
    check("on", got["status"] == "on", got)
    if got["status"] != "on":
        print((T / "other-logs/hot-toy.log").read_text()[-1500:] if (T / "other-logs/hot-toy.log").exists() else "no log")
        return
    check("both are in the tunnel, both addresses on it", inside("hub") and inside("other") and set(Cloud.at.values()) == {"hot-toy"}, Cloud.at)
    a, b = get(m.web, "/add"), get(port2, "/add")
    check("two apps, one database", (a["on"], b["on"]) == ("hub", "other") and b["n"] == a["n"] + 1 and get(m.web)["n"] == b["n"], (a, b))
    check("the copy underneath wasn't written to", on(m.pg_b, "SELECT count(*) FROM toy.visits") == [(2,)])
    check("no key or token in the hub's notes", "tok" not in json.dumps(standby.get("toy")).replace("token", "") and "key" not in hot.of("toy"))
    check("its files are only this user's", (T / "other-moves/hot/toy.json").stat().st_mode & 0o77 == 0)
    check("no moving it now", any("hot/hot" in x for x in move.plan("toy", "other")["block"]))

    refuses("nor turning the standby off", lambda: standby.turn_off("toy"), "turn that off first")

    # ---- the door
    conf = json.loads((T / "other-moves/hot/toy.json").read_text())
    door = conf["door"]
    check("its user reaches the project's tables", on(door, "SELECT count(*) > 0 FROM toy.visits", "hot_toy") == [(True,)])

    def refused(user, sql="SELECT 1"):
        try:
            on(door, sql, user)
            return False
        except psycopg2.Error:
            return True
    check("nobody else comes through", refused("admin"))
    check("and nothing else is reachable", refused("hot_toy", "SELECT * FROM procmon.processes") and refused("hot_toy", "CREATE ROLE x SUPERUSER")
          and refused("hot_toy", "COPY toy.visits TO PROGRAM 'cat'"))
    from websockets.exceptions import InvalidStatus
    from websockets.sync.client import connect
    for label, headers in (("no key", {}), ("a wrong key", {"Authorization": "Bearer nope"})):
        try:
            connect(conf["url"], additional_headers=headers).close()
            check(f"the door stays shut: {label}", False)
        except InvalidStatus as e:
            check(f"the door stays shut: {label}", e.response.status_code == 401)

    # ---- taken out on purpose, for a while (tests/failover_live.py)
    at = T / "other-moves/hot/toy.out"
    at.write_text(str(time.time() + 3600))
    time.sleep(5)
    check("asked out for too long: stays in", inside("other"))
    at.write_text(str(time.time() + 12))
    check("asked out: it leaves at once, the main one serves", wait_for(lambda: not inside("other"), 9) and inside("hub") and visit("https://toy.example/") == 200)
    check("and is back by itself", wait_for(lambda: inside("other"), 30))
    at.unlink()

    # ---- one goes out, then the other
    check("both well", seen() == {"hub": True, "other": True} and not told, hot.of("toy"))
    say = json.loads((T / "other-moves/hot/toy.status").read_text())
    app2 = psutil.Process(say["app"][0][0])
    for q in [app2, *app2.children(recursive=True)]:
        q.suspend()                                     # hangs, doesn't end
    check("the second hangs: it leaves the tunnel", wait_for(lambda: not inside("other"), 40) and inside("hub") and visit("https://toy.example/") == 200)
    check("the page says which and why", seen() == {"hub": True, "other": False} and "answer" in hot.of("toy")["sides"]["other"]["why"], hot.of("toy"))
    h = hot.of("toy")
    h["sides"]["other"]["since"] = time.time() - 200
    hot._mine("toy", sides=h["sides"])
    seen(), seen()
    check("one message about it", len(told) == 1 and "on hub only" in told[0], told)
    for q in [*app2.children(recursive=True), app2]:
        q.resume()
    check("well again: it's back in", wait_for(lambda: inside("other"), 40) and seen() == {"hub": True, "other": True} and "on hub and other again" in told[-1], told)
    os.killpg(os.getpgid(app2.pid), 9)
    check("ended: started again", wait_for(lambda: json.loads((T / "other-moves/hot/toy.status").read_text())["app"][0][0] != app2.pid
                                                    and inside("other") and get(port2)["on"] == "other", 60))
    with move._db() as db:
        rid = db.query(Process).filter_by(name="server").one().id
    move._act(rid, "stop")
    check("the main one's app stops: the second serves alone, database included",
          wait_for(lambda: not inside("hub"), 30) and inside("other") and get(port2, "/add")["n"] > b["n"] and visit("https://toy.example/") == 200)
    move._act(rid, "start")
    check("and it joins again", wait_for(lambda: inside("hub"), 40))
    runner = json.loads((T / "other-moves/hot/toy.status").read_text())["runner"][0]
    psutil.Process(runner).kill()
    check("its program ends: started again, nothing twice", wait_for(lambda: (json.loads((T / "other-moves/hot/toy.status").read_text())["runner"][0] != runner)
                                                                     and hot.Side("other").ask("hot_state", project="toy")["well"], 60) and get(port2)["on"] == "other")

    # ---- new code reaches both
    (m.home / "app.py").write_text(m.TOY.replace('"on": os', '"v": 2, "on": os'))
    standby.new_code("toy")
    standby.copies()
    check("new code: the second restarts with it", wait_for(lambda: get(port2).get("v") == 2, 40) and wait_for(lambda: inside("other"), 40), standby.get("toy").get("error"))

    # ---- off
    n = get(m.web)["n"]
    check("the main one's own rule stays while both run", set(Cloud.kept.values()) == {"hub"}, Cloud.kept)
    hot.LINGER = 5
    hot.turn_off("toy")
    check("off: both go on serving for visitors still on their way", wait_for(lambda: "few minutes" in (hot.of("toy").get("step") or ""), 20)
          and set(Cloud.at.values()) == {"hub"} and set(Cloud.kept.values()) == {"hot-toy"} and inside("hub") and inside("other"))
    check("off", wait_for(lambda: not hot.of("toy"), 60) and set(Cloud.at.values()) == {"hub"} and not Cloud.doors and Cloud.dropped == 1)
    check("only the main one runs, the database user is gone", not inside("hub") and not inside("other") and real(f"http://127.0.0.1:{port2}/") is None
          and get(m.web)["n"] == n and on(m.pg_a, "SELECT 1 FROM pg_roles WHERE rolname LIKE 'hot_%'") == [])
    check("the standby is still there", standby.get("toy")["to"] == "other" and standby.get("toy")["ready"])

    # ---- one that can't be set up goes back by itself
    keep, Cloud.connectors, hot.WAIT = Cloud.connectors, lambda self, t: 1, 12
    got = turned_on()
    check("not both there: undone", got["status"] == "failed" and "Cloudflare" in got["error"] and set(Cloud.at.values()) == {"hub"} and not Cloud.doors
          and wait_for(lambda: not inside("other"), 5) and get(m.web)["on"] == "hub", (got, Cloud.at, Cloud.doors, inside("other")))
    Cloud.connectors, hot.WAIT = keep, 240

    # ---- a switch ends it
    check("on again", turned_on()["status"] == "on", hot.of("toy"))
    get(port2, "/add")
    standby._keep("toy", tried_at=0)
    s = standby.switch("toy")
    wait_for(lambda: move._state(s["id"])["status"] != "running", 150)
    s = move._state(s["id"])
    now = get(m.web)
    check("switch: the second computer alone, with everything", s["status"] == "done" and (now["on"], now["n"]) == ("other", n + 1), (s.get("error"), s["steps"], now))
    check("both addresses on its own tunnel, nothing left over", set(Cloud.at.values()) == {"other"} and not Cloud.doors and not inside("hub") and not inside("other")
          and on(m.pg_a, "SELECT 1 FROM pg_roles WHERE rolname LIKE 'hot_%'") == [], Cloud.at)
    import requests
    check("its route needs sign-in", requests.post(f"http://127.0.0.1:{m.hub_port}/api/standby/toy/hot", json={"on": True}, allow_redirects=False).status_code in (302, 401))
