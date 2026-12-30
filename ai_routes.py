"""The AI API breakdown on the Usage page, and the model switch for each use (asked 12/21: "there needs to be a procmon
api usage breakdown ... documented all usage of the api, as well as have the ability to change the model that the call
is referencing in the application as well from procmon ... open ai, or even call ahia ai").

A "use" is one project + category from ai_shim (pomtrader's agents, Forall's features, otherwise the calling module).
Each use gets a row in procmon.ai_routes the first time anyone writes a note or a switch for it; until then the
breakdown builds it from procmon.ai_calls alone.

Switching: a route names a provider (anthropic | openai | ahia) and a model. ai_usage.sync hands the routes to each
app's shim, which rewrites the model in place when the provider is the same and otherwise sends the call to
/api/ai/relay (ai_relay.py). Only shims from SHIM_ROUTES_VERSION on can do this; an app still running an older one is
shown as needing a restart.

Guard (standing rule, 12/09: anything that can place, size or cancel orders stays on Claude): pomtrader uses that
ai_jobs.py marks trading, any pomtrader use it doesn't list, pomtrader's whole-project switch and every prediction_mm use
may change Claude model but never leave Anthropic. Checked when a switch is saved and again on every sync.
"""
from __future__ import annotations

import ast
import csv
import hmac
import io
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta

from flask import Blueprint, Response, jsonify, request
from sqlalchemy import text

from procmon import ai_env, ai_relay, ai_usage, provider_usage
from procmon.auth import login_required
from procmon.db import get_session
from procmon.models import AiRoute, Project

log = logging.getLogger(__name__)
bp = Blueprint("ai_routes", __name__)

PROVIDERS = {"anthropic": "Claude (Anthropic)", "openai": "OpenAI", "ahia": "ahïa (your models)"}
SHIM_ROUTES_VERSION = 2     # switching needs 2; the key hint for Billed-to-your-keys needs 3
SHIM_KEYS_VERSION = 3
POMTRADER_JOBS = os.path.expanduser("~/Development/pomtrader/pomtrader/execution/ai_pm/ai_jobs.py")
WINDOWS = {"24h": timedelta(hours=24), "7d": timedelta(days=7), "30d": timedelta(days=30), "90d": timedelta(days=90)}

_cache = {}
_cache_lock = threading.Lock()


def _cached(key, seconds, build):
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < seconds:
            return hit[1]
    value = build()
    with _cache_lock:
        _cache[key] = (time.time(), value)
    return value


# ---- what pomtrader says about its own uses -------------------------------------------------------------------------

def pomtrader_jobs() -> dict:
    """agent -> {label, what, trading, default} read from ai_jobs.py without importing pomtrader."""
    def build():
        try:
            with open(POMTRADER_JOBS, encoding="utf-8") as f:
                tree = ast.parse(f.read())
        except (OSError, SyntaxError):
            return {}
        jobs = {}
        for node in ast.walk(tree):
            target = getattr(node, "target", None) or (node.targets[0] if isinstance(node, ast.Assign) else None)
            if not (isinstance(target, ast.Name) and target.id == "JOBS" and isinstance(node.value, ast.Dict)):
                continue
            for key, value in zip(node.value.keys, node.value.values):
                if not (isinstance(key, ast.Constant) and isinstance(value, ast.Call)):
                    continue
                fields = {kw.arg: kw.value.value for kw in value.keywords
                          if kw.arg and isinstance(kw.value, ast.Constant)}
                jobs[key.value] = {"label": fields.get("label"), "what": fields.get("what"),
                                   "trading": bool(fields.get("trading")), "default": fields.get("default")}
        return jobs
    return _cached("pomtrader_jobs", 300, build)


def claude_only(project_name: str, category: str):
    """Why this use may not leave Claude, or None."""
    name = (project_name or "").lower()
    if "prediction" in name:
        return "prediction_mm's AI feeds its quotes, so it stays on Claude"
    if name == "pomtrader":
        if not category:
            return "pomtrader as a whole includes its trading agents, which stay on Claude; switch its uses one by one"
        job = pomtrader_jobs().get(category)
        if job is None:
            return "not in pomtrader's AI job list, so procmon can't tell it never leads to an order; it stays on Claude"
        if job["trading"]:
            return "its answer can lead to an order, so it stays on Claude"
    return None


# ---- models to pick from --------------------------------------------------------------------------------------------

