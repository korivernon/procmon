"""ahïa: the owner's own models, on their own server, as procmon's AI choice (asked 12/09: "also add to all of my
applications the ability to send off queries to the linked ai account model instead of relying on chat gpt/claude
api").

procmon's only AI of its own is the /claude page's tips (three ideas to use the rest of an under-used Claude Code
window, claude_usage.py); the 5 PM recap email has no AI in it. With "ahïa" chosen on /ai, a tip goes to ahïa's
run_task with the same prompt instead of Haiku on the Anthropic API.

Linking (ahia_models_client, copied from ahia-id/clients): procmon has one owner and no user table, so the link is for
PROCMON_OWNER (the owner's ahïa ID username). Opening the /ai page's AI choice, and signing in, call link(owner) the
first time and status(key) after that; "off" forgets the key and puts the tips back on Haiku. The key is kept
Fernet-encrypted (under a key derived from FLASK_SECRET_KEY) in a 0600 file in ~/.config/procmon, never logged.

Tips are asked for on their own (the watch loop, when a window is about to reset with a lot unused), so they only go
to ahïa when the link says ahïa lets procmon send work on its own ("auto"); otherwise they stay on Haiku and the page
says why. There is no queue of AI jobs here, so no "Process automatically" switch. When ahïa fails or its answer
doesn't fit, the tip falls back to Haiku (when ANTHROPIC_API_KEY is set) and the error shows on /ai and on the tip.
"""
import base64
import hashlib
import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone

from procmon import ahia_models_client as client

log = logging.getLogger(__name__)

STATE_PATH = os.environ.get("PROCMON_AHIA_STATE") or os.path.expanduser("~/.config/procmon/ahia_models.json")
RECHECK = timedelta(hours=6)            # an "off" / "no account" / "error" answer is asked again after this
_lock = threading.Lock()


def _owner():
    return os.environ.get("PROCMON_OWNER", "soccermomkori").strip()


def configured():
    return bool(os.environ.get("AHIA_ID_URL") and os.environ.get("AHIA_ID_KEY"))


# ---- storage ---------------------------------------------------------------------------------------------------------

def _fernet():
    from cryptography.fernet import Fernet
    secret = os.environ.get("FLASK_SECRET_KEY") or ""
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"procmon-ahia:" + secret.encode()).digest()))


def _load():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(d):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(d, f)
    os.replace(tmp, STATE_PATH)


def _key(d):
    if not d.get("key_enc"):
        return None
    try:
        return _fernet().decrypt(d["key_enc"].encode()).decode()
    except Exception:                    # FLASK_SECRET_KEY changed: link again
        return None


def _clean_models(models):
    out = []
    for m in models or []:
        if isinstance(m, dict) and m.get("id"):
            out.append({"id": str(m["id"])[:120], "label": str(m.get("label") or m["id"])[:80],
                        "vision": bool(m.get("vision"))})
    return out


def _now():
    return datetime.now(timezone.utc)


# ---- linking ---------------------------------------------------------------------------------------------------------

def _apply(d, r):
    d["checked_at"] = _now().isoformat()
    if r.status == "allowed":
        if r.key:
            d["key_enc"] = _fernet().encrypt(r.key.encode()).decode()
        d.update(status="allowed", message=None, models=_clean_models(r.models), auto=bool(r.auto),
                 local_only=bool(r.local_only))
        ids = {m["id"] for m in d["models"]}
        if d.get("model") not in ids:
            d["model"] = client.AUTO                              # Auto: the best linked model for each job
    elif r.status == "off":
        d.pop("key_enc", None)
        d.update(status="off", message=r.message, auto=False)          # the models stay listed as last known
        if d.get("mode") == "ahia":
            d["mode"] = "anthropic"          # back to how it was
    elif r.status == "error" and d.get("key_enc"):
        d["message"] = r.message             # can't reach ahïa right now: keep the link, say so
    else:                                    # pending / no_account / error with no key yet
        d.update(status=r.status, message=r.message, auto=False)
    return d


