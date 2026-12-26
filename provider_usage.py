"""Every AI API call billed to your keys, from the providers' own usage reports, next to what procmon recorded (asked
12/21: "i need to see all of the api calls- including ones outside my projects that may be leaking/slow draw").

procmon only sees the apps it launched with its hook. Anything else billed to the same keys -- a hand-run script, a
terminal `claude` on the API key, procmon's own tips, another computer, a leaked key -- only shows up in the providers'
reports. This module pulls those reports per API key and per hour and subtracts what procmon recorded for the same key
and hour; what's left is "unaccounted".

Keys: ANTHROPIC_ADMIN_KEY (sk-ant-admin01-..., Claude Console > Settings > Admin keys) and OPENAI_ADMIN_KEY
(sk-admin-..., OpenAI platform > Organization > Admin keys). Regular API keys can't read usage. The owner enters them on
Usage > AI API, on the web or in the iPhone app (asked 12/26: "can you make a space in procmon where i can enter it").
They're kept in ~/.config/procmon/admin_keys.json, readable by the owner's account only, and never in this process's
environment (the apps procmon starts inherit that), a log or a reply. One in procmon's .env works too; the entered one wins.

Matching: the shim records a redacted hint of the key each call used, in Anthropic's own format (first 16 characters,
"...", last 4 -- what the Console shows, never the key). A call procmon relayed is billed to procmon's own key and is
recorded as "procmon:<provider>". Calls recorded before the hint existed have no key, so per-key "unaccounted" is
only exact for hours after the apps restarted onto shim v3; the provider-wide line is exact either way.

The reports lag (Anthropic ~30 min, and the current hour/day only appears once it ends), so both sides are compared
over the same finished buckets. Refreshed every 15 minutes in the background, cached in memory.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import text

from procmon import ai_usage
from procmon.db import get_session

log = logging.getLogger(__name__)

REFRESH_SECONDS = 15 * 60
HOURS = 48
WINDOWS = ("24h", "7d", "30d", "mtd", "last_month")


def _month_starts(now=None):
    """(this month's start, last month's start), UTC."""
    now = now or datetime.now(timezone.utc)
    this = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last = (this - timedelta(days=1)).replace(day=1)
    return this, last


def _daily_start(now):
    """Daily buckets reach back to the start of last month (and at least 30 days)."""
    return min(_month_starts(now)[1], (now - timedelta(days=30)).replace(hour=0, minute=0, second=0, microsecond=0))
_state = {"at": 0.0, "data": None, "running": False, "epoch": 0}      # epoch: a report read with an old key is dropped
_lock = threading.Lock()


def _hint(key):
    """A key's redacted hint, as Anthropic's Console shows it."""
    return key[:16] + "..." + key[-4:] if key and len(key) > 24 else None


def hints_match(a, b):
    if not a or not b or "..." not in a or "..." not in b:
        return False
    pa, sa = a.split("...", 1)
    pb, sb = b.split("...", 1)
    n = min(len(sa), len(sb))
    return n >= 3 and sa[-n:] == sb[-n:] and (pa.startswith(pb) or pb.startswith(pa))


KEYS_FILE = Path.home() / ".config" / "procmon" / "admin_keys.json"
# provider -> .env name, how its admin keys start, its name, a free read that only an admin key can do
ADMIN = {"anthropic": ("ANTHROPIC_ADMIN_KEY", "sk-ant-admin", "Claude", "https://api.anthropic.com/v1/organizations/api_keys"),
         "openai": ("OPENAI_ADMIN_KEY", "sk-admin-", "OpenAI", "https://api.openai.com/v1/organization/projects")}
_keys_lock = threading.Lock()


def _saved_keys():
    try:
        data = json.loads(KEYS_FILE.read_text())
        return {p: k for p, k in data.items() if p in ADMIN and isinstance(k, str) and k}
    except (OSError, ValueError, AttributeError):
        return {}


def admin_key(provider):
    return _saved_keys().get(provider) or os.environ.get(ADMIN[provider][0]) or None


def configured():
    return {p: bool(admin_key(p)) for p in ADMIN}


def key_source():
    """Where each admin key is from: "entered" (the page or the app, which can remove it), "env", or None."""
    saved = _saved_keys()
    return {p: "entered" if saved.get(p) else "env" if os.environ.get(ADMIN[p][0]) else None for p in ADMIN}


def _write_keys(keys):
    KEYS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = KEYS_FILE.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)                 # so the new file gets its own permissions, never a leftover's
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(keys, f)
    os.replace(tmp, KEYS_FILE)


def _headers(provider, key):
    return {"x-api-key": key, "anthropic-version": "2023-06-01"} if provider == "anthropic" else {"Authorization": "Bearer " + key}


def save_key(provider, key):
    """Checks the key with the provider (a free read), then keeps it. Raises ValueError with words for the owner; no
    message ever holds the key."""
    if provider not in ADMIN:
        raise ValueError("Pick Claude or OpenAI.")
    _env, prefix, name, url = ADMIN[provider]
    key = key.strip() if isinstance(key, str) else ""
    if not key:
        raise ValueError("Paste the key first.")
    if not re.fullmatch(r"[\x21-\x7e]{20,400}", key):
        raise ValueError("That doesn't look like a whole key. Copy it again and paste it here.")
    if not key.startswith(prefix):
        raise ValueError("That isn't a %s admin key: those start with %s. A regular API key can't read what's billed." % (name, prefix))
    try:
        _get(url, {"limit": 1}, _headers(provider, key))
    except RuntimeError as e:
        words = str(e).replace(key, "the key")
        if re.search(r"answered 40[13]", words):
            raise ValueError("%s didn't accept that key. Check that it's an admin key and still active." % name) from None
        raise ValueError("Couldn't check the key, so it isn't saved: %s" % words) from None
    with _keys_lock:
        _write_keys(dict(_saved_keys(), **{provider: key}))
    _forget()


def remove_key(provider):
    with _keys_lock:
        keys = _saved_keys()
        if keys.pop(provider, None):
            _write_keys(keys)
    _forget()


def _forget():
    """The next read asks the providers again."""
    with _lock:
        _state.update(at=0.0, data=None, epoch=_state["epoch"] + 1)


def _get(url, params, headers):
    query = urllib.parse.urlencode(params, doseq=True)
    request = urllib.request.Request(url + ("?" + query if query else ""),
                                     headers=dict({"User-Agent": "procmon"}, **headers))
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode())
            message = (body.get("error") or {}).get("message") if isinstance(body.get("error"), dict) else body.get("error")
        except Exception:
            message = None
        raise RuntimeError("%s answered %d%s" % (url.split("/")[2], e.code, ": " + message if message else ""))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise RuntimeError("couldn't reach %s: %s" % (url.split("/")[2], e))


def _pages(fetch):
    """Follows next_page while has_more; at most 20 pages."""
    out, page = [], None
    for _ in range(20):
        data = fetch(page)
        out.extend(data.get("data") or [])
        if not data.get("has_more") or not data.get("next_page"):
            break
        page = data["next_page"]
    return out


def _floor_hour(now):
    return now.replace(minute=0, second=0, microsecond=0)


# ---- Anthropic -------------------------------------------------------------------------------------------------------

def _anthropic():
    headers = _headers("anthropic", admin_key("anthropic"))
    base = "https://api.anthropic.com/v1/organizations"
    keys, after = [], None
    for _ in range(10):
        params = {"limit": 1000}
        if after:
            params["after_id"] = after
        data = _get(base + "/api_keys", params, headers)
        keys.extend(data.get("data") or [])
        if not data.get("has_more"):
            break
        after = data.get("last_id")
    now = datetime.now(timezone.utc)
    rows = []
    for width, start, limit in (("1h", _floor_hour(now) - timedelta(hours=HOURS), HOURS),
                                ("1d", _daily_start(now), 31)):
        def fetch(page, width=width, start=start, limit=limit):
            params = [("starting_at", start.strftime("%Y-%m-%dT%H:%M:%SZ")), ("bucket_width", width),
                      ("limit", limit), ("group_by[]", "api_key_id"), ("group_by[]", "model")]
            if page:
                params.append(("page", page))
            return _get(base + "/usage_report/messages", params, headers)
        for bucket in _pages(fetch):
            for r in bucket.get("results") or []:
                cache = r.get("cache_creation") or {}
                tokens_in = int(r.get("uncached_input_tokens") or 0)
                cache_write = int(cache.get("ephemeral_5m_input_tokens") or 0) + int(cache.get("ephemeral_1h_input_tokens") or 0)
                cache_read = int(r.get("cache_read_input_tokens") or 0)
                out = int(r.get("output_tokens") or 0)
                searches = int((r.get("server_tool_use") or {}).get("web_search_requests") or 0)
                model = r.get("model")
                rows.append({"width": width, "start": bucket["starting_at"], "key_id": r.get("api_key_id"), "model": model,
                             "tokens_in": tokens_in + cache_write + cache_read, "tokens_out": out, "requests": None,
                             "cost": ai_usage.cost_of(model, tokens_in, out, cache_write, cache_read, searches)})
    return {"keys": [{"id": k["id"], "name": k.get("name"), "hint": k.get("partial_key_hint"), "status": k.get("status"),
                      "created_at": k.get("created_at")} for k in keys],
            "rows": rows, "own_hint": _hint(os.environ.get("ANTHROPIC_API_KEY", "")),
            "cost_note": "estimated at list prices from tokens"}


# ---- OpenAI ----------------------------------------------------------------------------------------------------------

def _openai():
    headers = _headers("openai", admin_key("openai"))
    base = "https://api.openai.com/v1/organization"
    keys = []
    try:
        projects = _get(base + "/projects", {"limit": 100}, headers).get("data") or []
        for project in projects:
            for k in _get(base + "/projects/%s/api_keys" % project["id"], {"limit": 100}, headers).get("data") or []:
                keys.append({"id": k.get("id"), "name": k.get("name"), "hint": re.sub(r"(\*+|…|\.{3,})", "...", k.get("redacted_value") or "", count=1),
                             "status": "active", "created_at": k.get("created_at"), "project": project.get("name")})
    except RuntimeError as e:
        log.warning("openai keys: %s", e)
    now = datetime.now(timezone.utc)
    rows = []
    for width, start, limit in (("1h", _floor_hour(now) - timedelta(hours=HOURS), HOURS),
                                ("1d", _daily_start(now), 31)):
        def fetch(page, width=width, start=start, limit=limit):
            params = [("start_time", int(start.timestamp())), ("bucket_width", width), ("limit", limit),
                      ("group_by", "api_key_id"), ("group_by", "model")]
            if page:
                params.append(("page", page))
            return _get(base + "/usage/completions", params, headers)
        for bucket in _pages(fetch):
            for r in bucket.get("results") or []:
                rows.append({"width": width, "start": datetime.fromtimestamp(bucket["start_time"], timezone.utc)
                             .strftime("%Y-%m-%dT%H:%M:%SZ"), "key_id": r.get("api_key_id"), "model": r.get("model"),
                             "tokens_in": int(r.get("input_tokens") or 0), "tokens_out": int(r.get("output_tokens") or 0),
                             "requests": int(r.get("num_model_requests") or 0), "cost": None})
    # OpenAI's real dollars per key per day (procmon has no OpenAI price list and never guesses one)
    try:
        start = _daily_start(now)
        costs = _pages(lambda page: _get(base + "/costs", [("start_time", int(start.timestamp())), ("bucket_width", "1d"),
                                                            ("limit", 62), ("group_by", "api_key_id")]
                                         + ([("page", page)] if page else []), headers))
        for bucket in costs:
            for r in bucket.get("results") or []:
                rows.append({"width": "1d$", "start": datetime.fromtimestamp(bucket["start_time"], timezone.utc)
                             .strftime("%Y-%m-%dT%H:%M:%SZ"), "key_id": r.get("api_key_id"), "model": None,
                             "tokens_in": 0, "tokens_out": 0, "requests": None,
                             "cost": float((r.get("amount") or {}).get("value") or 0)})
    except RuntimeError as e:
        log.warning("openai costs: %s", e)
    return {"keys": keys, "rows": rows, "own_hint": _hint(os.environ.get("OPENAI_API_KEY", "")),
            "cost_note": "OpenAI's own dollars, per day"}


# ---- procmon's side --------------------------------------------------------------------------------------------------

def _recorded(provider):
    """procmon's calls per key hint per hour (48h) and per day (30d), over billable statuses."""
    since_h = _floor_hour(datetime.utcnow()) - timedelta(hours=HOURS)
    since_d = _daily_start(datetime.now(timezone.utc)).replace(tzinfo=None)
    sql = """SELECT date_trunc(:unit, created_at) AS start, key_hint, COUNT(*) AS calls,
                    COALESCE(SUM(input_tokens + cache_write_tokens + cache_read_tokens), 0) AS tokens_in,
                    COALESCE(SUM(output_tokens), 0) AS tokens_out, COALESCE(SUM(cost), 0) AS cost
             FROM procmon.ai_calls
             WHERE provider = :provider AND status <> 'blocked' AND created_at >= :since
             GROUP BY 1, 2"""
    out = []
    with get_session() as db:
        for unit, since, width in (("hour", since_h, "1h"), ("day", since_d, "1d")):
            for r in db.execute(text(sql).bindparams(unit=unit, provider=provider, since=since)).mappings():
                out.append({"width": width, "start": r["start"].strftime("%Y-%m-%dT%H:%M:%SZ"), "hint": r["key_hint"],
                            "calls": r["calls"], "tokens_in": int(r["tokens_in"]), "tokens_out": int(r["tokens_out"]),
                            "cost": float(r["cost"])})
    return out