def _openai_models():
    def build():
        key = os.environ.get("OPENAI_API_KEY")
        if not key:
            return {"models": [], "note": "add OPENAI_API_KEY to procmon's .env to use OpenAI"}
        import urllib.request
        try:
            req = urllib.request.Request("https://api.openai.com/v1/models",
                                         headers={"Authorization": "Bearer " + key, "User-Agent": "procmon"})
            with urllib.request.urlopen(req, timeout=10) as r:
                data = json.loads(r.read().decode()).get("data") or []
        except Exception as e:
            return {"models": [], "note": "couldn't list OpenAI's models: %s" % e}
        chat = sorted((m["id"] for m in data if m.get("id", "").startswith(("gpt-", "o1", "o3", "o4", "o5", "chatgpt"))
                       and not any(x in m["id"] for x in ("audio", "realtime", "transcribe", "tts", "image", "search",
                                                          "embedding", "instruct"))), reverse=True)
        return {"models": chat, "note": None}
    return _cached("openai_models", 6 * 3600, build)


def _ahia_models():
    from procmon import ahia_models
    try:
        view = ahia_models.view()
    except Exception as e:
        return {"models": [], "note": "ahïa: %s" % e}
    if not view.get("linked"):
        return {"models": [], "note": "link ahïa on the Scoreboard first (procmon's own AI)"}
    models = [m if isinstance(m, str) else m.get("id") for m in view.get("models") or []]
    return {"models": [m for m in models if m], "note": None if view.get("auto") else
            "ahïa answers procmon only when it allows automatic work (ahïa › Connected apps)"}


def catalog() -> dict:
    anthropic = sorted({m for m in ai_usage.PRICES if not m[-8:].isdigit()},
                       key=lambda m: (["haiku", "sonnet", "opus", "fable"].index(m.split("-")[1])
                                      if m.split("-")[1] in ("haiku", "sonnet", "opus", "fable") else 9, m), reverse=False)
    return {"anthropic": {"label": PROVIDERS["anthropic"], "models": anthropic,
                          "note": None if os.environ.get("ANTHROPIC_API_KEY") else
                          "switching an OpenAI call to Claude needs ANTHROPIC_API_KEY in procmon's .env"},
            "openai": dict(_openai_models(), label=PROVIDERS["openai"]),
            "ahia": dict(_ahia_models(), label=PROVIDERS["ahia"])}


# ---- routes ---------------------------------------------------------------------------------------------------------

def routes_for(project_id: str, project_name: str) -> dict:
    """category -> {provider, model} for the shim; guarded again here so a stale row can't send trading off Claude."""
    with get_session() as db:
        rows = db.query(AiRoute).filter(AiRoute.project_id == project_id, AiRoute.provider.isnot(None),
                                        AiRoute.model.isnot(None)).all()
        pairs = [(r.category, r.provider, r.model) for r in rows]
    out = {}
    for category, provider, model in pairs:
        if provider != "anthropic" and claude_only(project_name, category):
            continue
        out[category] = {"provider": provider, "model": model}
    return out


def _route_row(db, project_id, category):
    row = db.query(AiRoute).filter_by(project_id=project_id, category=category).one_or_none()
    if row is None:
        row = AiRoute(project_id=project_id, category=category)
        db.add(row)
    return row


def set_route(project_id, category, provider, model):
    with get_session() as db:
        project = db.query(Project).filter_by(id=project_id).one_or_none()
        if project is None:
            raise ValueError("no such project")
        name = project.name
    if provider:
        from procmon import node_ai
        where = node_ai.elsewhere().get(str(project_id))
        if where:
            raise ValueError("%s runs on %s, so pick its model in the app itself" % (name, where))
        if provider not in PROVIDERS:
            raise ValueError("provider must be one of " + ", ".join(PROVIDERS))
        if not model or len(model) > 120:
            raise ValueError("pick a model")
        reason = claude_only(name, category)
        if provider != "anthropic" and reason:
            raise ValueError(reason)
    with get_session() as db:
        row = _route_row(db, project_id, category)
        row.provider, row.model = (provider, model) if provider else (None, None)


def set_note(project_id, category, note):
    with get_session() as db:
        row = _route_row(db, project_id, category)
        row.note = (note or "").strip()[:1000] or None


# ---- the breakdown --------------------------------------------------------------------------------------------------

