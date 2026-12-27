#!/usr/bin/python3
# ----------------------------------------------------------------------------
# Module     : procmon/ai_recap.py
# Description: The daily AI usage email, sent at 5 PM Eastern: today (midnight to the send), the last 7 days
#              and the month so far. Plain arithmetic over what
#              procmon already records -- no AI writes it (asked 11/07: "daily ai usage recap ... email", "that
#              doesn't use ai", "sent everyday at 5pm").
#
#              Two kinds of spend, kept apart because they're billed differently:
#                - Apps: every call the ai_shim saw (procmon.ai_calls), billed to the API keys.
#                - Claude Code: the sessions' own transcripts under ~/.claude/projects, billed to the subscription;
#                  only what runs past the plan is charged, as extra usage. Shown at API list rates so the two can be
#                  compared, never as an amount owed.
#
#              Preview without sending:  python3 -m procmon.ai_recap            (from ~/Development)
#              Send now:                 python3 -m procmon.ai_recap --send
# ----------------------------------------------------------------------------

from __future__ import annotations

import argparse
import glob
import html as _html
import json
import logging
import os
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import text

from procmon import ai_history, ai_usage, emailer
from procmon.db import get_session

logger = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")
SEND_HOUR = 17
CLAUDE_PROJECTS = os.path.expanduser("~/.claude/projects")
RUNAWAY_CALLS_PER_HOUR = 40         # one app making this many calls in an hour gets called out
TOP_SESSIONS = 6


def _utc_naive(dt):
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


# ---- apps (procmon.ai_calls) -----------------------------------------------------------------------------------------

def _app_rows(db, start, end):
    rows = db.execute(text("""
        SELECT p.name AS project, c.category, COALESCE(c.model, '') AS model, c.status,
               count(*) AS calls, sum(c.input_tokens) AS inp, sum(c.output_tokens) AS outp,
               sum(c.cache_write_tokens) AS cw, sum(c.cache_read_tokens) AS cr, sum(c.web_searches) AS ws,
               sum(c.cost) AS cost, count(c.cost) AS priced
        FROM procmon.ai_calls c JOIN procmon.projects p ON p.id = c.project_id
        WHERE c.created_at >= :s AND c.created_at < :e
        GROUP BY 1, 2, 3, 4
    """), {"s": _utc_naive(start), "e": _utc_naive(end)}).mappings().all()
    ints = ("calls", "inp", "outp", "cw", "cr", "ws", "priced")
    return [{**r, **{k: int(r[k] or 0) for k in ints}, "cost": float(r["cost"] or 0)} for r in rows]


def _cc(c):
    """Claude Code's total, never a bare $0 when replies had no price."""
    unpriced = any(m["unpriced"] for m in c["models"].values())
    if unpriced and not c["total"]:
        return "not known"
    return f"~{_usd(c['total'])}" + (" or more" if unpriced else "")


def _row_cost(r):
    """Stored cost, or (for rows saved before their model had a price) the cost at today's rates. None = unpriced."""
    if r["priced"] == r["calls"]:
        return float(r["cost"] or 0)
    redo = ai_usage.cost_of(r["model"], *(int(r[k] or 0) for k in ("inp", "outp", "cw", "cr", "ws")))
    return None if redo is None else redo