# ---- putting them together --------------------------------------------------------------------------------------------

def _window_buckets(width, rows, window):
    """The starts of the finished buckets the provider reported, limited to the window."""
    now = datetime.now(timezone.utc)
    this_month, last_month = _month_starts(now)
    lo, hi = {"24h": (now - timedelta(hours=24), now), "7d": (now - timedelta(days=7), now),
              "30d": (now - timedelta(days=30), now), "mtd": (this_month, now),
              "last_month": (last_month, this_month)}[window]
    starts = sorted({r["start"] for r in rows if r["width"] == width})
    when = lambda s: datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return [s for s in starts if lo <= when(s) < hi]


def _reconcile(provider, report):
    recorded = _recorded(provider)
    own = report.get("own_hint")
    keys = {k["id"]: dict(k, hints=[k.get("hint")] if k.get("hint") else []) for k in report["keys"]}

    def key_for_hint(hint):
        if hint == "procmon:" + provider:
            hint = own
        for k in keys.values():
            if hints_match(hint, k.get("hint")):
                return k["id"]
        return None

    windows = {}
    for window in WINDOWS:
        width = "1h" if window == "24h" else "1d"
        starts = set(_window_buckets(width, report["rows"], window))
        per_key = {}

        def slot(key_id):
            return per_key.setdefault(key_id, {"billed_in": 0, "billed_out": 0, "billed_cost": 0.0, "billed_cost_known": True,
                                               "requests": 0, "recorded_calls": 0, "recorded_in": 0, "recorded_out": 0,
                                               "recorded_cost": 0.0, "models": {}})
        for r in report["rows"]:
            if r["width"] == width and r["start"] in starts:
                s = slot(r["key_id"])
                s["billed_in"] += r["tokens_in"]
                s["billed_out"] += r["tokens_out"]
                s["requests"] += r["requests"] or 0
                if r["cost"] is None:
                    if provider != "openai":            # OpenAI's dollars come from its cost report rows below
                        s["billed_cost_known"] = False
                else:
                    s["billed_cost"] += r["cost"]
                if r["model"]:
                    s["models"][r["model"]] = s["models"].get(r["model"], 0) + r["tokens_in"] + r["tokens_out"]
            if provider == "openai" and r["width"] == "1d$" and (window != "24h") and r["start"] in starts:
                s = slot(r["key_id"])
                s["billed_cost"] += r["cost"] or 0
                s["real_dollars"] = True
        unmatched = {"calls": 0, "tokens": 0, "cost": 0.0}
        for r in recorded:
            if r["width"] != width or r["start"] not in starts:
                continue
            key_id = key_for_hint(r["hint"]) if r["hint"] else None
            if key_id is None:
                unmatched["calls"] += r["calls"]
                unmatched["tokens"] += r["tokens_in"] + r["tokens_out"]
                unmatched["cost"] += r["cost"]
                continue
            s = slot(key_id)
            s["recorded_calls"] += r["calls"]
            s["recorded_in"] += r["tokens_in"]
            s["recorded_out"] += r["tokens_out"]
            s["recorded_cost"] += r["cost"]
        rows = []
        for key_id, s in per_key.items():
            k = keys.get(key_id) or {"id": key_id, "name": None if key_id else "No key (Console, Workbench)", "hint": None}
            if provider == "openai":
                s["billed_cost_known"] = bool(s.get("real_dollars"))
            billed_tokens = s["billed_in"] + s["billed_out"]
            recorded_tokens = s["recorded_in"] + s["recorded_out"]
            rows.append({"key_id": key_id, "name": k.get("name"), "hint": k.get("hint"), "status": k.get("status"),
                         "project": k.get("project"), "is_procmon": bool(own and hints_match(own, k.get("hint"))),
                         "billed_tokens": billed_tokens, "billed_cost": round(s["billed_cost"], 4) if s["billed_cost_known"] else None,
                         "requests": s["requests"] or None, "recorded_calls": s["recorded_calls"],
                         "recorded_tokens": recorded_tokens, "recorded_cost": round(s["recorded_cost"], 4),
                         "unaccounted_tokens": max(billed_tokens - recorded_tokens, 0),
                         "unaccounted_cost": round(max(s["billed_cost"] - s["recorded_cost"], 0), 4) if s["billed_cost_known"] else None,
                         "models": sorted(s["models"], key=lambda m: -s["models"][m])})
        rows.sort(key=lambda r: -(r["unaccounted_cost"] or 0) - r["unaccounted_tokens"] / 1e9)
        billed = sum(r["billed_tokens"] for r in rows)
        rec_all = sum(r["tokens_in"] + r["tokens_out"] for r in recorded if r["width"] == width and r["start"] in starts)
        cost_known = all(r["billed_cost"] is not None for r in rows)
        billed_cost = sum(r["billed_cost"] or 0 for r in rows)
        rec_cost = sum(r["cost"] for r in recorded if r["width"] == width and r["start"] in starts)
        windows[window] = {"keys": rows, "billed_tokens": billed, "recorded_tokens": rec_all,
                           "unaccounted_tokens": max(billed - rec_all, 0),
                           "billed_cost": round(billed_cost, 4) if cost_known else None,
                           "recorded_cost": round(rec_cost, 4),
                           "unaccounted_cost": round(max(billed_cost - rec_cost, 0), 4) if cost_known else None,
                           "unmatched_recorded": unmatched,
                           "first": min(starts) if starts else None, "last": max(starts) if starts else None}

    # the last 48 hours, hour by hour: billed vs recorded, the shape of a slow drip
    hours = sorted({r["start"] for r in report["rows"] if r["width"] == "1h"})
    hourly = []
    for start in hours:
        billed = [r for r in report["rows"] if r["width"] == "1h" and r["start"] == start]
        rec = [r for r in recorded if r["width"] == "1h" and r["start"] == start]
        b_tokens = sum(r["tokens_in"] + r["tokens_out"] for r in billed)
        r_tokens = sum(r["tokens_in"] + r["tokens_out"] for r in rec)
        b_cost = sum(r["cost"] or 0 for r in billed) if all(r["cost"] is not None for r in billed) else None
        hourly.append({"start": start, "billed_tokens": b_tokens, "recorded_tokens": r_tokens,
                       "unaccounted_tokens": max(b_tokens - r_tokens, 0),
                       "unaccounted_cost": round(max(b_cost - sum(r["cost"] for r in rec), 0), 4) if b_cost is not None else None,
                       "keys": sorted({r["key_id"] or "" for r in billed})})
    quiet = [h for h in hourly if h["unaccounted_tokens"] > 0]
    return {"windows": windows, "hourly": hourly, "cost_note": report["cost_note"],
            "drip_hours": len(quiet), "hours": len(hourly), "key_count": len(keys)}


