#!/usr/bin/python3
# ----------------------------------------------------------------------------
# Module     : procmon/ai_history.py
# Description: All-time AI usage, by month and by project (asked 12/08: "access historical usage ... further back than
#              the last 30 days or the current month ... of all time and then separate by month so I can see trending
#              usage. I also want to see usage by project").
#
#              Apps: procmon.ai_calls, grouped by ET month and project (tracking began 11/05).
#              Claude Code: every session transcript, read in full (~10 s for all of them), each reply priced at API
#              list rates (ai_usage.cost_of) and kept per ET day / project / model in procmon.claude_code_daily, so the
#              history outlives Claude Code's own transcript cleanup. A day is only ever raised, never lowered: once
#              old transcripts are deleted, a re-read of what's left must not shrink a day already on record.
#
#              Which project a Claude Code reply belongs to: most sessions run in the pomtrader folder whatever they
#              work on, so the folder alone puts ~85% of it on pomtrader. Instead each reply goes to the app whose
#              ~/Development/<app> files its own tool calls read, edit or run in; a reply that touches no files (plain
#              text) goes to the app the session last touched, and before any, to the session's working folder.
# ----------------------------------------------------------------------------

from __future__ import annotations

import glob
import json
import logging
import os
import re
import threading
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import text

from procmon import ai_usage
from procmon.db import get_session

logger = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")
CLAUDE_PROJECTS = os.path.expanduser("~/.claude/projects")
DEV = os.path.expanduser("~/Development") + "/"
STALE = timedelta(minutes=15)           # the page re-reads the transcripts in the background past this age
_PATH = re.compile(r"(?:" + re.escape(DEV) + r"|~/Development/)([A-Za-z0-9_.\-]+)(?:/([A-Za-z0-9_.\-]+))?")
_NOT_APPS = {"", ".claude", "procmon.db"}

_lock = threading.Lock()
_state = {"scanned_at": None, "scanning": False, "error": None, "responses": 0}


# ---- project names ----------------------------------------------------------------------------------------------------

def _folder(first, second=None):
    """~/Development/<first>/<second> -> the app folder: mktmkg holds one app per subfolder."""
    if first == "mktmkg" and second:
        return f"mktmkg/{second}"
    return first


def _folder_of_dir(d):
    if not d or not d.startswith(DEV):
        return None
    parts = d[len(DEV):].split("/")
    return _folder(parts[0], parts[1] if len(parts) > 1 else None) or None


def folder_names(db):
    """App folder -> procmon project name, from each project's processes' working folders ("{root}/everything" ->
    forall). A folder two projects share (pomtrader and equitize) keeps the project named like it."""
    rows = db.execute(text("""
        SELECT p.name, pr.working_dir FROM procmon.projects p JOIN procmon.processes pr ON pr.project_id = p.id
        WHERE pr.working_dir IS NOT NULL
    """)).all()
    by_folder = defaultdict(set)
    for name, wd in rows:
        rel = wd.replace("{root}/", "").replace("{root}", "").strip("/")
        if not rel:
            continue
        parts = rel.split("/")
        by_folder[_folder(parts[0], parts[1] if len(parts) > 1 else None)].add(name)
    out = {}
    for folder, names in by_folder.items():
        out[folder] = folder if folder in names else (next(iter(names)) if len(names) == 1 else folder)
    return out


# ---- Claude Code: read every transcript ---------------------------------------------------------------------------------

