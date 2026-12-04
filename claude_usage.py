#!/usr/bin/python3
# ----------------------------------------------------------------------------
# Module     : procmon/claude_usage.py
# Description: Claude Code subscription usage: the live 5-hour window, how fast it's being used, and what to do before
#              it resets -- plain arithmetic over the sessions' own transcripts, no AI (asked 12/04: "a live AI report
#              and trending report over the past history of my usage of Claude ... suggest ways to either curb or
#              increase my usage before my session restarts ... This should not use AI ... I want to make sure that
#              I'm maximizing usage of my membership").
#
#              How the plan meters it, as the transcripts show it:
#                - A window opens with the first message after the last one closed, at that minute rounded down to
#                  the 10 minutes, and resets 5 hours later. Checked against every limit hit on record: first message
#                  6:06 -> "resets 11am", 4:19pm -> "resets 9:10pm".
#                - Hitting the limit writes a synthetic message, error "rate_limit": "You've hit your session limit ·
#                  resets 3pm (America/New_York)". The usage in that window up to the first such message is one reading
#                  of the limit.
#              Usage is measured as the API-list-price equivalent of every response (ai_usage.cost_of), since that
#              weighs models and cache reads roughly as the plan does. The limit is the median of the recent readings,
#              in the same unit, so the two always compare like with like. It is an estimate: chats on claude.ai count
#              against the same limit but aren't in these transcripts.
# ----------------------------------------------------------------------------

from __future__ import annotations

import glob
import json
import os
import re
import statistics
import threading
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from procmon import ai_usage

ET = ZoneInfo("America/New_York")
PROJECTS = os.path.expanduser("~/.claude/projects")
WINDOW = timedelta(hours=5)
GRAIN_MIN = 10                      # a window's start is its first message rounded down to this many minutes
RECENT_RATE = timedelta(minutes=30)  # "your pace right now"
CAP_READINGS = 5                    # the limit is the median of this many most recent hits
HISTORY_DAYS = 45
_RESET = re.compile(r"resets\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)", re.I)

_lock = threading.Lock()
_files = {}                         # path -> {"size", "offset", "project"}
_responses = {}                     # message id -> (utc time, model, cost or None, output tokens, session id, project)
_hits = {}                          # (time iso, text) -> (utc time, text)


def _project_of(path):
    d = os.path.dirname(path)
    if os.path.basename(d) == "subagents":
        d = os.path.dirname(os.path.dirname(d))
    name = os.path.basename(d)
    return name.split("-Development-")[-1].split("--claude-worktrees-")[0] or name


def _text_of(content):
    if isinstance(content, str):
        return content
    return " ".join(x.get("text", "") for x in content or [] if isinstance(x, dict))


def _read_line(line, project):
    if '"rate_limit"' in line:
        try:
            d = json.loads(line)
        except ValueError:
            return
        if d.get("error") == "rate_limit" and d.get("timestamp"):
            text = _text_of((d.get("message") or {}).get("content"))
            t = _when(d["timestamp"])
            if t:
                _hits[(d["timestamp"], text)] = (t, text)
        return
    if '"usage"' not in line or '"assistant"' not in line:
        return
    try:
        d = json.loads(line)
    except ValueError:
        return
    m = d.get("message") or {}
    u, model, mid = m.get("usage"), m.get("model") or "", m.get("id")
    if d.get("type") != "assistant" or not u or not mid or model.startswith("<"):
        return
    t = _when(d.get("timestamp"))
    if t is None:
        return
    cost = ai_usage.cost_of(model, u.get("input_tokens") or 0, u.get("output_tokens") or 0,
                            u.get("cache_creation_input_tokens") or 0, u.get("cache_read_input_tokens") or 0,
                            ((u.get("server_tool_use") or {}).get("web_search_requests")) or 0)
    # a reply is logged once per content block with the same id: the last copy has the final usage
    _responses[mid] = (t, model, cost, u.get("output_tokens") or 0, d.get("sessionId") or "?", project)


def _when(ts):
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None


