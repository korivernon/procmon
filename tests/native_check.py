"""native.py on its own: app tokens (issue, check, expire, revoke) and the Live Activity pass (update when due or when
the % moves, end when the window resets, start one for a new window, drop a dead token, keep a token registered
mid-pass). Scratch files, made-up figures and a stand-in sender: nothing touches Apple or procmon's real files.

    cd ~/Development && /opt/homebrew/bin/python3.11 -m procmon.tests.native_check
"""
import json
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from procmon import native

tmp = Path(tempfile.mkdtemp())
native.TOKENS = tmp / "tokens.json"
native.ACTIVITIES = tmp / "activities.json"
ok = 0


def check(cond, what):
    global ok
    assert cond, what
    ok += 1


# ---- tokens
raw = native.issue_token("Test phone")
check(raw.startswith("pma_") and native.token_ok(raw), "a new token works")
check(raw not in native.TOKENS.read_text(), "only a digest is kept")
check(oct(native.TOKENS.stat().st_mode)[-3:] == "600", "token file is private")
check(not native.token_ok("pma_nope") and not native.token_ok("") and not native.token_ok("abc"), "others don't")
t = json.loads(native.TOKENS.read_text())
t[native._digest(raw)]["expires"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
native.TOKENS.write_text(json.dumps(t))
check(not native.token_ok(raw), "an expired token stops working")
check(native._digest(raw) not in json.loads(native.TOKENS.read_text()), "and is removed")
raw2 = native.issue_token("x")
native.revoke(raw2)
check(not native.token_ok(raw2), "sign-out forgets the token")

# ---- Live Activity pass
W = {"start": 1000.0, "pct": 10.0}


def fake_glance(fresh=False):
    return {"updated": 1, "today": {"total": 3.0}, "window": {
        "open": True, "hit": False, "pct": W["pct"], "used": 10.0, "limit": 100.0, "start": W["start"],
        "reset": W["start"] + 18000, "projected_pct": 50.0, "line": "10% of the limit"}}


native.glance = fake_glance
sent = []


prio = []


def sender(code=200, reason=""):
    def send(tok, env, payload, priority=5):
        sent.append((tok, payload["aps"]["event"]))
        prio.append(priority)
        return code, reason
    return send


native.register_activity("aa11", "development", "update")
d = native.push_once(now=5000, send=sender())
check(d["updated"] == 1 and sent[-1] == ("aa11", "update"), "first pass pushes the figures")
d = native.push_once(now=5060, send=sender())
check(d["updated"] == 0, "nothing new a minute later: no push")
W["pct"] = 11.5
d = native.push_once(now=5120, send=sender())
check(d["updated"] == 1 and prio[-1] == 10, "the % moved by a point: push now, high priority")
d = native.push_once(now=5120 + native.PUSH_EVERY + 1, send=sender())
check(d["updated"] == 1 and prio[-1] == 5, "five minutes on: push again, low priority")

native.register_activity("ff99", "start", "start")       # push-to-start token on file
W["start"] = 20000.0                                      # the window reset
d = native.push_once(now=21000, send=sender())
check(d["ended"] == 1 and ("aa11", "end") in sent, "a reset window ends its activity")
check(d["started"] == 1 and ("ff99", "start") in sent, "and starts one for the new window")
a = json.loads(native.ACTIVITIES.read_text())
check("aa11" not in a.get("live", {}) and a["started_window"] == 20000.0, "saved: old one gone, new window noted")
d = native.push_once(now=21100, send=sender())
check(d["started"] == 0, "the same window isn't started twice")

native.register_activity("bb22", "production", "update")
d = native.push_once(now=21200, send=sender(400, "BadDeviceToken"))
check(d["dropped"] == 1 and "bb22" not in json.loads(native.ACTIVITIES.read_text()).get("live", {}), "dead token dropped")


# a token registered while a pass is sending is kept
def slow_send(tok, env, payload, priority=5):
    native.register_activity("cc33", "production", "update")
    return 200, ""


native.register_activity("dd44", "production", "update")
native.push_once(now=22000, send=slow_send)
live = json.loads(native.ACTIVITIES.read_text()).get("live", {})
check("cc33" in live and "dd44" in live and live["dd44"]["sent"] == 22000, "mid-pass registration kept")

native.forget_activity("0", "start")
check("start" not in json.loads(native.ACTIVITIES.read_text()), "turning the switch off forgets the start token")
native.forget_activity("cc33")
check("cc33" not in json.loads(native.ACTIVITIES.read_text())["live"], "and a card's token")

state = native.content_state(fake_glance())
check(set(state) == {"pct", "used", "limit", "reset", "projected", "today", "hit", "updated"}, "content-state keys")
print(f"native_check: {ok} checks passed")