def apps(start, end, compare=True):
    with get_session() as db:
        rows = _app_rows(db, start, end)
        hours = db.execute(text("""
            SELECT p.name AS project, date_trunc('hour', c.created_at) AS h, count(*) AS n, max(c.model) AS model
            FROM procmon.ai_calls c JOIN procmon.projects p ON p.id = c.project_id
            WHERE c.created_at >= :s AND c.created_at < :e AND c.status <> 'blocked'
            GROUP BY 1, 2 HAVING count(*) >= :n ORDER BY 1, 2
        """), {"s": _utc_naive(start), "e": _utc_naive(end), "n": RUNAWAY_CALLS_PER_HOUR}).mappings().all()
        prior = []                          # earlier 24h windows that had any calls at all (tracking began 11/05)
        for d in (range(1, 8) if compare else ()):
            ps, pe = start - timedelta(days=d), end - timedelta(days=d)
            rows_d = _app_rows(db, ps, pe)
            if rows_d:
                prior.append(sum(c for c in (_row_cost(r) for r in rows_d) if c))

    projects = defaultdict(lambda: {"calls": 0, "cost": 0.0, "unpriced": 0, "blocked": 0, "errors": 0, "no_tokens": 0,
                                    "models": defaultdict(int), "tokens_in": 0, "tokens_out": 0})
    categories = defaultdict(lambda: {"calls": 0, "cost": 0.0, "models": defaultdict(int), "tokens_in": 0,
                                      "tokens_out": 0, "unpriced": 0, "errors": 0})
    for r in rows:
        p = projects[r["project"]]
        if r["status"] == "blocked":
            p["blocked"] += r["calls"]
            continue
        if r["status"] == "error":
            p["errors"] += r["calls"]
        cost = _row_cost(r)
        p["calls"] += r["calls"]
        if r["status"] == "ok" and not (r["inp"] or r["outp"] or r["cr"] or r["cw"]):
            p["no_tokens"] += r["calls"]
        p["models"][r["model"] or "unknown"] += r["calls"]
        p["tokens_in"] += (r["inp"] or 0) + (r["cr"] or 0) + (r["cw"] or 0)
        p["tokens_out"] += r["outp"] or 0
        c = categories[(r["project"], r["category"])]
        c["calls"] += r["calls"]
        c["models"][r["model"] or "unknown"] += r["calls"]
        c["tokens_in"] += (r["inp"] or 0) + (r["cr"] or 0) + (r["cw"] or 0)
        c["tokens_out"] += r["outp"] or 0
        if r["status"] == "error":
            c["errors"] += r["calls"]
        if cost is None:
            p["unpriced"] += r["calls"]
            c["unpriced"] += r["calls"]
        else:
            p["cost"] += cost
            c["cost"] += cost

    runaways = []
    for h in hours:
        when = h["h"].replace(tzinfo=timezone.utc).astimezone(ET)
        runaways.append({"project": h["project"], "hour": when, "calls": h["n"], "model": h["model"]})

    total = sum(p["cost"] for p in projects.values())
    avg7 = sum(prior) / len(prior) if prior else None
    return {"projects": dict(projects), "categories": categories, "total": total, "avg7": avg7,
            "avg_days": len(prior), "runaways": _runs(runaways)}


def _runs(hours):
    """Back-to-back busy hours of one app become one run: start, end, calls."""
    out = []
    for h in hours:
        last = out[-1] if out else None
        if last and last["project"] == h["project"] and h["hour"] - last["end"] <= timedelta(hours=1):
            last["end"], last["calls"] = h["hour"], last["calls"] + h["calls"]
            last["hours"] += 1
            last["models"].add(h["model"])
        else:
            out.append({"project": h["project"], "start": h["hour"], "end": h["hour"], "calls": h["calls"],
                        "hours": 1, "models": {h["model"]}})
    return out


# ---- Claude Code (session transcripts) -------------------------------------------------------------------------------