def refresh():
    """Read whatever the transcripts gained since the last call (only the new bytes of a file that grew)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=HISTORY_DAYS + 7)).timestamp()
    paths = glob.glob(os.path.join(PROJECTS, "*", "*.jsonl")) + \
        glob.glob(os.path.join(PROJECTS, "*", "*", "subagents", "*.jsonl"))
    with _lock:
        for path in paths:
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_mtime < cutoff:
                continue
            seen = _files.get(path)
            if seen and seen["size"] == st.st_size:
                continue
            offset = seen["offset"] if seen and st.st_size > seen["size"] else 0
            project = _project_of(path)
            try:
                with open(path, "rb") as f:
                    f.seek(offset)
                    data = f.read()
            except OSError:
                continue
            end = data.rfind(b"\n") + 1          # a half-written last line waits for the next read
            for raw in data[:end].splitlines():
                _read_line(raw.decode("utf-8", "replace"), project)
            _files[path] = {"size": offset + end, "offset": offset + end}


def _floor(t):
    return t.replace(minute=t.minute - t.minute % GRAIN_MIN, second=0, microsecond=0)


def _reset_at(hit_time, text):
    """The reset a limit message names ("resets 3:10am"), as a time after the hit."""
    m = _RESET.search(text or "")
    if not m:
        return None
    h = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "pm" else 0)
    local = hit_time.astimezone(ET)
    r = local.replace(hour=h, minute=int(m.group(2) or 0), second=0, microsecond=0)
    if r <= local:
        r += timedelta(days=1)
    return r.astimezone(timezone.utc)


def windows():
    """Every 5-hour window since the history starts, oldest first, with its usage and any limit hit in it."""
    with _lock:
        rows = sorted(_responses.values())
        hits = sorted(_hits.values())
    out, cur = [], None
    for t, model, cost, out_tok, sid, project in rows:
        if cur is None or t >= cur["end"]:
            start = _floor(t)
            cur = {"start": start, "end": start + WINDOW, "used": 0.0, "responses": 0, "unpriced": 0,
                   "models": defaultdict(float), "projects": defaultdict(float), "sessions": set(), "times": [],
                   "hit": None, "used_at_hit": None}
            out.append(cur)
        cur["responses"] += 1
        cur["sessions"].add(sid)
        if cost is None:
            cur["unpriced"] += 1
            cost = 0.0
        cur["used"] += cost
        cur["models"][model] += cost
        cur["projects"][project] += cost
        cur["times"].append((t, cost))
    for t, text in hits:
        w = next((w for w in out if w["start"] <= t < w["end"] + timedelta(minutes=GRAIN_MIN)), None)
        if w is None or w["hit"] is not None:
            continue
        w["hit"] = t
        w["used_at_hit"] = sum(c for x, c in w["times"] if x < t)
        r = _reset_at(t, text)
        if r and abs((r - w["end"]).total_seconds()) <= GRAIN_MIN * 60:
            w["end"] = r                         # the plan's own word on when it resets
        w["kind"] = "weekly" if "week" in text.lower() else "5-hour"
        w["extra_out"] = "out of usage credits" in text.lower()
    return out


def limit_estimate(ws=None, override=None):
    """The 5-hour limit, in API-price dollars: the median of the most recent hits (or PROCMON_CLAUDE_WINDOW_LIMIT)."""
    override = override if override is not None else os.environ.get("PROCMON_CLAUDE_WINDOW_LIMIT")
    readings = [{"at": w["hit"], "used": w["used_at_hit"]} for w in (ws if ws is not None else windows())
                if w.get("hit") and w.get("kind") != "weekly" and w["used_at_hit"]]
    recent = readings[-CAP_READINGS:]
    if override:
        try:
            return {"limit": float(override), "basis": "set by PROCMON_CLAUDE_WINDOW_LIMIT", "readings": readings}
        except ValueError:
            pass
    if not recent:
        return {"limit": None, "basis": "no limit hit on record yet", "readings": readings}
    return {"limit": statistics.median(r["used"] for r in recent),
            "basis": f"median of the last {len(recent)} times you hit it", "readings": readings}


def _clock(t):
    s = t.astimezone(ET).strftime("%-I:%M%p").lower().replace(":00", "")
    return s


def _dur(td):
    m = max(0, int(td.total_seconds() // 60))
    return f"{m // 60}h {m % 60:02d}m" if m >= 60 else f"{m} min"


def pace(now=None, ws=None, limit=None):
    """The window that's open (or the one that would open next) and what to do before it resets."""
    now = now or datetime.now(timezone.utc)
    ws = ws if ws is not None else windows()
    limit = limit if limit is not None else limit_estimate(ws)["limit"]
    cur = ws[-1] if ws and ws[-1]["end"] > now else None
    if cur is None:
        start = _floor(now)
        return {"open": False, "limit": limit, "would_start": start.isoformat(), "would_reset": (start + WINDOW).isoformat(),
                "advice": [f"No window is open. Your next message starts one, and it resets at {_clock(start + WINDOW)}.",
                           (f"A full window is worth about ${limit:,.0f} of usage. Line up the work you want done "
                            "(queues, long refactors, several sessions at once) and start it together, so the whole "
                            "5 hours gets used.") if limit else
                           "Hit the limit once and the report can tell you how much a window is worth."]}
    used, start, end = cur["used"], cur["start"], cur["end"]
    elapsed, left = now - start, end - now
    recent = sum(c for t, c in cur["times"] if t >= now - RECENT_RATE)
    window_rate = used / max(elapsed.total_seconds() / 3600, 1 / 60)
    recent_rate = recent / (RECENT_RATE.total_seconds() / 3600)
    last = cur["times"][-1][0] if cur["times"] else start
    idle = now - last
    rate = recent_rate if idle < RECENT_RATE else 0.0         # nothing for half an hour: paused, not slow
    hours_left = left.total_seconds() / 3600
    out = {"open": True, "start": start.isoformat(), "reset": end.isoformat(), "used": used, "limit": limit,
           "elapsed_min": elapsed.total_seconds() / 60, "left_min": left.total_seconds() / 60,
           "rate_now": rate, "rate_window": window_rate, "idle_min": max(idle.total_seconds(), 0) / 60,
           "sessions": len(cur["sessions"]), "hit": cur["hit"].isoformat() if cur.get("hit") else None,
           "models": dict(cur["models"]), "projects": dict(cur["projects"])}
    advice = []
    if cur.get("hit"):
        advice.append(f"You hit the limit at {_clock(cur['hit'])}; it resets at {_clock(end)} ({_dur(left)}). "
                      "Queue up what's next so it starts the minute it resets.")
        out["advice"] = advice
        return out
    if not limit:
        advice.append(f"${used:,.0f} used so far in this window, ${rate:.0f}/h right now; it resets at {_clock(end)}. "
                      "No limit hit on record yet, so there's no ceiling to pace against.")
        out["advice"] = advice
        return out
    room = max(limit - used, 0.0)
    need = room / max(hours_left, 1 / 60)                      # the pace that ends the window exactly at the limit
    projected = used + rate * hours_left
    out.update({"room": room, "need_rate": need, "projected": projected, "projected_pct": projected / limit * 100})
    if rate > 0 and projected > limit:
        hit_at = now + timedelta(hours=room / rate)
        lost = end - hit_at
        out["hit_at"] = hit_at.isoformat()
        advice.append(f"At ${rate:.0f}/h you'll hit the limit around {_clock(hit_at)}, {_dur(lost)} before it resets at "
                      f"{_clock(end)}.")
        advice.append(f"To make it last to the reset, ease to about ${need:.0f}/h ({need / rate * 100:.0f}% of now): "
                      "fewer sessions at once, Sonnet for subagents and simple edits, or save the heavy work for the "
                      "next window." if lost > timedelta(minutes=20) else
                      "That's close to the reset, so this is about right: you'll use nearly all of it.")
    else:
        pct = projected / limit * 100
        advice.append(f"At this pace you'll finish the window at about {pct:.0f}% of the limit, leaving ${limit - projected:,.0f} "
                      f"unused when it resets at {_clock(end)}." if rate > 0 else
                      f"Nothing running for {_dur(idle)}. ${room:,.0f} of this window is left, and it resets at {_clock(end)} "
                      f"({_dur(left)}).")
        if need >= 1:
            times = f" ({need / rate:.1f}x your pace now)" if rate > 0 else ""
            advice.append(f"To use it all by {_clock(end)}, run about ${need:.0f}/h{times}: start another session, run a "
                          "queue (/process-issues, /process-forkast...), or hand a long task to Opus.")
    out["advice"] = advice
    return out