def _ensure_table(db):
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS procmon.claude_code_daily (
            day date NOT NULL, project text NOT NULL, model text NOT NULL,
            responses integer NOT NULL DEFAULT 0, unpriced integer NOT NULL DEFAULT 0,
            input_tokens bigint NOT NULL DEFAULT 0, output_tokens bigint NOT NULL DEFAULT 0,
            cache_write_tokens bigint NOT NULL DEFAULT 0, cache_read_tokens bigint NOT NULL DEFAULT 0,
            cost double precision NOT NULL DEFAULT 0, updated_at timestamp NOT NULL DEFAULT now(),
            PRIMARY KEY (day, project, model))
    """))


def read_transcripts(root=CLAUDE_PROJECTS):
    """{(ET day, app folder, model): totals} over every reply in every transcript (subagents included)."""
    paths = glob.glob(os.path.join(root, "*", "*.jsonl")) + glob.glob(os.path.join(root, "*", "*", "subagents", "*.jsonl"))
    replies = {}                            # message id -> (session, utc time, cwd folder, model, usage)
    touched = defaultdict(Counter)          # message id -> app folder -> mentions in its tool calls
    for path in paths:
        try:
            f = open(path, "rb")
        except OSError:
            continue
        with f:
            for raw in f:
                if b'"assistant"' not in raw:
                    continue
                try:
                    d = json.loads(raw)
                except ValueError:
                    continue
                if d.get("type") != "assistant":
                    continue
                m = d.get("message") or {}
                mid = m.get("id")
                if not mid:
                    continue
                for blk in m.get("content") or []:
                    if isinstance(blk, dict) and blk.get("type") == "tool_use":
                        for hit in _PATH.finditer(json.dumps(blk.get("input"))):
                            app = _folder(hit.group(1), hit.group(2))
                            if app not in _NOT_APPS:
                                touched[mid][app] += 1
                u, model = m.get("usage"), m.get("model") or ""
                if not u or model.startswith("<"):
                    continue
                try:
                    t = datetime.fromisoformat(str(d.get("timestamp")).replace("Z", "+00:00"))
                except ValueError:
                    continue
                # a reply is logged once per content block with the same id: the last copy has the final usage
                replies[mid] = (d.get("sessionId") or "?", t, _folder_of_dir(d.get("cwd") or ""), model, u)

    by_session = defaultdict(list)
    for mid, (sid, t, cwd, model, u) in replies.items():
        by_session[sid].append((t, mid, cwd, model, u))
    out = defaultdict(lambda: {"responses": 0, "unpriced": 0, "inp": 0, "out": 0, "cw": 0, "cr": 0, "cost": 0.0})
    for rows in by_session.values():
        last = None
        for t, mid, cwd, model, u in sorted(rows, key=lambda r: r[0]):
            if touched[mid]:
                last = touched[mid].most_common(1)[0][0]
            project = last or cwd or "other"
            inp, outp = u.get("input_tokens") or 0, u.get("output_tokens") or 0
            cw, cr = u.get("cache_creation_input_tokens") or 0, u.get("cache_read_input_tokens") or 0
            cost = ai_usage.cost_of(model, inp, outp, cw, cr, ((u.get("server_tool_use") or {}).get("web_search_requests")) or 0)
            a = out[(t.astimezone(ET).date(), project, model)]
            a["responses"] += 1
            a["inp"] += inp
            a["out"] += outp
            a["cw"] += cw
            a["cr"] += cr
            if cost is None:
                a["unpriced"] += 1
            else:
                a["cost"] += cost
    return dict(out)


def scan():
    """Read every transcript and record each day. Returns the number of replies read."""
    with _lock:
        if _state["scanning"]:
            return None
        _state["scanning"] = True
    try:
        days = read_transcripts()
        with get_session() as db:
            _ensure_table(db)
            for (day, project, model), a in days.items():
                db.execute(text("""
                    INSERT INTO procmon.claude_code_daily AS t (day, project, model, responses, unpriced, input_tokens,
                        output_tokens, cache_write_tokens, cache_read_tokens, cost, updated_at)
                    VALUES (:day, :project, :model, :responses, :unpriced, :inp, :out, :cw, :cr, :cost, now())
                    ON CONFLICT (day, project, model) DO UPDATE SET responses = EXCLUDED.responses,
                        unpriced = EXCLUDED.unpriced, input_tokens = EXCLUDED.input_tokens,
                        output_tokens = EXCLUDED.output_tokens, cache_write_tokens = EXCLUDED.cache_write_tokens,
                        cache_read_tokens = EXCLUDED.cache_read_tokens, cost = EXCLUDED.cost, updated_at = now()
                    WHERE EXCLUDED.responses >= t.responses
                """), {"day": day, "project": project, "model": model, **a})
        n = sum(a["responses"] for a in days.values())
        with _lock:
            _state.update(scanned_at=datetime.now(timezone.utc), error=None, responses=n)
        return n
    except Exception as exc:
        logger.exception("AI history: transcript scan failed")
        with _lock:
            _state["error"] = f"{type(exc).__name__}: {exc}"[:300]
        return None
    finally:
        with _lock:
            _state["scanning"] = False


def refresh_in_background(force=False):
    with _lock:
        at, busy = _state["scanned_at"], _state["scanning"]
    if busy or (not force and at and datetime.now(timezone.utc) - at < STALE):
        return
    threading.Thread(target=scan, daemon=True, name="ai-history-scan").start()


# ---- the report ---------------------------------------------------------------------------------------------------------

def _month(d):
    return d.strftime("%Y-%m")


def _app_months(db):
    """[(month, project, cost, calls, unpriced)]: every app call but blocked ones, in ET months."""
    rows = db.execute(text("""
        SELECT to_char((c.created_at AT TIME ZONE 'UTC') AT TIME ZONE 'America/New_York', 'YYYY-MM') AS month,
               p.name AS project, COALESCE(c.model, '') AS model,
               count(*) AS calls, count(c.cost) AS priced, sum(c.cost) AS cost,
               sum(c.input_tokens) AS inp, sum(c.output_tokens) AS outp, sum(c.cache_write_tokens) AS cw,
               sum(c.cache_read_tokens) AS cr, sum(c.web_searches) AS ws
        FROM procmon.ai_calls c JOIN procmon.projects p ON p.id = c.project_id
        WHERE c.status <> 'blocked'
        GROUP BY 1, 2, 3
    """)).mappings().all()
    out = []
    for r in rows:
        calls, priced = int(r["calls"]), int(r["priced"])
        if priced == calls:
            cost, unpriced = float(r["cost"] or 0), 0
        else:          # rows saved before their model had a price: today's rates
            redo = ai_usage.cost_of(r["model"], *(int(r[k] or 0) for k in ("inp", "outp", "cw", "cr", "ws")))
            cost, unpriced = (0.0, calls) if redo is None else (redo, 0)
        out.append((r["month"], r["project"], cost, calls, unpriced))
    return out


def report(now=None):
    """Everything the History tab and the email's history section show."""
    now = now or datetime.now(ET)
    with get_session() as db:
        _ensure_table(db)
        names = folder_names(db)
        apps = _app_months(db)
        cc = db.execute(text("""
            SELECT to_char(day, 'YYYY-MM') AS month, project, sum(cost) AS cost, sum(responses) AS responses,
                   sum(unpriced) AS unpriced, min(day) AS first
            FROM procmon.claude_code_daily GROUP BY 1, 2
        """)).mappings().all()
        first_app = db.execute(text("SELECT min(created_at) FROM procmon.ai_calls")).scalar()
        cc_days = db.execute(text("""
            SELECT day, sum(cost) FROM procmon.claude_code_daily WHERE day >= :s GROUP BY 1
        """), {"s": (now - timedelta(days=60)).date()}).all()

    months = defaultdict(lambda: {"apps": 0.0, "apps_calls": 0, "cc": 0.0, "cc_responses": 0, "unpriced": 0})
    projects = defaultdict(lambda: {"apps": defaultdict(float), "cc": defaultdict(float), "apps_calls": 0,
                                    "cc_responses": 0})
    for month, project, cost, calls, unpriced in apps:
        m = months[month]
        m["apps"] += cost
        m["apps_calls"] += calls
        m["unpriced"] += unpriced
        p = projects[project]
        p["apps"][month] += cost
        p["apps_calls"] += calls
    cc_first = None
    for r in cc:
        m = months[r["month"]]
        m["cc"] += float(r["cost"] or 0)
        m["cc_responses"] += int(r["responses"] or 0)
        m["unpriced"] += int(r["unpriced"] or 0)
        p = projects[names.get(r["project"], r["project"])]
        p["cc"][r["month"]] += float(r["cost"] or 0)
        p["cc_responses"] += int(r["responses"] or 0)
        cc_first = min(cc_first, r["first"]) if cc_first else r["first"]

    month_list = sorted(months)
    this_month = _month(now)
    # this month on the pace of its days so far: the bar chart's dashed "on pace for" mark
    day_of, days_in = now.day, ((now.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)).day
    rows = []
    for k in month_list:
        m = months[k]
        total = m["apps"] + m["cc"]
        rows.append({"month": k, "label": datetime.strptime(k, "%Y-%m").strftime("%b %Y"), **m, "total": total,
                     "partial": k == this_month,
                     "pace": total / day_of * days_in if k == this_month and day_of else None})
    for i, r in enumerate(rows):
        prev = rows[i - 1]["total"] if i else None
        basis = r["pace"] if r["partial"] and r["pace"] is not None else r["total"]     # a partial month: its pace
        r["change"] = (basis / prev - 1) if prev else None

    plist = []
    for name, p in projects.items():
        apps_total, cc_total = sum(p["apps"].values()), sum(p["cc"].values())
        plist.append({"name": name, "apps": dict(p["apps"]), "cc": dict(p["cc"]), "apps_total": apps_total,
                      "cc_total": cc_total, "total": apps_total + cc_total, "apps_calls": p["apps_calls"],
                      "cc_responses": p["cc_responses"],
                      "this_month": p["apps"].get(this_month, 0.0) + p["cc"].get(this_month, 0.0)})
    plist.sort(key=lambda p: -p["total"])

    with _lock:
        st = dict(_state)
    return {
        "months": rows, "projects": plist,
        "totals": {"apps": sum(r["apps"] for r in rows), "cc": sum(r["cc"] for r in rows),
                   "apps_calls": sum(r["apps_calls"] for r in rows),
                   "cc_responses": sum(r["cc_responses"] for r in rows)},
        "since": {"apps": first_app.date().isoformat() if first_app else None,
                  "cc": cc_first.isoformat() if cc_first else None},
        "cc_last_60_days": {d.isoformat(): float(c or 0) for d, c in cc_days},
        "this_month": this_month,
        "scan": {"scanned_at": st["scanned_at"].isoformat() if st["scanned_at"] else None,
                 "scanning": st["scanning"], "error": st["error"]},
    }


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print("replies read:", scan())
    r = report()
    for m in r["months"]:
        print(f"{m['label']:<9} apps ${m['apps']:>9,.2f}  Claude Code ~${m['cc']:>10,.2f}  total ${m['total']:>10,.2f}")
    for p in r["projects"][:15]:
        print(f"  {p['name']:<22} apps ${p['apps_total']:>8,.2f}   Claude Code ~${p['cc_total']:>10,.2f}")