def refresh():
    with _lock:
        epoch = _state["epoch"]
    out = {"configured": configured(), "providers": {}, "errors": {}, "at": datetime.now(timezone.utc).isoformat()}
    for provider, fetch in (("anthropic", _anthropic), ("openai", _openai)):
        if not out["configured"][provider]:
            continue
        try:
            out["providers"][provider] = _reconcile(provider, fetch())
        except Exception as e:
            log.warning("provider usage %s: %s", provider, e)
            out["errors"][provider] = str(e)
    with _lock:
        if epoch == _state["epoch"]:
            _state.update(at=time.time(), data=out)
    return out


def _refresh_in_background():
    with _lock:
        if _state["running"]:
            return
        _state["running"] = True

    def run():
        try:
            refresh()
        finally:
            with _lock:
                _state["running"] = False
    threading.Thread(target=run, daemon=True, name="provider-usage").start()


def summary(force=False):
    """The cached reconciliation; a stale one starts a refresh in the background. force waits for a fresh one (at most
    once a minute, the providers' polling guidance)."""
    with _lock:
        data, at = _state["data"], _state["at"]
    if force and time.time() - at > 60:
        return refresh()
    if data is None:
        if not any(configured().values()):
            return {"configured": configured(), "providers": {}, "errors": {}, "at": None}
        return refresh()
    if time.time() - at > REFRESH_SECONDS:
        _refresh_in_background()
    return data

