"""Every AI API call: when, what for, where from, what it cost, and its share of everything spent in the window
(asked 12/26: "see the api calls and associated charges ... what/when the api is called, where from, and how it
contributes to the whole"). Usage > Call log on the web and in the iPhone app."""
from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import Blueprint, Response, jsonify, request
from sqlalchemy import text

from procmon import ai_routes, ai_usage
from procmon.auth import login_required
from procmon.db import get_session
from procmon.models import AiRoute, Project

bp = Blueprint("ai_calllog", __name__)
ET = ZoneInfo("America/New_York")
BY_HAND = "not started by procmon: "            # tripwire.script_seen
PAGE = 100


def _utc(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, timezone.utc).replace(tzinfo=None)


def _epoch(naive: datetime) -> float:
    return naive.replace(tzinfo=timezone.utc).timestamp()


def _slots(since: datetime, until: datetime, hourly: bool) -> list[tuple[float, float]]:
    """(start, end) of each New York hour or day touching the window. Days are stepped by date, so a clock change
    keeps them midnight to midnight."""
    if hourly:
        first = int(_epoch(since) // 3600) * 3600
        return [(t, t + 3600) for t in range(first, int(_epoch(until)) + 1, 3600)]
    day, last = since.replace(tzinfo=timezone.utc).astimezone(ET).date(), until.replace(tzinfo=timezone.utc).astimezone(ET).date()
    out = []
    while day <= last:
        ends = day + timedelta(days=1)
        out.append(tuple(datetime(d.year, d.month, d.day, tzinfo=ET).timestamp() for d in (day, ends)))
        day = ends
    return out


def call_log(window="24h", project_id=None, sort="recent", start=None, end=None, asof=None, offset=0, limit=PAGE) -> dict:
    """total, by_app and slots are the whole window whatever is filtered; matched and calls follow the filters. asof (from
    the first page) pins the window's end, so later pages don't shift as new calls come in."""
    since, until = ai_routes.window_range(window)
    if asof:
        shift = until - min(_utc(asof), until)
        if window != "last_month":
            until -= shift
            if window != "mtd":
                since -= shift
    hourly = window == "24h"
    base = "FROM procmon.ai_calls c WHERE c.created_at >= :since AND c.created_at < :until"
    where, args = "", {"since": since, "until": until}
    if project_id:
        where += " AND c.project_id = :project"
        args["project"] = project_id
    if start is not None and end is not None:
        where += " AND c.created_at >= :start AND c.created_at < :end"
        args.update(start=_utc(start), end=_utc(end))
    order = "c.cost DESC NULLS LAST, c.created_at DESC" if sort == "cost" else "c.created_at DESC"
    unit = "hour" if hourly else "day"
    with get_session() as db:
        names = {str(p.id): p.name for p in db.query(Project)}
        notes = {(str(r.project_id), r.category): r.note for r in db.query(AiRoute) if r.note}
        whole = {"since": since, "until": until}
        apps = db.execute(text(f"""
            SELECT c.project_id::text AS project_id, COUNT(*) FILTER (WHERE c.status <> 'blocked') AS calls,
                   COALESCE(SUM(c.cost), 0) AS cost,
                   COUNT(*) FILTER (WHERE c.status = 'ok' AND c.cost IS NULL AND COALESCE(c.provider, '') <> 'ahia') AS unpriced
            {base} GROUP BY 1 ORDER BY 3 DESC, 2 DESC""").bindparams(**whole)).mappings().all()
        times = db.execute(text(f"""
            SELECT EXTRACT(EPOCH FROM date_trunc('{unit}', c.created_at AT TIME ZONE 'UTC', 'America/New_York')) AS slot,
                   c.project_id::text AS project_id, COUNT(*) FILTER (WHERE c.status <> 'blocked') AS calls,
                   COALESCE(SUM(c.cost), 0) AS cost {base} GROUP BY 1, 2""").bindparams(**whole)).mappings().all()
        matched = db.execute(text(f"SELECT COUNT(*) AS calls, COALESCE(SUM(c.cost), 0) AS cost {base}{where}")
                             .bindparams(**args)).mappings().one()
        rows = db.execute(text(f"""
            SELECT c.id::text AS id, c.created_at, c.project_id::text AS project_id, c.process_name, c.category, c.provider,
                   c.model, c.requested_model, c.status, c.input_tokens, c.output_tokens, c.cache_read_tokens,
                   c.cache_write_tokens, c.web_searches, c.cost, c.latency_ms, c.key_hint
            {base}{where} ORDER BY {order}, c.id LIMIT :limit OFFSET :offset""")
                          .bindparams(limit=limit, offset=offset, **args)).mappings().all()
    total = sum(float(a["cost"]) for a in apps)

    def share(cost):
        return round(100 * float(cost) / total, 3) if total and cost is not None else (0.0 if total else None)
    at = {}
    for t in times:
        slot = at.setdefault(float(t["slot"]), {"cost": 0.0, "calls": 0, "apps": {}})
        slot["cost"] += float(t["cost"])
        slot["calls"] += int(t["calls"])
        if t["cost"]:
            slot["apps"][t["project_id"]] = round(float(t["cost"]), 6)
    jobs = ai_routes.pomtrader_jobs()

    def row(r):
        app = names.get(r["project_id"], "?")
        job = (jobs.get(r["category"]) or {}) if app == "pomtrader" else {}
        ran = r["process_name"] or ""
        by_hand = ran.startswith(BY_HAND)
        cost = 0.0 if r["provider"] == "ahia" and r["cost"] is None else r["cost"]
        return {"id": r["id"], "at": r["created_at"].isoformat() + "Z", "project_id": r["project_id"], "app": app,
                "use": job.get("label") or r["category"], "what": notes.get((r["project_id"], r["category"])) or job.get("what"),
                "where": ran[len(BY_HAND):] if by_hand else ran, "by_hand": by_hand, "key": r["key_hint"],
                "provider": r["provider"], "model": r["model"], "asked": r["requested_model"], "status": r["status"],
                "tokens_in": int(r["input_tokens"] + r["cache_read_tokens"] + r["cache_write_tokens"]),
                "cached": int(r["cache_read_tokens"]), "tokens_out": int(r["output_tokens"]),
                "web_searches": int(r["web_searches"] or 0), "ms": r["latency_ms"],
                "cost": float(cost) if cost is not None else None, "share": share(cost)}
    return {
        "window": window, "asof": _epoch(until), "hourly": hourly,
        "total": {"calls": sum(int(a["calls"]) for a in apps), "cost": round(total, 4), "unpriced": sum(int(a["unpriced"]) for a in apps)},
        "by_app": [{"project_id": a["project_id"], "app": names.get(a["project_id"], "?"), "calls": int(a["calls"]),
                    "cost": round(float(a["cost"]), 4), "share": share(a["cost"])} for a in apps],
        "slots": [dict({"cost": 0.0, "calls": 0, "apps": {}}, **at.get(float(s), {}), start=s, end=e)
                  for s, e in _slots(since, until, hourly)],
        "matched": {"calls": int(matched["calls"]), "cost": round(float(matched["cost"]), 4), "share": share(matched["cost"])},
        "calls": [row(r) for r in rows], "more": offset + len(rows) < int(matched["calls"]),
    }


def _asked(limit=PAGE) -> dict:
    a = request.args

    def number(name):
        try:
            v = float(a[name])
            return v if 0 <= v < 4e9 else None
        except (KeyError, ValueError):
            return None
    window = a.get("window", "24h")
    project = a.get("project_id") or None
    return {"window": window if window in ai_routes.WINDOWS or window in ("mtd", "last_month") else "24h",
            "project_id": project if project and ai_usage.valid_project_id(project) else None,
            "sort": "cost" if a.get("sort") == "cost" else "recent", "start": number("start"), "end": number("end"),
            "asof": number("asof"), "offset": int(number("offset") or 0), "limit": limit}


@bp.route("/api/ai/log")
@login_required
def api_log():
    return jsonify(call_log(**_asked()))


@bp.route("/api/ai/log.csv")
@login_required
def api_log_csv():
    asked = _asked(limit=100_000)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["when (New York)", "app", "use", "what it's for", "ran from", "started by hand", "key", "provider", "model",
                "asked for", "status", "tokens in", "of which cached", "tokens out", "web searches", "ms", "cost usd", "% of window"])

    def plain(v):               # a script's name can't become a spreadsheet formula
        return "'" + v if isinstance(v, str) and v[:1] in "=+-@" else v
    for c in call_log(**dict(asked, offset=0))["calls"]:
        when = datetime.fromisoformat(c["at"].replace("Z", "+00:00")).astimezone(ET).strftime("%Y-%m-%d %H:%M:%S")
        w.writerow([plain(v) for v in (when, c["app"], c["use"], c["what"] or "", c["where"], "yes" if c["by_hand"] else "", c["key"] or "",
                    c["provider"] or "", c["model"] or "", c["asked"] or "", c["status"], c["tokens_in"], c["cached"], c["tokens_out"],
                    c["web_searches"], c["ms"] or "", "" if c["cost"] is None else c["cost"], "" if c["share"] is None else c["share"])])
    return Response(out.getvalue(), mimetype="text/csv", headers={
        "Content-Disposition": "attachment; filename=procmon-ai-calls-%s-%s.csv" % (asked["window"], datetime.now(ET).strftime("%Y-%m-%d"))})


def register(app) -> None:
    app.register_blueprint(bp)