def window_range(window):
    """(since, until) in naive UTC: rolling windows end now; 'mtd' is this calendar month, 'last_month' the one before."""
    now = datetime.utcnow()
    this_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if window == "mtd":
        return this_month, now
    if window == "last_month":
        return (this_month - timedelta(days=1)).replace(day=1), this_month
    return now - WINDOWS.get(window, WINDOWS["30d"]), now


def breakdown(window="30d") -> dict:
    since, until = window_range(window)
    tokens = "input_tokens + output_tokens + cache_write_tokens + cache_read_tokens"
    with get_session() as db:
        projects = {str(p.id): p.name for p in db.query(Project).all()}
        stats = db.execute(text(f"""
            SELECT project_id::text AS project_id, category,
                   COUNT(*) FILTER (WHERE status <> 'blocked') AS calls,
                   COUNT(*) FILTER (WHERE status = 'error') AS errors,
                   COUNT(*) FILTER (WHERE status = 'blocked') AS blocked,
                   COALESCE(SUM(cost), 0) AS cost,
                   COUNT(*) FILTER (WHERE status = 'ok' AND cost IS NULL AND COALESCE(provider, '') <> 'ahia') AS unpriced,
                   COALESCE(SUM(input_tokens + cache_write_tokens + cache_read_tokens), 0) AS tokens_in,
                   COALESCE(SUM(output_tokens), 0) AS tokens_out,
                   COALESCE(SUM({tokens}), 0) AS tokens,
                   COUNT(*) FILTER (WHERE requested_model IS NOT NULL) AS switched,
                   percentile_disc(0.5) WITHIN GROUP (ORDER BY latency_ms) AS p50_ms,
                   MIN(created_at) AS first_at, MAX(created_at) AS last_at,
                   array_agg(DISTINCT process_name) FILTER (WHERE process_name IS NOT NULL) AS processes
            FROM procmon.ai_calls WHERE created_at >= :since AND created_at < :until GROUP BY 1, 2""").bindparams(since=since, until=until)).mappings().all()
        models = db.execute(text("""
            SELECT project_id::text AS project_id, category, COALESCE(provider, '?') AS provider,
                   COALESCE(model, '?') AS model, COUNT(*) AS calls, COALESCE(SUM(cost), 0) AS cost
            FROM procmon.ai_calls WHERE created_at >= :since AND created_at < :until AND status <> 'blocked'
            GROUP BY 1, 2, 3, 4 ORDER BY calls DESC""").bindparams(since=since, until=until)).mappings().all()
        ever = db.execute(text("""
            SELECT project_id::text AS project_id, category, MAX(created_at) AS last_at
            FROM procmon.ai_calls GROUP BY 1, 2""")).mappings().all()
        routes = {(str(r.project_id), r.category): r for r in db.query(AiRoute).all()}
        routes = {k: {"provider": r.provider, "model": r.model, "note": r.note} for k, r in routes.items()}

    jobs = pomtrader_jobs()
    shim = ai_usage.shim_versions()
    by_use = {}
    for row in stats:
        by_use[(row["project_id"], row["category"])] = dict(row)
    for row in ever:                        # documented even when quiet in this window
        by_use.setdefault((row["project_id"], row["category"]), {"last_at": row["last_at"], "calls": 0})
    for key in routes:
        if key[1]:
            by_use.setdefault(key, {"calls": 0})
    per_model = {}
    for row in models:
        per_model.setdefault((row["project_id"], row["category"]), []).append(
            {"provider": row["provider"], "model": row["model"], "calls": row["calls"], "cost": round(float(row["cost"]), 4)})

    uses = []
    for (project_id, category), row in by_use.items():
        name = projects.get(project_id)
        if name is None:
            continue
        job = jobs.get(category) if name == "pomtrader" else None
        route = routes.get((project_id, category)) or {}
        whole = routes.get((project_id, "")) or {}
        uses.append({
            "project_id": project_id, "project": name, "category": category,
            "label": job["label"] if job else None,
            "what": route.get("note") or (job["what"] if job else None),
            "note": route.get("note"), "documented_by": "you" if route.get("note") else ("pomtrader" if job else None),
            "trading": bool(job and job["trading"]),
            "claude_only": claude_only(name, category),
            "route": {"provider": route.get("provider"), "model": route.get("model")} if route.get("provider") else None,
            "project_route": {"provider": whole.get("provider"), "model": whole.get("model")} if whole.get("provider") else None,
            "models": per_model.get((project_id, category), []),
            "processes": sorted(row.get("processes") or []),
            "calls": int(row.get("calls") or 0), "errors": int(row.get("errors") or 0),
            "blocked": int(row.get("blocked") or 0), "cost": round(float(row.get("cost") or 0), 4),
            "unpriced": int(row.get("unpriced") or 0), "tokens_in": int(row.get("tokens_in") or 0),
            "tokens_out": int(row.get("tokens_out") or 0), "tokens": int(row.get("tokens") or 0),
            "switched": int(row.get("switched") or 0), "p50_ms": row.get("p50_ms"),
            "first_at": row["first_at"].isoformat() + "Z" if row.get("first_at") else None,
            "last_at": row["last_at"].isoformat() + "Z" if row.get("last_at") else None,
        })
    uses.sort(key=lambda u: (-u["cost"], -u["calls"], u["project"], u["category"]))

    project_rows = {}
    for use in uses:
        p = project_rows.setdefault(use["project_id"], {"project_id": use["project_id"], "project": use["project"],
                                                         "calls": 0, "cost": 0.0, "tokens": 0, "uses": 0,
                                                         "route": None, "claude_only": claude_only(use["project"], ""),
                                                         "needs_restart": []})
        p["calls"] += use["calls"]
        p["cost"] = round(p["cost"] + use["cost"], 4)
        p["tokens"] += use["tokens"]
        p["uses"] += 1
        p["route"] = use["project_route"]
    for project_id, p in project_rows.items():
        p["needs_restart"] = sorted(proc for proc, version in shim.get(project_id, {}).items()
                                    if version < SHIM_ROUTES_VERSION)
        p["reporting"] = sorted(shim.get(project_id, {}))
    total = {"calls": sum(u["calls"] for u in uses), "cost": round(sum(u["cost"] for u in uses), 2),
             "tokens": sum(u["tokens"] for u in uses), "uses": len([u for u in uses if u["calls"]]),
             "apps": len({u["project"] for u in uses if u["calls"]}),
             "switched": sum(1 for u in uses if u["route"]) + sum(1 for p in project_rows.values() if p["route"])}
    return {"window": window, "total": total, "uses": uses,
            "projects": sorted(project_rows.values(), key=lambda p: -p["cost"]), "providers": PROVIDERS}


