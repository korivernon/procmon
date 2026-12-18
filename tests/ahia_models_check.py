"""procmon's AI choice: the /claude tips on the owner's ahïa models (ahia_models.py), with the client faked (never the
real ahïa AI or ahïa ID). Run from ~/Development: /opt/homebrew/bin/python3 -m procmon.tests.ahia_models_check"""
import json
import os
import stat
import sys
import tempfile
import time

os.environ["PROCMON_AHIA_STATE"] = os.path.join(tempfile.mkdtemp(), "ahia.json")
from procmon import app as A                       # loads procmon's .env; nothing autostarts without create_app()
from procmon import ahia_models as M
from procmon import claude_usage as cu

C = M.client
os.environ.update(AHIA_ID_URL="https://id.invalid", AHIA_ID_KEY="k", FLASK_SECRET_KEY="test-secret",
                  PROCMON_OWNER="owner1")
KEY = "ahia_secret_key_123"
MODELS = [{"id": "local/qwen3:4b-instruct", "label": "Qwen3 4B"}, {"id": "local/vl", "label": "Vision", "vision": True}]
calls = {"link": [], "status": [], "run": []}


def fake_link(answer):
    def link(username):
        calls["link"].append(username)
        return answer
    return link


def fake_status(answer):
    def status(key):
        calls["status"].append(key)
        return answer
    return status


# 1. not linked: shown with its status, Haiku chosen, ahïa can't be picked
C.link = fake_link(C.Link("no_account", message="owner1 isn't an ahïa ID account"))
v = M.refresh(force=True)
assert v["status"] == "no_account" and v["mode"] == "anthropic" and not v["linked"] and calls["link"] == ["owner1"]
try:
    M.choose("ahia")
    raise AssertionError("ahïa picked while not linked")
except ValueError:
    pass

# 2. linked: the key is kept encrypted in a 0600 file, the models listed, and the choice stays on Haiku
C.link = fake_link(C.Link("allowed", KEY, MODELS, auto=True))
v = M.refresh(force=True)
assert v["linked"] and v["mode"] == "anthropic" and [m["id"] for m in v["models"]] == [m["id"] for m in MODELS]
raw = open(M.STATE_PATH).read()
assert KEY not in raw and KEY not in json.dumps(v)
assert stat.S_IMODE(os.stat(M.STATE_PATH).st_mode) == 0o600
assert not M.usable()                                          # linking never picks ahïa

# 3. later loads check status(key), not link again
C.status = fake_status(C.Link("allowed", KEY, MODELS, auto=True))
M.refresh(force=True)
assert calls["status"] == [KEY] and len(calls["link"]) == 2

# 4. the page: GET never shows the key, POST picks ahïa and a model
A.app.config["TESTING"] = True
with A.app.test_client() as c:
    with c.session_transaction() as s:
        s["authenticated"] = True
    r = c.get("/api/ai/ahia")
    assert r.status_code == 200 and KEY not in r.get_data(as_text=True)
    assert c.post("/api/ai/ahia", json={"model": "nope"}).status_code == 400
    r = c.post("/api/ai/ahia", json={"mode": "ahia", "model": "local/qwen3:4b-instruct"})
    assert r.status_code == 200 and r.json["mode"] == "ahia" and r.json["model"] == "local/qwen3:4b-instruct"
assert M.usable()


# 5. a tip goes to ahïa with the same prompt, written back the same way
def run_ok(key, task, input=None, schema=None, model="default", images=None, timeout=1800):
    calls["run"].append({"key": key, "task": task, "schema": schema, "model": model})
    return {"tips": ["1. Run /process-issues in pomtrader", "- Start a test-suite fix", "Review the open PR"]}


C.run_task = run_ok
cu._tip_prompt = lambda *a: "THE PROMPT"
cu.tip_due = lambda p, limit: True


def tip(start):
    t = cu.tip_for({"open": True, "start": start}, [], 1000)
    for _ in range(100):
        if not cu._tips[start]["pending"]:
            break
        time.sleep(0.02)
    return cu.tip_for({"open": True, "start": start}, [], 1000)


key_was = os.environ.pop("ANTHROPIC_API_KEY", None)           # ahïa needs no API key
t = tip("w1")
assert t["by"] == "ahïa" and t["text"].split("\n") == ["Run /process-issues in pomtrader", "Start a test-suite fix",
                                                       "Review the open PR"], t
