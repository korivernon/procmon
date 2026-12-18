"""Use ahïa AI's models from another ahiasolutions app, linked through ahïa ID (copy this file into the app).

Standard library only, synchronous (async apps: asyncio.to_thread). Needs the app's ahïa ID settings (AHIA_ID_URL,
AHIA_ID_KEY, same as ahia_id_client.py) and optionally AHIA_AI_URL (default https://ai.ahiasolutions.com).

    r = link("soccermomkori")          # for a signed-in ahïa ID member
    r.status  -> "allowed" | "pending" | "off" | "no_account" | "error"
    r.key     -> the app's ahïa API key for that person (store it, encrypted if you can; linking again replaces it)
    r.models  -> [{"id": "local/qwen3:4b-instruct", "label": "Qwen3 4B", "vision": False, ...}]
    r.auto    -> the owner lets this app send work on its own (automatic processing)
    r.message -> what to tell the person (e.g. "Common Grounds is switched off in ahïa › Settings › Connected apps")
    For the same ahïa ID member the link is allowed at once (an ahïa ID assertion; INTEGRATING.md §8), so "pending"
    only comes back from an older ahïa AI.

    status(key)                         # the same shape, from the key (still allowed? models? auto?)
    run_task(key, "Summarize this meeting", input={...}, schema={...}, images=[{"mime": "image/jpeg", "b64": ...}])
        -> the result (JSON matching the schema, or text). Raises AhiaError. Waits in ahïa's queue as long as it takes
           (up to `timeout` seconds), polling in 60-second steps so no request outlives Cloudflare's 100 s.
Photos go to the vision model automatically. With the default "only my models" setting nothing leaves the owner's
server, and the app can't reach Claude or OpenAI through ahïa.
"""
import json
import os
import time
import urllib.error
import urllib.request

UA = "ahia-models-client/1"            # Cloudflare refuses Python's default agent


class AhiaError(Exception):
    pass


class Link:
    def __init__(self, status, key=None, models=None, auto=False, local_only=True, message=""):
        self.status, self.key, self.models, self.auto = status, key, models or [], auto
        self.local_only, self.message = local_only, message

    @property
    def ok(self):
        return self.status == "allowed"

    def __repr__(self):
        return f"Link({self.status!r}, models={len(self.models)}, auto={self.auto})"


def _req(url, body=None, key=None, method=None, timeout=90):
    data = json.dumps(body).encode() if body is not None else None
    h = {"User-Agent": UA, "Content-Type": "application/json"}
    if key:
        h["Authorization"] = "Bearer " + key
    r = urllib.request.Request(url, data=data, headers=h, method=method or ("POST" if data else "GET"))
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise AhiaError(f"couldn't reach ahïa ({e.__class__.__name__})") from e


def ai_url():
    return os.environ.get("AHIA_AI_URL", "https://ai.ahiasolutions.com").rstrip("/")


def link(username: str) -> Link:
    """Link this app to ahïa AI for a signed-in member. Through an ahïa ID assertion (scope "models"): ahïa AI allows
    it at once when it's the same ahïa ID member's own account (no code, no Allow step; still listed in ahïa ›
    Settings › Connected apps, where it can be switched off). Falls back to the older one-time link code when ahïa ID
    or ahïa AI predate assertions."""
    id_url, id_key = os.environ.get("AHIA_ID_URL", "").rstrip("/"), os.environ.get("AHIA_ID_KEY", "")
    if not id_url or not id_key:
        return Link("error", message="ahïa ID isn't set up for this app")
    try:
        st, d = _req(id_url + "/v1/assert", {"username": username, "audience": "ahia-ai", "scope": "models"}, id_key,
                     timeout=8)
        if st == 404 and "account" in (d.get("error") or ""):
            return Link("no_account", message=f"{username} isn't an ahïa ID account")
        if st == 200:
            st, d = _req(ai_url() + "/v1/link", {"assertion": d["assertion"]}, timeout=15)
            if not (st == 400 and "one-time code" in (d.get("error") or "")):   # an older ahïa AI says that
                return _answer(st, d)
        # older ahïa ID / ahïa AI: the one-time link code
        st, d = _req(id_url + "/v1/link-code", {"username": username, "audience": "ahia-ai"}, id_key, timeout=8)
        if st == 404:
            return Link("no_account", message=f"{username} isn't an ahïa ID account")
        if st != 200:
            return Link("error", message=d.get("error") or f"ahïa ID answered {st}")
        st, d = _req(ai_url() + "/v1/link", {"code": d["code"]}, timeout=15)
    except AhiaError as e:
        return Link("error", message=str(e))
    return _answer(st, d)