def claude_code(start, end):
    """Per model and per session: responses, tokens and the cost at API list rates, from every transcript touched in
    the window (subagent transcripts count toward the session that started them)."""
    s_utc, e_utc = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    cutoff = s_utc.timestamp()
    seen = {}                               # message id -> (session, model, usage); a reply is logged more than once
    titles = {}
    files = glob.glob(os.path.join(CLAUDE_PROJECTS, "*", "*.jsonl")) + \
        glob.glob(os.path.join(CLAUDE_PROJECTS, "*", "*", "subagents", "*.jsonl"))
    for path in files:
        try:
            if os.path.getmtime(path) < cutoff:
                continue
            f = open(path, errors="replace")
        except OSError:
            continue
        project_dir = os.path.basename(os.path.dirname(path) if "subagents" not in path
                                       else os.path.dirname(os.path.dirname(os.path.dirname(path))))
        with f:
            for line in f:
                if '"custom-title"' in line or '"ai-title"' in line:
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    sid = d.get("sessionId")
                    t = d.get("customTitle") or d.get("aiTitle")
                    if sid and t and (d.get("type") == "custom-title" or sid not in titles):
                        titles[sid] = t
                    continue
                if '"assistant"' not in line or '"usage"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("type") != "assistant":
                    continue
                ts = d.get("timestamp")
                m = d.get("message") or {}
                u, model, mid = m.get("usage"), m.get("model"), m.get("id")
                if not (ts and u and model and mid) or model.startswith("<"):
                    continue
                try:
                    t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                except ValueError:
                    continue
                if not s_utc <= t < e_utc:
                    continue
                seen[mid] = (d.get("sessionId") or "?", project_dir, model, u, t)

    models = defaultdict(lambda: {"responses": 0, "inp": 0, "out": 0, "cw": 0, "cr": 0, "cost": 0.0, "unpriced": 0})
    sessions = defaultdict(lambda: {"cost": 0.0, "responses": 0, "models": defaultdict(float), "dir": ""})
    days = defaultdict(float)               # ET date -> cost
    for sid, pdir, model, u, when in seen.values():
        inp, out = u.get("input_tokens") or 0, u.get("output_tokens") or 0
        cw, cr = u.get("cache_creation_input_tokens") or 0, u.get("cache_read_input_tokens") or 0
        cost = ai_usage.claude_code_cost(model, u)
        mm = models[model]
        mm["responses"] += 1
        mm["inp"] += inp
        mm["out"] += out
        mm["cw"] += cw
        mm["cr"] += cr
        s = sessions[sid]
        s["responses"] += 1
        s["dir"] = pdir
        if cost is None:
            mm["unpriced"] += 1
        else:
            mm["cost"] += cost
            s["cost"] += cost
            s["models"][model] += cost
            days[when.astimezone(ET).date()] += cost
    for sid, s in sessions.items():
        s["title"] = titles.get(sid) or _short_dir(s["dir"])
    return {"models": dict(models), "sessions": sessions, "days": days,
            "total": sum(m["cost"] for m in models.values())}


def app_days(start, end):
    """ET date -> app cost, one day at a time from start to end."""
    out = {}
    with get_session() as db:
        d = start
        while d < end:
            nxt = min((d + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0), end)
            out[d.date()] = sum(c for c in (_row_cost(r) for r in _app_rows(db, d, nxt)) if c)
            d = nxt
    return out


def _short_dir(d):
    d = d.replace("-Users-trapbookpro-Development-", "").replace("-Users-trapbookpro", "home")
    return d.split("--claude-worktrees-")[0] or d


# ---- the email --------------------------------------------------------------------------------------------------------

def _usd(x):
    if x == 0:
        return "$0"
    return f"${x:,.2f}" if x >= 0.995 else f"${x:.3f}" if x >= 0.001 else "<$0.001"


def _n(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")


def _avg_label(a):
    if a["avg7"] is None:
        return "no earlier days to compare"
    days = a["avg_days"]
    return f"usual day {_usd(a['avg7'])}" + ("" if days >= 7 else f" ({days} day{'s' if days != 1 else ''} of history)")


def _tok(n):
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}k" if n >= 1e3 else str(n)


def _model(m):
    return (m or "").replace("claude-", "").replace("-20251001", "")


def _hour(dt):
    return dt.strftime("%-I %p").lower().replace(" ", "")