run = calls["run"][-1]
assert run["key"] == KEY and run["model"] == "local/qwen3:4b-instruct" and "THE PROMPT" in run["task"]
assert run["schema"] == cu.TIP_SCHEMA and M.view()["last_ok_at"]

# 5b. Auto (asked 12/18): the saved pick "auto" (or the old "default" / nothing) sends each job to the best linked model
with A.app.test_client() as c:
    with c.session_transaction() as s:
        s["authenticated"] = True
    for sent in ("auto", "default"):
        r = c.post("/api/ai/ahia", json={"model": sent})
        assert r.status_code == 200 and r.json["model"] == "auto", r.json
M.run("a tip", kind="write")
assert calls["run"][-1]["model"] == "default"
M.run("grade this", kind="reason")
assert calls["run"][-1]["model"] in ("think", "default")     # think only when a thinking model is linked
M.run("what is this", images=[{"mime": "image/png", "b64": "x"}])
assert calls["run"][-1]["model"] == "vision"
assert C.choose("local/x", "quick") == "local/x" and C.choose("", "quick") == "fast" and C.choose(None) == "default"
assert C.choose("auto", "reason", models=[{"id": "a", "label": "Qwen3 4B"}]) == "default"
assert C.choose("auto", "reason", models=[{"id": "a", "label": "Qwen3 4B Thinking"}]) == "think"
with A.app.test_client() as c:
    with c.session_transaction() as s:
        s["authenticated"] = True
    assert c.post("/api/ai/ahia", json={"model": "local/qwen3:4b-instruct"}).status_code == 200


# 6. ahïa fails: Haiku answers instead and the error shows on the tip and on /ai
class _Msgs:
    calls = []

    def create(self, **kw):
        self.calls.append(kw)
        block = type("B", (), {"type": "text", "text": "Haiku one\nHaiku two\nHaiku three"})
        return type("M", (), {"content": [block], "usage": type("U", (), {"input_tokens": 9, "output_tokens": 8})})


fake = type(sys)("anthropic")
fake.Anthropic = lambda **kw: type("Cl", (), {"messages": _Msgs()})()
sys.modules["anthropic"] = fake
os.environ["ANTHROPIC_API_KEY"] = "test-key"


def run_fail(*a, **k):
    raise C.AhiaError("the task didn't finish (failed)")


C.run_task = run_fail
t = tip("w2")
assert t["by"] == "Haiku" and t["text"].startswith("Haiku one") and "ahïa didn't answer" in t["note"], t
assert "didn't finish" in M.view()["last_error"] and _Msgs.calls[-1]["messages"][0]["content"] == "THE PROMPT"

# 7. an answer that doesn't fit the schema falls back the same way
C.run_task = lambda *a, **k: "just some text"
t = tip("w3")
assert t["by"] == "Haiku" and "didn't fit" in t["note"] and "didn't fit" in M.view()["last_error"]

# 8. ahïa fails with no API key: the error shows, nothing else is sent
os.environ.pop("ANTHROPIC_API_KEY")
C.run_task = run_fail
n = len(_Msgs.calls)
t = tip("w4")
assert t["text"] is None and "ahïa didn't answer" in t["error"] and len(_Msgs.calls) == n

# 9. ahïa doesn't let procmon work on its own: tips (asked for on their own) stay on Haiku, and the page says why
os.environ["ANTHROPIC_API_KEY"] = "test-key"
C.status = fake_status(C.Link("allowed", KEY, MODELS, auto=False))
v = M.refresh(force=True)
assert v["mode"] == "ahia" and not M.usable() and "on its own" in v["auto_note"]
t = tip("w5")
assert t["by"] == "Haiku" and t["text"].startswith("Haiku one")

# 10. switched off in ahïa: the key is forgotten, the choice goes back to Haiku, the models stay listed
C.status = fake_status(C.Link("off", message="procmon is switched off in ahïa"))
C.link = fake_link(C.Link("off", message="procmon is switched off in ahïa"))
v = M.refresh(force=True)
assert v["status"] == "off" and v["mode"] == "anthropic" and not v["linked"] and v["models"]
assert "key_enc" not in json.load(open(M.STATE_PATH))

os.environ.pop("ANTHROPIC_API_KEY")
if key_was:
    os.environ["ANTHROPIC_API_KEY"] = key_was
del sys.modules["anthropic"]
print("ahia_models ok")
