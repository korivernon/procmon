"""Billed-to-your-keys reconciliation with the providers' reports and procmon's records stubbed (nothing sent).
    cd ~/Development && /opt/homebrew/bin/python3.11 -m procmon.tests.provider_usage_check
"""
import os
import sys
from datetime import datetime, timedelta, timezone

os.environ.update(ANTHROPIC_ADMIN_KEY="sk-ant-admin01-test", OPENAI_ADMIN_KEY="sk-admin-test",
                  ANTHROPIC_API_KEY="sk-ant-api03-PROCMONxxxxxxxxxxxxxxxxxxxxxxxxxxxzzPM",
                  OPENAI_API_KEY="sk-proj-OPENAIPROCMONxxxxxxxxxxxxxxxxxxxxxxxxx9Z9Z")

import tempfile  # noqa: E402
from pathlib import Path  # noqa: E402
from procmon import provider_usage as pu  # noqa: E402

TMP = tempfile.TemporaryDirectory()
pu.KEYS_FILE = Path(TMP.name) / "conf" / "admin_keys.json"      # never the owner's real one

failures = []


def check(label, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + label + (("  -- " + str(detail)) if not ok and detail else ""))
    if not ok:
        failures.append(label)


now = datetime.now(timezone.utc)
hour = now.replace(minute=0, second=0, microsecond=0)
iso = lambda d: d.strftime("%Y-%m-%dT%H:%M:%SZ")
hours = [hour - timedelta(hours=h) for h in range(1, 4)]           # three finished hours
today = now.replace(hour=0, minute=0, second=0, microsecond=0)
this_month, last_month = pu._month_starts(now)
last_month_day = last_month + timedelta(days=3)
K1, K2, K3 = "sk-ant-api03-32i...aQAA", "sk-ant-api03-XYZ...abcd", "sk-ant-api03-PRO...zzPM"


def anth_usage(width):
    def result(key, model, uncached, out, cache_read=0):
        return {"api_key_id": key, "model": model, "uncached_input_tokens": uncached, "output_tokens": out,
                "cache_read_input_tokens": cache_read, "cache_creation": {"ephemeral_5m_input_tokens": 0,
                                                                          "ephemeral_1h_input_tokens": 0},
                "server_tool_use": {"web_search_requests": 0}}
    if width == "1h":
        data = [{"starting_at": iso(h), "ending_at": iso(h + timedelta(hours=1)),
                 "results": [result("k1", "claude-sonnet-5", 800, 200)]} for h in hours]
        data[0]["results"].append(result("k2", "claude-haiku-5-5", 400, 100))
        return {"data": data, "has_more": False}
    days = [today - timedelta(days=1), last_month_day]
    return {"data": [{"starting_at": iso(d), "ending_at": iso(d + timedelta(days=1)),
                      "results": [result("k1", "claude-sonnet-5", 8000, 2000), result("k3", "claude-haiku-5-5", 100, 10)]}
                     for d in days], "has_more": False}


def fake_get(url, params, headers):
    p = dict(params) if isinstance(params, list) else params
    if "/projects/proj_1/api_keys" in url:
        return {"data": [{"id": "key_o1", "name": "shared", "redacted_value": "sk-proj-KweeTZSy**1l0A"}]}
    if url.endswith("/api_keys"):
        return {"data": [{"id": "k1", "name": "apps", "partial_key_hint": K1, "status": "active"},
                         {"id": "k2", "name": "old laptop", "partial_key_hint": K2, "status": "active"},
                         {"id": "k3", "name": "procmon", "partial_key_hint": K3, "status": "active"}], "has_more": False}
    if url.endswith("/usage_report/messages"):
        return anth_usage(p["bucket_width"])
    if url.endswith("/projects"):
        return {"data": [{"id": "proj_1", "name": "Default"}]}
    if url.endswith("/api_keys") or "/projects/proj_1/api_keys" in url:
        return {"data": [{"id": "key_o1", "name": "shared", "redacted_value": "sk-proj-KweeTZSy**1l0A"}]}
    if url.endswith("/usage/completions"):
        if p["bucket_width"] == "1h":
            return {"data": [{"start_time": int(hours[0].timestamp()), "results": [
                {"api_key_id": "key_o1", "model": "gpt-x", "input_tokens": 50, "output_tokens": 5, "num_model_requests": 3}]}]}
        return {"data": [{"start_time": int((today - timedelta(days=1)).timestamp()), "results": [
            {"api_key_id": "key_o1", "model": "gpt-x", "input_tokens": 500, "output_tokens": 50, "num_model_requests": 30}]}]}
    if url.endswith("/costs"):
        return {"data": [{"start_time": int((today - timedelta(days=1)).timestamp()), "results": [
            {"api_key_id": "key_o1", "amount": {"value": 1.25, "currency": "usd"}}]}]}
    raise AssertionError(url)