def _section(title, span, a, c, days=None):
    """One period of the email: (text lines, html parts)."""

    notes = []
    for r in a["runaways"]:
        models = ", ".join(sorted(_model(m) for m in r["models"] if m))
        if r["hours"] == 1:
            notes.append(f"{r['project']} made {r['calls']} calls in the {_hour(r['start'])} hour ({models}).")
        else:
            notes.append(f"{r['project']} ran hot for {r['hours']} hours, {_hour(r['start'])} to "
                         f"{_hour(r['end'] + timedelta(hours=1))}: {r['calls']} calls, about "
                         f"{round(r['calls'] / r['hours'])} an hour ({models}).")
    for name, p in a["projects"].items():
        if p["unpriced"]:
            notes.append(f"{name}: {_n(p['unpriced'], 'call')} on a model with no price, not in the total.")
        if p["blocked"]:
            notes.append(f"{name}: {_n(p['blocked'], 'call')} stopped by a lever.")
        if p["errors"]:
            notes.append(f"{name}: {_n(p['errors'], 'call')} failed.")
        if p["no_tokens"]:
            notes.append(f"{name}: {_n(p['no_tokens'], 'call')} came back with no token counts, so their cost "
                         "isn't known.")
    if a["avg7"] and a["avg7"] >= 0.5 and a["total"] >= 2 * a["avg7"]:
        notes.append(f"Apps spent {a['total'] / a['avg7']:.1f}x their usual day ({_usd(a['avg7'])}).")
    for m, mm in c["models"].items():
        if mm["unpriced"]:
            notes.append(f"Claude Code: {mm['unpriced']} replies on {_model(m)}, which has no price yet.")

    projects = sorted(a["projects"].items(), key=lambda kv: (-kv[1]["cost"], -kv[1]["calls"]))
    uses = defaultdict(list)                # project -> its use cases, costliest first
    for (proj, cat), v in sorted(a["categories"].items(), key=lambda kv: (-kv[1]["cost"], -kv[1]["calls"])):
        uses[proj].append((cat, v))
    cmodels = sorted(c["models"].items(), key=lambda kv: -kv[1]["cost"])
    sessions = sorted(c["sessions"].values(), key=lambda s: -s["cost"])[:TOP_SESSIONS]

    def use_line(v):
        extra = [f"{v['unpriced']} unpriced"] if v["unpriced"] else []
        extra += [f"{v['errors']} failed"] if v["errors"] else []
        avg = _usd(v["cost"] / v["calls"]) + "/call" if v["calls"] and v["cost"] else ""
        return ", ".join(x for x in [avg, f"{_tok(v['tokens_in'])} in / {_tok(v['tokens_out'])} out"] + extra if x)

    def models_of(p):
        return ", ".join(f"{_model(m)} ×{n}" for m, n in sorted(p["models"].items(), key=lambda kv: -kv[1]))

    # plain text
    t = [title.upper(), span, "",
         f"Apps (API keys): {_usd(a['total'])}   {_avg_label(a)}",
         f"Claude Code (subscription, at API rates): {_cc(c)}", ""]
    if notes:
        t += ["Worth a look:"] + [f"  - {n}" for n in notes] + [""]
    t.append("Apps")
    for name, p in projects:
        t.append(f"  {name:<16} {_usd(p['cost']):>9}  {_n(p['calls'], 'call'):>9}  {models_of(p)}")
    if not projects:
        t.append("  no AI calls")
    for name, p in projects:
        if not uses[name]:
            continue
        t += ["", f"{name} by use"]
        for cat, v in uses[name]:
            t.append(f"  {cat:<24} {_usd(v['cost']):>9}  {_n(v['calls'], 'call'):>9}  {models_of(v)}  ({use_line(v)})")
    t += ["", "Claude Code by model"]
    for m, mm in cmodels:
        t.append(f"  {_model(m):<14} ~{_usd(mm['cost']):>9}  {mm['responses']:>5} replies  "
                 f"{_tok(mm['cr'])} cache read, {_tok(mm['cw'])} cache write, {_tok(mm['out'])} out")
    if sessions:
        t += ["", "Biggest Claude Code sessions"]
        for s in sessions:
            top = max(s["models"], key=s["models"].get) if s["models"] else ""
            t.append(f"  ~{_usd(s['cost']):>9}  {s['title'][:60]}  ({_model(top)}, {s['responses']} replies)")
    if days:
        t += ["", "By day"]
        for day, (ac, cc) in days:
            t.append(f"  {day.strftime('%a %b %-d'):<11} apps {_usd(ac):>9}   Claude Code ~{_usd(cc):>9}")

    # html
    e = _html.escape
    th = 'style="text-align:left;padding:4px 10px 4px 0;color:#666;font-weight:600;border-bottom:1px solid #ddd"'
    td = 'style="padding:4px 10px 4px 0;border-bottom:1px solid #f0f0f0;vertical-align:top"'
    tdr = 'style="padding:4px 10px 4px 0;border-bottom:1px solid #f0f0f0;text-align:right;white-space:nowrap"'

    def table(head, rows):
        h = "".join(f"<th {th}>{e(x)}</th>" for x in head)
        b = "".join("<tr>" + "".join(f"<td {tdr if i in (1, 2) else td}>{e(str(x))}</td>" for i, x in enumerate(r))
                    + "</tr>" for r in rows)
        return f'<table style="border-collapse:collapse;font-size:14px;margin:6px 0 18px">{"<tr>" + h + "</tr>"}{b}</table>'

    parts = [f"<h2 style='margin:18px 0 2px'>{e(title)}</h2>",
             f'<p style="color:#666;margin:0 0 10px">{e(span)}</p>',
             '<table style="border-collapse:collapse;margin-bottom:16px"><tr>'
             f'<td style="padding:8px 28px 8px 0"><div style="font-size:26px;font-weight:700">{_usd(a["total"])}</div>'
             f'<div style="color:#666;font-size:13px">apps · {e(_avg_label(a))}</div></td>'
             f'<td style="padding:8px 0"><div style="font-size:26px;font-weight:700">{e(_cc(c))}</div>'
             '<div style="color:#666;font-size:13px">Claude Code at API rates</div></td></tr></table>']
    if notes:
        parts.append('<div style="background:#fff6e5;border:1px solid #f0c36d;border-radius:8px;padding:8px 12px;'
                     'margin-bottom:16px"><b>Worth a look</b><ul style="margin:4px 0 0 18px;padding:0">'
                     + "".join(f"<li>{e(n)}</li>" for n in notes) + "</ul></div>")
    parts.append("<h3 style='margin:8px 0 0'>Apps</h3>")
    parts.append(table(["App", "Cost", "Calls", "Models"],
                       [[n, _usd(p["cost"]), p["calls"], models_of(p)] for n, p in projects]) if projects
                 else "<p>No AI calls.</p>")
    for name, p in projects:
        if not uses[name]:
            continue
        parts.append(f"<h3 style='margin:8px 0 0'>{e(name)} by use</h3>")
        parts.append(table(["Use", "Cost", "Calls", "Models · detail"],
                           [[cat, _usd(v["cost"]), v["calls"], f"{models_of(v)} · {use_line(v)}"]
                            for cat, v in uses[name]]))
    parts.append("<h3 style='margin:8px 0 0'>Claude Code by model</h3>")
    parts.append(table(["Model", "At API rates", "Replies", "Tokens"],
                       [[_model(m), "~" + _usd(mm["cost"]), mm["responses"],
                         f"{_tok(mm['cr'])} cache read · {_tok(mm['cw'])} cache write · {_tok(mm['out'])} out"]
                        for m, mm in cmodels]))
    if sessions:
        parts.append("<h3 style='margin:8px 0 0'>Biggest Claude Code sessions</h3>")
        parts.append(table(["Session", "At API rates", "Replies", "Mostly"],
                           [[s["title"][:70], "~" + _usd(s["cost"]), s["responses"],
                             _model(max(s["models"], key=s["models"].get)) if s["models"] else ""] for s in sessions]))
    if days:
        parts.append("<h3 style='margin:8px 0 0'>By day</h3>")
        parts.append(_day_chart(days))
        parts.append(table(["Day", "Apps", "Claude Code"],
                           [[day.strftime("%a %b %-d"), _usd(ac), "~" + _usd(cc)] for day, (ac, cc) in days]))
    return t, parts