def recent_calls(project_id, category, limit=40):
    with get_session() as db:
        rows = db.execute(text("""
            SELECT created_at, process_name, provider, model, requested_model, status, input_tokens, output_tokens,
                   cache_read_tokens, cache_write_tokens, web_searches, cost, latency_ms
            FROM procmon.ai_calls WHERE project_id = :p AND category = :c
            ORDER BY created_at DESC LIMIT :n""").bindparams(p=project_id, c=category, n=limit)).mappings().all()
    return [dict(r, created_at=r["created_at"].isoformat() + "Z",
                 cost=float(r["cost"]) if r["cost"] is not None else None) for r in rows]


# ---- web --------------------------------------------------------------------------------------------------------------

@bp.route("/api/ai/uses")
@login_required
def api_uses():
    return jsonify(breakdown(request.args.get("window", "30d")))


@bp.route("/api/ai/billed")
@login_required
def api_billed():
    """What the providers billed to each key vs what procmon recorded (provider_usage.py)."""
    data = dict(provider_usage.summary(force=request.args.get("force") == "1"))
    data["key_source"] = provider_usage.key_source()
    data["old_hooks"] = sorted({"%s / %s" % (projects, proc) for projects, procs in _shim_names().items()
                                for proc, version in procs.items() if version < SHIM_KEYS_VERSION})
    return jsonify(data)