def fake_recorded(provider):
    if provider == "anthropic":
        rows = [{"width": "1h", "start": iso(h), "hint": "sk-ant-api03-32iABCDEFGHIJ...aQAA"[:16] + "...aQAA", "calls": 2,
                 "tokens_in": 500, "tokens_out": 100, "cost": 0.002} for h in hours]
        rows.append({"width": "1h", "start": iso(hours[1]), "hint": "procmon:anthropic", "calls": 1,
                     "tokens_in": 10, "tokens_out": 1, "cost": 0.0})
        rows.append({"width": "1h", "start": iso(hours[2]), "hint": None, "calls": 4, "tokens_in": 40, "tokens_out": 4, "cost": 0.0})
        rows.append({"width": "1d", "start": iso(today - timedelta(days=1)), "hint": K1, "calls": 50,
                     "tokens_in": 6000, "tokens_out": 1500, "cost": 0.03})
        return rows
    return [{"width": "1d", "start": iso(today - timedelta(days=1)), "hint": "sk-proj-KweeTZSy...1l0A", "calls": 20,
             "tokens_in": 300, "tokens_out": 30, "cost": 0.0}]


pu._get = fake_get
pu._recorded = fake_recorded

check("hints match across formats", pu.hints_match(K1, "sk-ant-api03-32i...aQAA")
      and pu.hints_match("sk-proj-KweeTZSy...1l0A", "sk-proj-KweeTZSy...1l0A") and not pu.hints_match(K1, K2))
check("procmon's own key hint", pu._hint(os.environ["ANTHROPIC_API_KEY"]) == K3)

data = pu.refresh()
check("no errors", not data["errors"], data["errors"])
a = data["providers"]["anthropic"]
w = a["windows"]["24h"]
keys = {k["key_id"]: k for k in w["keys"]}
check("24h: k1 billed 3 x 1000 tokens", keys["k1"]["billed_tokens"] == 3000, keys.get("k1"))
check("24h: k1 recorded 3 x 600 tokens through its hint", keys["k1"]["recorded_tokens"] == 1800, keys["k1"])
check("24h: k1 unaccounted 1200 tokens, costed", keys["k1"]["unaccounted_tokens"] == 1200
      and keys["k1"]["unaccounted_cost"] > 0, keys["k1"])
check("24h: k2 (nothing recorded) all unaccounted", keys["k2"]["unaccounted_tokens"] == 500 and keys["k2"]["recorded_calls"] == 0)
check("24h: procmon's relayed call lands on procmon's own key", keys.get("k3", {}).get("recorded_calls") == 1
      and keys["k3"]["is_procmon"], keys.get("k3"))
check("24h: calls without a key are counted, not matched", w["unmatched_recorded"]["calls"] == 4, w["unmatched_recorded"])
check("24h: provider-wide unaccounted = billed - every recorded token", w["unaccounted_tokens"] == 3500 - (1800 + 11 + 44), w)
check("hourly drip: 3 hours with unaccounted usage", a["drip_hours"] == 3 and len(a["hourly"]) == 3, a["hourly"])
check("month to date and last month present", a["windows"]["mtd"]["billed_tokens"] > 0 or this_month > today - timedelta(days=1))
check("last month: only last month's day", a["windows"]["last_month"]["billed_tokens"] == 10110 + (10110 if (today - timedelta(days=1)) < this_month else 0),
      a["windows"]["last_month"]["billed_tokens"])
o = data["providers"]["openai"]
ok = {k["key_id"]: k for k in o["windows"]["7d"]["keys"]}["key_o1"]
check("OpenAI: calls billed from its report", ok["requests"] == 30, ok)
check("OpenAI: real dollars from its cost report", ok["billed_cost"] == 1.25, ok)
check("OpenAI: recorded through the hint", ok["recorded_calls"] == 20 and ok["unaccounted_tokens"] == 220, ok)
check("OpenAI 24h has no dollar figure (cost report is daily)", o["windows"]["24h"]["billed_cost"] is None)