CC_COLOR, APP_COLOR = "#2a78d6", "#eb6834"     # categorical slots 1 and 2 of the validated default palette


def _day_chart(days, label=lambda d: d.strftime("%a %b %-d")):
    """A stacked bar per day (Claude Code, then apps), drawn with table cells: email clients run no script and Gmail
    drops SVG, so plain HTML is what every client draws. The table under it carries the exact numbers."""
    rows = sorted(days)                                  # oldest first, top to bottom
    top = max((ac + cc for _, (ac, cc) in rows), default=0) or 1
    sw = lambda c: (f'<span style="display:inline-block;width:10px;height:10px;border-radius:2px;background:{c};'
                    'vertical-align:middle;margin-right:5px"></span>')
    legend = (f'<div style="font-size:12px;color:#555;margin:6px 0 4px">{sw(CC_COLOR)}Claude Code (at API rates)'
              f'&nbsp;&nbsp;&nbsp;{sw(APP_COLOR)}Apps</div>')
    out = [legend, '<table style="border-collapse:collapse;width:100%;max-width:640px;font-size:12px;margin-bottom:8px">']
    for d, (ac, cc) in rows:
        w_cc, w_ap = cc / top * 100, ac / top * 100
        segs = []
        if w_cc >= 0.2:
            segs.append((w_cc, CC_COLOR))
        if w_ap >= 0.2:
            segs.append((max(w_ap, 0.6), APP_COLOR))       # a sliver stays visible next to a big Claude Code day
        cells = ""
        for i, (w, c) in enumerate(segs):
            last = i == len(segs) - 1
            gap = "" if last else "border-right:2px solid #ffffff;"
            radius = "border-radius:0 4px 4px 0;" if last else ""
            cells += (f'<td style="width:{w:.2f}%;background:{c};height:14px;padding:0;{gap}{radius}'
                      'font-size:0;line-height:0">&nbsp;</td>')
        rest = 100 - sum(w for w, _ in segs)
        if rest > 0.1:
            cells += f'<td style="width:{rest:.2f}%;padding:0;font-size:0;line-height:0">&nbsp;</td>'
        bar = (f'<table style="border-collapse:collapse;width:100%;table-layout:fixed;border-left:1px solid #bbb">'
               f'<tr>{cells}</tr></table>')
        out.append(f'<tr><td style="padding:3px 8px 3px 0;color:#555;white-space:nowrap;width:76px">'
                   f'{label(d)}</td><td style="padding:3px 0">{bar}</td>'
                   f'<td style="padding:3px 0 3px 8px;color:#111;white-space:nowrap;text-align:right;width:64px">'
                   f'{_usd(ac + cc)}</td></tr>')
    out.append("</table>")
    return "".join(out)