@bp.route("/api/ai/admin-key", methods=["POST", "DELETE"])
@login_required
def api_admin_key():
    """{provider, key}: the owner's admin key for the billed-to-your-keys report. The key never comes back out."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "Send JSON."}), 400
    provider = body.get("provider")
    try:
        if request.method == "DELETE":
            provider_usage.remove_key(provider)
        else:
            provider_usage.save_key(provider, body.get("key"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"configured": provider_usage.configured(), "key_source": provider_usage.key_source()})


def _shim_names():
    shim = ai_usage.shim_versions()
    with get_session() as db:
        names = {str(p.id): p.name for p in db.query(Project).all()}
    return {names.get(pid, pid): procs for pid, procs in shim.items()}


@bp.route("/api/ai/uses/calls")
@login_required
def api_use_calls():
    project_id = request.args.get("project_id", "")
    if not ai_usage.valid_project_id(project_id):
        return jsonify({"error": "project_id is required"}), 400
    return jsonify({"calls": recent_calls(project_id, request.args.get("category", ""))})


@bp.route("/api/ai/models")
@login_required
def api_models():
    return jsonify(catalog())


@bp.route("/api/ai/uses/route", methods=["POST"])
@login_required
def api_set_route():
    body = request.get_json(silent=True) or {}
    if not ai_usage.valid_project_id(body.get("project_id")):
        return jsonify({"error": "project_id is required"}), 400
    try:
        set_route(body["project_id"], (body.get("category") or "")[:80], body.get("provider") or None,
                  (body.get("model") or "").strip() or None)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True})


@bp.route("/api/ai/uses/note", methods=["POST"])
@login_required
def api_set_note():
    body = request.get_json(silent=True) or {}
    if not ai_usage.valid_project_id(body.get("project_id")):
        return jsonify({"error": "project_id is required"}), 400
    set_note(body["project_id"], (body.get("category") or "")[:80], body.get("note"))
    return jsonify({"ok": True})


@bp.route("/api/ai/uses.csv")
@login_required
def api_uses_csv():
    window = request.args.get("window", "30d")
    data = breakdown(window)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["app", "use", "label", "what it does", "processes", "models used", "switched to", "claude only",
                     "calls", "errors", "blocked", "tokens in", "tokens out", "cost usd", "unpriced calls",
                     "median latency ms", "first call", "last call"])
    for u in data["uses"]:
        route = u["route"] or u["project_route"]
        writer.writerow([u["project"], u["category"], u["label"] or "", u["what"] or "", " ".join(u["processes"]),
                         "; ".join("%s %s (%d)" % (m["provider"], m["model"], m["calls"]) for m in u["models"]),
                         "%s %s" % (route["provider"], route["model"]) if route else "",
                         "yes" if u["claude_only"] else "", u["calls"], u["errors"], u["blocked"], u["tokens_in"],
                         u["tokens_out"], u["cost"], u["unpriced"], u["p50_ms"] or "", u["first_at"] or "",
                         u["last_at"] or ""])
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=procmon-ai-api-%s-%s.csv"
                             % (window, datetime.now().strftime("%Y-%m-%d"))})


@bp.route("/api/ai/relay", methods=["POST"])
def api_relay():
    """Called by ai_shim for a switched call; no browser session, so the shim's token is the gate."""
    if not hmac.compare_digest(request.headers.get("X-Procmon-AI-Token", ""), ai_env.client_token()):
        return jsonify({"error": "unauthorized"}), 401
    try:
        route = json.loads(request.headers.get("X-Procmon-Route") or "{}")
    except ValueError:
        route = {}
    source = route.get("source")
    from procmon import tripwire
    if tripwire.is_off():
        return jsonify(ai_relay.error_body(source, "AI is off: procmon's daily limit was passed")), 403
    provider, model = route.get("provider"), route.get("model")
    project_id, category = route.get("project_id"), route.get("category") or ""
    if not (ai_usage.valid_project_id(project_id) and provider in PROVIDERS and model):
        return jsonify(ai_relay.error_body(source, "bad route")), 400
    with get_session() as db:
        project = db.query(Project).filter_by(id=project_id).one_or_none()
        name = project.name if project else ""
    if provider != "anthropic" and claude_only(name, category):
        return jsonify(ai_relay.error_body(source, claude_only(name, category))), 403
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(ai_relay.error_body(source, "no request body")), 400
    try:
        answer, streamed = ai_relay.relay(source, body, provider, model)
    except ai_relay.RelayError as e:
        log.warning("relay %s/%s -> %s %s failed: %s", name, category, provider, model, e)
        return Response(json.dumps(ai_relay.error_body(source, str(e))), status=e.status,
                        mimetype="application/json", headers={"x-should-retry": "false"})
    except Exception as e:
        log.exception("relay %s/%s -> %s %s", name, category, provider, model)
        return Response(json.dumps(ai_relay.error_body(source, "translation failed: %s" % e)), status=502,
                        mimetype="application/json", headers={"x-should-retry": "false"})
    if streamed:
        return Response(b"".join(answer), mimetype="text/event-stream")
    return jsonify(answer)


def register(app):
    app.register_blueprint(bp)
