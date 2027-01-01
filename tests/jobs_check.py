"""jobs.py: a card starts, updates and ends from posted numbers. Scratch files and a stand-in for Apple; nothing is sent.

    cd ~/Development && python3.11 -m procmon.tests.jobs_check
"""
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from flask import Flask

from procmon import jobs, native

tmp = Path(tempfile.mkdtemp())
jobs.DIR, jobs.STATE, native.TOKENS = tmp / "jobs", tmp / "state.json", tmp / "tokens.json"
app = Flask(__name__)
native.register(app, lambda *a: (False, ""))
web = app.test_client()
H = {"Authorization": "Bearer " + native.issue_token("Test phone")}
D = "AAAAAAAA-0001"
ok, sent, answer = 0, [], [(200, "")]


def check(cond, what):
    global ok
    assert cond, what
    ok += 1


def send(token, env, payload, priority=5):
    sent.append((token, payload["aps"], priority))
    return answer[0]


def go(now):
    sent.clear()
    jobs.push_once(now=now, send=send)
    return [(t, a["event"]) for t, a, _ in sent]


def tell(method="POST", headers=H, **b):
    return web.open("/api/app/job-card", method=method, json=b, headers=headers).status_code


T = time.time()
check(tell(headers={}, device=D, token="aa") == 401, "only the signed-in app")
check(tell(device=D) == 400 and tell(device="../x", token="aa") == 400 and tell(device=D, token="aa", job="../x", run="1") == 400, "junk refused")
for bad in (lambda: jobs.post("../x", 1, 2, "t"), lambda: jobs.post("v", 3, 2, "t"), lambda: jobs.post("v", 1, 2)):
    try:
        bad()
    except ValueError:
        ok += 1
    else:
        raise AssertionError("junk was taken")

# ---- starts
jobs.post("v", 4, 216, "Vitals: reading documents", now=T)
check(go(T) == [], "no phone yet")
check(tell(device=D, token="5a", environment="development") == 200, "a phone's start token")
check(go(T + 1) == [("5a", "start")], "the card starts by push")
a = sent[0][1]
check(a["attributes"] == {"job": "v", "run": int(T)} and a["attributes-type"] == "JobAttributes" and a["input-push-token"] == 1, "what iOS needs to start it")
check(a["content-state"] == {"title": "Vitals: reading documents", "done": 4, "total": 216, "updated": T, "phase": "running", "now": "", "eta": 0}, "title and counts, nothing else")
check(a["alert"]["body"] == "212 of 216 left", "the alert")
check(go(T + 11) == [], "once")

# ---- updates
tell(device=D, token="ca", environment="development", job="v", run=int(T))
check(go(T + 12) == [("ca", "update")], "its own token came: the count goes there")
jobs.post("v", 5, 216, now=T + 20)
check(go(T + 22) == [], "not twice in a minute")
check(go(T + 73) == [("ca", "update")] and sent[0][1]["content-state"]["done"] == 5 and sent[0][2] == 10, "the count moved")
jobs.post("v", 5, 216, now=T + 100)
check(go(T + 101) == [], "the same count isn't news")
check(go(T + 375) == [("ca", "update")] and sent[0][2] == 5, "but is sent every five minutes, quietly")
answer[0] = (500, "InternalServerError")
jobs.post("v", 6, 216, now=T + 440)
check(go(T + 440) == [("ca", "update")] and go(T + 450) == [], "Apple had trouble: not hammered")
answer[0] = (200, "")
check(go(T + 501) == [("ca", "update")], "tried again a minute later")

# ---- ends
jobs.post("v", 216, 216, now=T + 510)
jobs.finish("v", now=T + 511)
check(go(T + 512) == [("ca", "end")] and sent[0][1]["content-state"]["phase"] == "done" and sent[0][1]["dismissal-date"] == int(T + 512 + jobs.STAYS), "finished: it ends")
check(go(T + 520) == [], "once")
jobs.post("v", 0, 9, now=T + 600)
check(go(T + 601) == [("5a", "start")], "the next run gets a new card")
tell(device=D, token="cb", job="v", run=int(T + 600))
go(T + 602)
check(go(T + 600 + jobs.QUIET + 1) == [("cb", "end")] and sent[0][1]["content-state"]["phase"] == "quiet", "gone quiet: it ends")