HISTORY_PROJECTS = 12


def _history_section(h):
    """All time, by month and by project (ai_history.report): (text lines, html parts)."""
    months, projects, tot = h["months"], h["projects"], h["totals"]
    if not months:
        return [], []
    this = h["this_month"]
    first = months[0]["label"]

    def change(m):
        if m["change"] is None:
            return ""
        return f"{m['change'] * 100:+.0f}%" + (" on pace" if m["partial"] else "")

    def pace(m):
        return f"on pace for {_usd(m['pace'])}" if m["partial"] and m["pace"] else ""

    t = ["ALL TIME, BY MONTH", f"Since {first} · Claude Code at API rates; app tracking began Nov 5", "",
         f"All time: apps {_usd(tot['apps'])} + Claude Code ~{_usd(tot['cc'])} = {_usd(tot['apps'] + tot['cc'])}", ""]
    for m in reversed(months):
        t.append(f"  {m['label']:<9} {_usd(m['total']):>10}   apps {_usd(m['apps']):>8}   Claude Code ~{_usd(m['cc']):>10}"
                 f"   {pace(m)}{' · ' if pace(m) and change(m) else ''}{change(m)}".rstrip())
    t += ["", "By project (all time)"]
    for p in projects[:HISTORY_PROJECTS]:
        t.append(f"  {p['name']:<20} {_usd(p['total']):>10}   this month {_usd(p['this_month']):>9}   "
                 f"apps {_usd(p['apps_total'])} · Claude Code ~{_usd(p['cc_total'])}")

    e = _html.escape
    th = 'style="text-align:left;padding:4px 10px 4px 0;color:#666;font-weight:600;border-bottom:1px solid #ddd"'
    td = 'style="padding:4px 10px 4px 0;border-bottom:1px solid #f0f0f0"'
    tdr = 'style="padding:4px 10px 4px 0;border-bottom:1px solid #f0f0f0;text-align:right;white-space:nowrap"'

    def table(head, rows, right):
        hh = "".join(f"<th {th}>{e(x)}</th>" for x in head)
        b = "".join("<tr>" + "".join(f"<td {tdr if i in right else td}>{e(str(x))}</td>" for i, x in enumerate(r))
                    + "</tr>" for r in rows)
        return f'<table style="border-collapse:collapse;font-size:14px;margin:6px 0 18px">{"<tr>" + hh + "</tr>"}{b}</table>'

    chart_rows = [(m["month"], (m["apps"], m["cc"])) for m in months]       # "2026-08" keys sort oldest first
    labels = {m["month"]: m["label"] + (" *" if m["partial"] else "") for m in months}
    parts = [f"<h2 style='margin:18px 0 2px'>All time, by month</h2>",
             f'<p style="color:#666;margin:0 0 10px">Since {e(first)} · Claude Code at API rates; app tracking began '
             'Nov 5</p>',
             f'<div style="font-size:26px;font-weight:700">{_usd(tot["apps"] + tot["cc"])}</div>'
             f'<div style="color:#666;font-size:13px;margin-bottom:8px">all time · apps {_usd(tot["apps"])} + Claude Code '
             f'~{_usd(tot["cc"])}</div>',
             _day_chart(chart_rows, label=labels.get),
             '<div style="color:#888;font-size:12px;margin:-4px 0 10px">* this month so far</div>',
             table(["Month", "Total", "Apps", "Claude Code", "vs month before"],
                   [[m["label"], _usd(m["total"]), _usd(m["apps"]), "~" + _usd(m["cc"]),
                     " · ".join(x for x in (pace(m), change(m)) if x)] for m in reversed(months)], right=(1, 2, 3)),
             "<h3 style='margin:8px 0 0'>By project</h3>",
             table(["Project", "All time", "This month", "Apps", "Claude Code"],
                   [[p["name"], _usd(p["total"]), _usd(p["this_month"]), _usd(p["apps_total"]),
                     "~" + _usd(p["cc_total"])] for p in projects[:HISTORY_PROJECTS]], right=(1, 2, 3, 4))]
    return t, parts