def _answer(st, d) -> Link:
    if st == 200:
        return Link("allowed", d.get("key"), d.get("models"), bool(d.get("auto")), bool(d.get("local_only", True)))
    if st == 202:
        return Link("pending", message=d.get("message") or "Allow this app in ahïa › Settings › Connected apps")
    if st == 403:
        return Link("off", message=d.get("error") or "This app is switched off in ahïa")
    if st == 404:
        return Link("no_account", message=d.get("error") or "No ahïa AI account for that username")
    return Link("error", message=d.get("error") or f"ahïa answered {st}")


def status(key: str) -> Link:
    try:
        st, d = _req(ai_url() + "/v1/link", key=key, timeout=15)
    except AhiaError as e:
        return Link("error", message=str(e))
    if st == 200:
        return Link(d.get("status", "allowed"), key, d.get("models"), bool(d.get("auto")),
                    bool(d.get("local_only", True)))
    if st in (401, 403):
        return Link("off", message=d.get("error") or "This app's ahïa key no longer works; link again")
    return Link("error", message=d.get("error") or f"ahïa answered {st}")


# ---- which model for which job (asked 12/18: "offer the different model options and select whichever is most
# optimal for whichever task") ----
AUTO = "auto"
KINDS = {
    "quick":   "fast",      # a title, a yes/no, one label, tidying a name: the small model, about twice as fast
    "write":   "default",   # summaries, notes, rewrites, pulling fields out of text: the best of the local models
    "extract": "default",
    "reason":  "think",     # grading, planning, comparing, multi-step numbers: thinks first, slower
    "see":     "vision",    # photos and scans
}
MODEL_CHOICES = [
    {"id": AUTO, "label": "Auto", "note": "picks the best of your models for each job"},
]


def pick_model(kind=None, images=None, models=None):
    """The ahïa model alias for one job. kind: quick | write | extract | reason | see (None = write).
    Photos always go to the model that can see. `models` (Link.models) is checked when given: with no thinking or
    fast model linked, the job falls back to the default model."""
    if images:
        return "vision"
    alias = KINDS.get(kind or "write", "default")
    if models is not None and alias in ("think", "fast"):
        notes = " ".join(str(m.get("note") or "") + " " + str(m.get("label") or "") for m in models).lower()
        if alias == "think" and "think" not in notes:
            return "default"
        if alias == "fast" and "fast" not in notes and "1.7" not in notes:
            return "default"
    return alias


def choose(saved, kind=None, images=None, models=None):
    """What to send as `model`: the person's saved pick, or (saved is empty / "auto") the best one for this job."""
    if saved and saved != AUTO:
        return saved
    return pick_model(kind, images, models)


def run_task(key: str, task: str, input=None, schema=None, model="default", images=None, timeout=1800):
    body = {"task": task, "input": input, "model": model, "wait": 60}
    if schema is not None:
        body["schema"] = schema
    if images:
        body["images"] = images
    st, d = _req(ai_url() + "/v1/tasks", body, key, timeout=90)
    deadline = time.time() + timeout
    while st in (200, 202) and d.get("status") in ("queued", "running") and time.time() < deadline:
        st, d = _req(ai_url() + f"/v1/tasks/{d['id']}?wait=60", key=key, timeout=90)
    if st not in (200, 202):
        raise AhiaError(d.get("error") or f"ahïa answered {st}")
    if d.get("status") != "done":
        raise AhiaError(d.get("error") or f"the task didn't finish ({d.get('status')})")
    return d.get("result")