# ---- finished before the card's token arrived
jobs.post("w", 1, 2, "Short", now=T + 3000)
go(T + 3001)
jobs.finish("w", now=T + 3002)
check(go(T + 3003) == [], "nothing to send it to yet")
tell(device=D, token="cc", job="w", run=int(T + 3000))
check(go(T + 3004) == [("cc", "end")], "ended once its token came")

# ---- swiped away, 8 hours, switched off
jobs.post("x", 1, 99, "Long", now=T + 4000)
go(T + 4001)
tell(device=D, token="cd", job="x", run=int(T + 4000))
go(T + 4002)
t = T + 4001 + jobs.RENEW + 1
json_ = json.loads(jobs.STATE.read_text())
for m in range(0, int(jobs.RENEW) + 600, 600):
    jobs.post("x", 2, 99, now=T + 4000 + m)
check(go(t) == [("cd", "end"), ("5a", "start")] and sent[0][1]["dismissal-date"] == int(t) and sent[0][1]["content-state"]["phase"] == "renewed", "before iOS's 8 hours: the old one goes, a fresh one starts")
tell("DELETE", device=D, job="x", run=int(T + 4000))
check(go(t + 60) == [], "swiped away: it stays away")
jobs.post("y", 1, 2, "Other", now=t + 60)
answer[0] = (410, "Unregistered")
go(t + 61)
check(D not in json.loads(jobs.STATE.read_text())["phones"], "a dead start token is dropped")
answer[0] = (200, "")
tell(device=D, token="5b")
go(t + 62)
tell(device=D, token="ce", job="y", run=int(t + 60))
tell("DELETE", device=D)
jobs.post("y", 2, 2, now=t + 100)
check(go(t + 101) == [], "switched off: nothing more is sent")


# ---- a token that comes in while a push is on its way is kept
def slow(token, env, payload, priority=5):
    tell(device="BBBBBBBB-0002", token="6b")
    return 200, ""


tell(device=D, token="5c")
jobs.post("z", 1, 2, "Race", now=t + 200)
jobs.push_once(now=t + 201, send=slow)
check(set(json.loads(jobs.STATE.read_text())["phones"]) == {D, "BBBBBBBB-0002"}, "both phones kept")
check(oct(jobs.STATE.stat().st_mode)[-3:] == "600", "the tokens' file is private")

# ---- what it's doing now, and when it should finish
b = t + 300
tell(device="BBBBBBBB-0002", token="6b")
jobs.post("n", 10, 100, "Now", "3 readers working", now=b)
go(b)
tell(device=D, token="cf", job="n", run=int(b))
go(b + 1)
state = [a["content-state"] for tok, a, _ in sent if tok == "cf"][0]
check(state["now"] == "3 readers working" and state["eta"] == 0, "the now line; no guess yet at the finish")
jobs.post("n", 10, 100, doing="2 readers  working\n" + "x" * 99, now=b + 70)
go(b + 70)
mine = [(a, p) for tok, a, p in sent if tok == "cf"]
check(mine[0][1] == 5 and len(mine[0][0]["content-state"]["now"]) == 60 and "\n" not in mine[0][0]["content-state"]["now"], "a new line alone goes quietly, cut to one short line")
for m in range(2, 11):
    r = jobs.post("n", 10 + 2 * m, 100, now=b + 60 * m)
check(r["now"] == "" and abs(r["eta"] - (b + 600 + 70 / 2 * 60)) < 90, "left out, the line goes; the finish is from the pace: 2 a minute, 70 left")
check(jobs.post("n", 31, 100, eta=b + 9999, now=b + 660)["eta"] == b + 9999, "or from whoever posts it")
check(jobs.post("n", 5, 100, now=b + 720)["eta"] == 0, "a count that went back starts the pace over")

# ---- the command, as another program runs it
home = tmp / "home"
home.mkdir()
run = lambda *a: subprocess.run([sys.executable, jobs.__file__, *a], env={"HOME": str(home), "PATH": "/usr/bin"}, cwd="/", capture_output=True, text=True)
check(run("vitals-reading", "4", "216", "Vitals: reading documents").stdout.strip() == "4 of 216, 212 left", "the command")
check(run("vitals-reading", "5", "216", "--now", "3 readers working").stdout.strip() == "5 of 216, 211 left", "with what it is doing")
check(json.loads((home / ".config/procmon/jobs/vitals-reading.json").read_text())["now"] == "3 readers working", "writes the job's file")
check(run("vitals-reading", "finish").stdout.strip() == "finished" and run("vitals-reading").returncode == 2, "and finishes it")
print(f"jobs_check: {ok} checks passed")