def window(now: datetime | None = None):
    """(today's midnight, start of the month, end) in ET; end is now, or 5 PM for the scheduled send."""
    end = now or datetime.now(ET)
    day = end.replace(hour=0, minute=0, second=0, microsecond=0)
    return day, day.replace(day=1), end


def build(now: datetime | None = None):
    day, month, end = window(now)
    a_day, c_day = apps(day, end), claude_code(day, end)
    week = day - timedelta(days=6)          # the last 7 days, today included
    first = min(week, month)
    a_mon, c_mon = apps(month, end, compare=False), claude_code(first, end)
    a_wk = apps(week, end, compare=False)
    c_wk = claude_code(week, end)
    app_by_day = app_days(first, end)
    all_days = sorted(((d, (app_by_day.get(d, 0.0), c_mon["days"].get(d, 0.0)))
                       for d in set(app_by_day) | set(c_mon["days"])), reverse=True)
    days = [x for x in all_days if x[0] >= month.date()]
    week_days = [x for x in all_days if x[0] >= week.date()]
    if first < month:                       # early in the month the week reaches back past the 1st
        c_mon = claude_code(month, end)
    clock = end.strftime("%-I:%M %p").lower().replace(":00", "")
    month_name = end.strftime("%B")
    subject = (f"AI usage {end.strftime('%a %b %-d')} · today {_usd(a_day['total'])} apps + "
               f"{_cc(c_day)} Claude Code · 7 days {_usd(a_wk['total'])} + {_cc(c_wk)} · "
               f"{end.strftime('%b')} {_usd(a_mon['total'])} + {_cc(c_mon)}")
    t1, h1 = _section("Today", f"{end.strftime('%a %b %-d')}, midnight to {clock} ET", a_day, c_day)
    tw, hw = _section("Last 7 days", f"{week.strftime('%a %b %-d')} to {end.strftime('%a %b %-d')}, {clock} ET",
                      a_wk, c_wk, days=week_days)
    t2, h2 = _section(f"{month_name} so far", f"{month.strftime('%b %-d')} to {end.strftime('%b %-d')}, {clock} ET"
                      " (app tracking began Nov 5)", a_mon, c_mon, days=days)
    try:                                    # all time, by month and project: a failure here never costs the email
        if now is None:
            ai_history.scan()
        th, hh = _history_section(ai_history.report(end))
    except Exception:
        logger.exception("AI recap: history section failed")
        th, hh = [], []
    foot = ("Claude Code is covered by the subscription; only use past the plan is billed, as extra usage. "
            "Its figures are what the same tokens would cost at API list rates.")
    url = os.environ.get("PROCMON_BASE_URL", "http://127.0.0.1:8600").rstrip("/") + "/ai"
    body = "\n".join(t1 + ["", ""] + tw + ["", ""] + t2 + (["", ""] + th if th else [])
                     + ["", foot, f"Levers and live numbers: {url}"])
    html = ('<div style="font-family:-apple-system,Segoe UI,sans-serif;color:#111;max-width:680px">' + "".join(h1)
            + '<hr style="border:0;border-top:1px solid #ddd;margin:22px 0 6px">' + "".join(hw)
            + '<hr style="border:0;border-top:1px solid #ddd;margin:22px 0 6px">' + "".join(h2)
            + ('<hr style="border:0;border-top:1px solid #ddd;margin:22px 0 6px">' + "".join(hh) if hh else "")
            + f'<p style="color:#666;font-size:13px">{_html.escape(foot)} <a href="{_html.escape(url)}">Levers and '
              'live numbers</a></p></div>')
    return subject, body, html