def refresh(force=False):
    """Link (first time) or check the link (after). Called when /ai loads the AI choice, and at sign-in. Never raises."""
    if not configured():
        return view()
    with _lock:
        d = _load()
        checked = d.get("checked_at")
        fresh = checked and _now() - datetime.fromisoformat(checked) < (timedelta(minutes=1) if d.get("status") ==
                                                                           "allowed" else RECHECK)
        if fresh and not force:
            return _view(d)
        key = _key(d)
        try:
            r = client.status(key) if key else client.link(_owner())
            if key and r.status == "off":
                r2 = client.link(_owner())     # a replaced key answers "off": one fresh link before giving up
                if r2.status != "error":
                    r = r2
        except Exception as e:               # the client already turns network trouble into "error"; belt and braces
            r = client.Link("error", message=f"couldn't reach ahïa ({type(e).__name__})")
        _save(_apply(d, r))
        return _view(d)


def refresh_in_background():
    threading.Thread(target=refresh, kwargs={"force": True}, daemon=True, name="ahia-link").start()


def choose(mode=None, model=None):
    """mode: "anthropic" (Haiku on the API) or "ahia". model: one of the linked models' ids, or "auto" (the best one
    for each job; an older saved "default" means the same)."""
    with _lock:
        d = _load()
        if mode in ("anthropic", "ahia"):
            if mode == "ahia" and not (d.get("status") == "allowed" and _key(d)):
                raise ValueError("ahïa isn't linked")
            d["mode"] = mode
        if model is not None:
            if model in ("default", ""):
                model = client.AUTO
            if model != client.AUTO and model not in {m["id"] for m in d.get("models") or []}:
                raise ValueError("unknown model")
            d["model"] = model
        _save(d)
        return _view(d)


def _saved_model(d):
    """The saved pick; empty, "default" (the old name) and "auto" are all Auto."""
    m = d.get("model")
    return client.AUTO if m in (None, "", "default", client.AUTO) else m


def _view(d):
    """What the page sees: never the key."""
    linked = d.get("status") == "allowed" and bool(d.get("key_enc"))
    mode = d.get("mode") if d.get("mode") == "ahia" and linked else "anthropic"
    why = None
    if mode == "ahia" and not d.get("auto"):
        why = ("ahïa doesn't let procmon send work on its own (ahïa › Settings › Connected apps), and tips are asked "
               "for on their own, so they stay on Haiku.")
    return {"configured": configured(), "owner": _owner(), "status": d.get("status") or ("none" if configured()
            else "not_configured"), "message": d.get("message"), "linked": linked, "mode": mode,
            "models": d.get("models") or [], "model": _saved_model(d), "auto": bool(d.get("auto")),
            "local_only": d.get("local_only", True), "checked_at": d.get("checked_at"), "last_error": d.get("last_error"),
            "last_error_at": d.get("last_error_at"), "last_ok_at": d.get("last_ok_at"), "auto_note": why,
            "anthropic_key": bool(os.environ.get("ANTHROPIC_API_KEY"))}


def view():
    with _lock:
        return _view(_load())


def usable():
    """Tips go to ahïa: chosen, linked, and ahïa lets procmon send work on its own."""
    v = view()
    return v["mode"] == "ahia" and v["linked"] and v["auto"]


# ---- running ---------------------------------------------------------------------------------------------------------

def run(task, input=None, schema=None, timeout=900, kind=None, images=None):
    """run_task with the chosen model, or on Auto the best linked one for this kind of job (quick | write | extract |
    reason | see; asked 12/18: "select whichever is most optimal for whichever task"). Blocks for as long as ahïa takes: call it from a worker thread, never a request.
    Raises client.AhiaError. Records the last error / success for the /ai page."""
    with _lock:
        d = _load()
        key = _key(d)
        model = client.choose(_saved_model(d), kind=kind, images=images, models=d.get("models") or None)
    if not key:
        raise client.AhiaError("ahïa isn't linked")
    try:
        result = client.run_task(key, task, input=input, schema=schema, model=model, images=images, timeout=timeout)
    except client.AhiaError as e:
        note(str(e))
        e.noted = True                       # so a caller's fallback doesn't record it twice
        raise
    return result


def note(error=None):
    """Remember the last problem (or success) so /ai can show it."""
    with _lock:
        d = _load()
        if error:
            d["last_error"], d["last_error_at"] = str(error)[:300], _now().isoformat()
        else:
            d["last_ok_at"] = _now().isoformat()
        _save(d)