def report(now=None):
    """Everything the page shows: the live window, the limit and its readings, and the trends."""
    now = now or datetime.now(timezone.utc)
    refresh()
    ws = windows()
    lim = limit_estimate(ws)
    limit = lim["limit"]
    since = now - timedelta(days=HISTORY_DAYS)
    recent = [w for w in ws if w["end"] > since]
    days = defaultdict(lambda: {"used": 0.0, "windows": 0, "hits": 0})
    hours = defaultdict(float)
    models = defaultdict(float)
    for w in recent:
        d = days[w["start"].astimezone(ET).date().isoformat()]
        d["windows"] += 1
        d["hits"] += 1 if w.get("hit") else 0
        for t, c in w["times"]:
            days[t.astimezone(ET).date().isoformat()]["used"] += c
            hours[t.astimezone(ET).hour] += c
        for m, c in w["models"].items():
            models[m] += c
    span = max((now - min((w["start"] for w in recent), default=now)).days, 1)
    week = [w for w in ws if w["end"] > now - timedelta(days=7)]
    prev = [w for w in ws if now - timedelta(days=14) < w["end"] <= now - timedelta(days=7)]
    closed = [w for w in week if w["end"] <= now]

    def util(group):
        return statistics.mean(min(w["used"] / limit, 1.0) for w in group) * 100 if limit and group else None

    trend = []
    wk_used, prev_used = sum(w["used"] for w in week), sum(w["used"] for w in prev)
    if prev_used:
        trend.append(f"Last 7 days: ${wk_used:,.0f}, {'up' if wk_used >= prev_used else 'down'} "
                     f"{abs(wk_used - prev_used) / prev_used * 100:.0f}% on the 7 before (${prev_used:,.0f}).")
    if limit and closed:
        u = util(closed)
        full = sum(1 for w in closed if w.get("hit") or w["used"] >= 0.9 * limit)
        trend.append(f"{len(closed)} windows closed this week, using {u:.0f}% of the limit on average; {full} ran to "
                     f"the limit (or within 10%). The unused part was about ${sum(max(limit - w['used'], 0) for w in closed):,.0f}.")
    if hours:
        best = sorted(hours.items(), key=lambda kv: -kv[1])[:3]
        trend.append("You use it most around " + ", ".join(
            datetime(2000, 1, 1, h).strftime("%-I%p").lower() for h, _ in sorted(best)) + ".")
    return {
        "now": now.isoformat(), "pace": pace(now, ws, limit), "limit": limit, "limit_basis": lim["basis"],
        "readings": [{"at": r["at"].isoformat(), "used": r["used"]} for r in lim["readings"]][-10:],
        "trend": trend,
        "days": [{"day": k, **v} for k, v in sorted(days.items())],
        "hours": [hours.get(h, 0.0) / span for h in range(24)],
        "models": sorted(({"model": k, "used": v} for k, v in models.items()), key=lambda x: -x["used"]),
        "windows": [{"start": w["start"].isoformat(), "end": w["end"].isoformat(), "used": w["used"],
                     "responses": w["responses"], "sessions": len(w["sessions"]), "hit": bool(w.get("hit")),
                     "pct": (w["used"] / limit * 100) if limit else None,
                     "top": sorted(w["projects"].items(), key=lambda kv: -kv[1])[:3]}
                    for w in reversed(ws[-40:])],
        "week": {"used": wk_used, "prev": prev_used, "windows": len(week), "util": util(closed)},
        "unpriced": sum(w["unpriced"] for w in recent),
    }


if __name__ == "__main__":
    r = report()
    p = r["pace"]
    print(f"limit ~${r['limit'] or 0:.0f} ({r['limit_basis']})")
    for line in p["advice"] + r["trend"]:
        print("-", line)