RETRY_WAITS = (60, 300, 900)       # seconds between tries: a mail server that drops one login usually takes the next


def send_daily(now: datetime | None = None):
    """The 5 PM job. Never raises: a failed recap is logged, not a scheduler crash. The report is built once and the send
    is tried up to four times over about 20 minutes -- on 11/28 the SMTP server closed the connection at login once and
    that day's recap was simply lost."""
    if not emailer.PROCMON_NOTIFY_EMAIL:
        logger.info("AI recap skipped: PROCMON_NOTIFY_EMAIL is not set")
        return
    try:
        subject, body, html = build(now)
    except Exception:
        logger.exception("AI recap failed to build")
        return
    for attempt in range(len(RETRY_WAITS) + 1):
        try:
            emailer.send_email(emailer.PROCMON_NOTIFY_EMAIL, subject, body, html=html)
            logger.info("AI recap sent%s: %s", f" (try {attempt + 1})" if attempt else "", subject)
            return
        except Exception as e:  # noqa: BLE001
            if attempt == len(RETRY_WAITS):
                logger.exception("AI recap failed after %d tries", attempt + 1)
                return
            logger.warning("AI recap send failed (try %d: %s); retrying in %ds", attempt + 1, e, RETRY_WAITS[attempt])
            time.sleep(RETRY_WAITS[attempt])


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="procmon's daily AI usage recap")
    ap.add_argument("--send", action="store_true", help="email it now instead of printing it")
    ap.add_argument("--date", help="YYYY-MM-DD: the recap as it stood at 5 PM ET that day (to resend a missed one)")
    a = ap.parse_args()
    try:                # run by hand: the same settings the procmon service reads
        from dotenv import load_dotenv
        load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
        emailer.PROCMON_NOTIFY_EMAIL = os.environ.get("PROCMON_NOTIFY_EMAIL", "")
    except ImportError:
        pass
    at = datetime.strptime(a.date, "%Y-%m-%d").replace(hour=SEND_HOUR, tzinfo=ET) if a.date else None
    if a.send:
        logging.basicConfig(level=logging.INFO)
        send_daily(at)
    else:
        subj, text_body, _ = build(at)
        print(subj, "\n", text_body, sep="")