pu._get = lambda *a: (_ for _ in ()).throw(RuntimeError("api.anthropic.com answered 401: invalid x-api-key"))
data = pu.refresh()
check("a bad admin key shows as an error, not a crash", "401" in data["errors"].get("anthropic", ""), data["errors"])

# ---- entering a key on the page -----------------------------------------------------------------------------------------
from flask import Flask  # noqa: E402
from procmon import ai_routes  # noqa: E402

app = Flask("t")
app.secret_key = "t"
app.add_url_rule("/login", "login", lambda: "sign in")
app.register_blueprint(ai_routes.bp)
c = app.test_client()
URL = "/api/ai/admin-key"
for k in ("ANTHROPIC_ADMIN_KEY", "OPENAI_ADMIN_KEY"):
    os.environ.pop(k)
GOOD, asked = "sk-ant-admin01-" + "G" * 40, []


def checker(url, params, headers):
    asked.append((url, headers))
    if GOOD not in str(headers) and "sk-admin-" not in str(headers):
        raise RuntimeError("api.anthropic.com answered 401: invalid x-api-key")
    return {"data": []}


pu._get = checker
check("nothing connected to begin with", pu.configured() == {"anthropic": False, "openai": False})
check("signed out: can't save a key", c.post(URL, json={"provider": "anthropic", "key": GOOD}).status_code == 302 and not asked)
with c.session_transaction() as s:
    s["authenticated"] = True


def refused(body, words):
    r = c.post(URL, json=body)
    return r.status_code == 400 and words in r.json["error"] and str(body.get("key") or "~") not in r.text and not pu.KEYS_FILE.exists()


check("a regular API key is refused before it's sent anywhere", refused({"provider": "anthropic", "key": "sk-ant-api03-" + "x" * 40}, "admin key") and not asked)
check("empty, broken, junk and unknown are refused", refused({"provider": "anthropic", "key": ""}, "Paste")
      and refused({"provider": "anthropic", "key": GOOD + "\nX: y"}, "whole key") and refused({"provider": "anthropic", "key": 5}, "Paste")
      and refused({"provider": "bank", "key": GOOD}, "Pick") and c.post(URL, data=b"[]", content_type="application/json").status_code == 400
      and c.post(URL, data="provider=x").status_code == 400 and not asked)
check("a key the provider turns down isn't saved", refused({"provider": "anthropic", "key": "sk-ant-admin01-" + "B" * 40}, "didn't accept"))
pu._get = lambda u, p, h: (_ for _ in ()).throw(RuntimeError("couldn't reach api.anthropic.com: " + h["x-api-key"]))
check("nor one it couldn't check, and an error never shows it", refused({"provider": "anthropic", "key": GOOD}, "isn't saved"))
pu._get = checker
r = c.post(URL, json={"provider": "anthropic", "key": "  " + GOOD + "\n"})
check("a good key is saved", r.status_code == 200 and r.json["configured"] == {"anthropic": True, "openai": False}
      and pu.admin_key("anthropic") == GOOD, r.text)
check("the reply doesn't hold it", GOOD not in r.text and r.json["key_source"] == {"anthropic": "entered", "openai": None})
check("only the owner's account can read the file", pu.KEYS_FILE.stat().st_mode & 0o777 == 0o600)
check("it isn't in the environment apps inherit", GOOD not in str(dict(os.environ)))
check("a report started with an old key is dropped", pu._state["data"] is None)
asked.clear()
data = pu.refresh()
check("the report is read with it, no restart", data["configured"]["anthropic"] and asked and all(GOOD in str(h) for _u, h in asked), data["errors"])
c.post(URL, json={"provider": "openai", "key": "sk-admin-" + "O" * 40})
check("both can be saved", pu.configured() == {"anthropic": True, "openai": True})
os.environ["ANTHROPIC_ADMIN_KEY"] = "sk-ant-admin01-env"
check("the entered key wins over .env", pu.admin_key("anthropic") == GOOD)
os.environ.pop("ANTHROPIC_ADMIN_KEY")
r = c.delete(URL, json={"provider": "anthropic"})
check("removing one leaves the other", r.json["configured"] == {"anthropic": False, "openai": True}, r.text)

print("\n%d failed" % len(failures) if failures else "\nall passed")
sys.exit(1 if failures else 0)
