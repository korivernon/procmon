"""The same call on ahïa: every Claude call an app procmon runs makes is sent to the owner's ahïa too (asked 12/29,
"whenever claude api is called, run the same call using my model" -- for Grounds first, then "my other apps, as well as
grounds").

The shim (ai_shim/procmon_ai_shim.py) hands over the request and Claude's answer with its usage report. Here the
request becomes an ahïa task (/v1/tasks with `mirror`): ahïa answers it in the background, ahead of training, and
never sees Claude's answer, which ahïa keeps apart and puts in /process-ai-grading's queue beside ahïa's own. Nothing
is graded by itself (12/28: grading waits for /process-ai-grading).

Only what ahïa can answer the same way is sent: text in, text or a forced tool's JSON out. Left out: calls with
photos or documents, web search or other server tools, tool loops (several tools, no forced one), calls too long
for a task, and the projects in SKIP (PracticeOS may hold patient details; Grounds already does this itself,
with its photos, on the meeting's page). At most DAY_CAP a day.

The queue is files under ~/.cache/procmon_ai/mirror, so a procmon restart loses nothing. ~/.config/procmon/
ai_mirror.json can turn it off ({"on": false}) or change the cap and the skip list.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

logger = logging.getLogger("procmon.ai_mirror")

QUEUE = Path(os.path.expanduser("~/.cache/procmon_ai/mirror"))
CONFIG = Path(os.path.expanduser("~/.config/procmon/ai_mirror.json"))
DAY_CAP = 150
SKIP = ("practiceos", "coffee-chats")   # Grounds runs its own side by side (services/compare.py)
MAX_TASK, MAX_INPUT = 16_000, 48_000        # ahïa's own limits for /v1/tasks
KEEP_S = 2 * 86400                          # not sent in two days (ahïa away): dropped
_lock = threading.Lock()
_thread = None


def settings() -> dict:
    s = {"on": True, "day_cap": DAY_CAP, "skip": list(SKIP)}
    try:
        saved = json.loads(CONFIG.read_text())
        if isinstance(saved, dict):
            s.update({k: saved[k] for k in ("on", "day_cap", "skip") if k in saved})
    except (OSError, ValueError):
        pass
    return s


def _ahia_key():
    try:
        from procmon import ahia_models
        with ahia_models._lock:
            return ahia_models._key(ahia_models._load())
    except Exception:
        return None


def wanted(project_name: str | None) -> bool:
    """Whether this project's shim should hand its Claude calls over."""
    s = settings()
    return bool(s["on"]) and (project_name or "").lower() not in {str(x).lower() for x in s["skip"]} \
        and bool(_ahia_key())


def _text(content) -> str | None:
    """A message's text; None when it holds anything else (photos, documents, tool results)."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    parts = []
    for b in content:
        if not isinstance(b, dict) or b.get("type") != "text":
            return None
        parts.append(b.get("text") or "")
    return "\n\n".join(parts)


def to_task(req: dict, answer) -> dict | None:
    """The /v1/tasks body for an Anthropic Messages request, or None when ahïa can't answer it the same way."""
    if not isinstance(req, dict) or not isinstance(req.get("messages"), list) or not req["messages"]:
        return None
    tools = req.get("tools") or []
    if any(not isinstance(t, dict) or t.get("type") not in (None, "custom") for t in tools):
        return None                                       # web search, code execution, computer use...
    choice = req.get("tool_choice") if isinstance(req.get("tool_choice"), dict) else {}
    schema = None
    if tools:
        forced = choice.get("name") if choice.get("type") == "tool" else (tools[0].get("name") if len(tools) == 1
                                                                          and choice.get("type") == "any" else None)
        tool = next((t for t in tools if t.get("name") == forced), None)
        if not tool or not isinstance(tool.get("input_schema"), dict):
            return None                                   # a tool loop: ahïa would have to run the tools
        schema = tool["input_schema"]
    msgs = []
    for m in req["messages"]:
        if not isinstance(m, dict) or m.get("role") not in ("user", "assistant"):
            return None
        t = _text(m.get("content"))
        if t is None:
            return None
        msgs.append({"role": m["role"], "content": t})
    system = req.get("system")
    system = _text(system) if system else ""
    if system is None:
        return None
    if isinstance(answer, (dict, list)):
        answer = json.dumps(answer, ensure_ascii=False)
    if not isinstance(answer, str) or not answer.strip():
        return None
    task = (system or "").strip() or "Answer the request below."
    input_ = msgs[0]["content"] if len(msgs) == 1 and msgs[0]["role"] == "user" else {"conversation": msgs}
    if len(task) > MAX_TASK or len(json.dumps(input_)) > MAX_INPUT:
        return None
    body = {"task": task, "input": input_, "model": "default"}
    if schema:
        body["schema"] = schema
    return {"body": body, "answer": answer}


def take(project_name: str, category: str, mirror: dict) -> bool:
    """A Claude call the shim handed over: queued for ahïa if it's one ahïa can answer. Never raises."""
    try:
        if not wanted(project_name) or not isinstance(mirror, dict):
            return False
        t = to_task(mirror.get("request"), mirror.get("answer"))
        if not t:
            return False
        use = (category or "").strip()[:100]
        t["body"]["label"] = ("%s · %s" % (project_name, use))[:80] if use else project_name[:80]
        t["body"]["mirror"] = {"answer": t["answer"], "model": str(mirror.get("model") or "claude")[:80],
                               "app": project_name, "use": use}
        QUEUE.mkdir(parents=True, exist_ok=True)
        name = "%d-%s.json" % (int(time.time() * 1000), uuid.uuid4().hex[:8])
        tmp = QUEUE / (name + ".tmp")
        tmp.write_text(json.dumps({"at": time.time(), "body": t["body"]}))
        tmp.replace(QUEUE / name)
        _ensure_thread()
        return True
    except Exception:
        logger.exception("ai_mirror: couldn't queue a call from %s", project_name)
        return False


def _sent_today() -> int:
    p = QUEUE / "sent.json"
    try:
        d = json.loads(p.read_text())
        return int(d.get("n", 0)) if d.get("day") == time.strftime("%Y-%m-%d") else 0
    except (OSError, ValueError):
        return 0


def _count_sent():
    (QUEUE / "sent.json").write_text(json.dumps({"day": time.strftime("%Y-%m-%d"), "n": _sent_today() + 1}))


def _post(body: dict, key: str) -> str:
    from procmon import ahia_models_client
    req = urllib.request.Request(ahia_models_client.ai_url() + "/v1/tasks", data=json.dumps(body).encode(),
                                 method="POST", headers={"Content-Type": "application/json",
                                                         "User-Agent": ahia_models_client.UA,   # Cloudflare 1010s urllib's
                                                         "Authorization": "Bearer " + key})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode()).get("id") or ""


def _from_ahia(e) -> bool:
    """Whether a refusal came from ahïa itself (a JSON error), not from something in front of it like Cloudflare (a
    plain-text "error code: 1010"): only ahïa's own refusals drop the call; the rest wait for the next round."""
    try:
        return isinstance(json.loads(e.read() or b"{}"), dict)
    except (ValueError, OSError, AttributeError):
        return False


def send_waiting(post=_post) -> int:
    """Sends what's queued, oldest first; returns how many went. A 4xx drops the call (ahïa won't take it); anything
    else leaves it for the next round."""
    with _lock:
        files = sorted(QUEUE.glob("*.json")) if QUEUE.exists() else []
        files = [f for f in files if f.name != "sent.json"]
        if not files:
            return 0
        key, s = _ahia_key(), settings()
        if not key or not s["on"]:
            return 0
        n = 0
        for f in files:
            try:
                item = json.loads(f.read_text())
            except (OSError, ValueError):
                f.unlink(missing_ok=True)
                continue
            if time.time() - float(item.get("at") or 0) > KEEP_S:
                f.unlink(missing_ok=True)
                continue
            if _sent_today() >= int(s["day_cap"]):
                f.unlink(missing_ok=True)                 # over the day's cap: this one isn't run on ahïa
                continue
            try:
                post(item["body"], key)
            except urllib.error.HTTPError as e:
                if 400 <= e.code < 500 and e.code != 429 and _from_ahia(e):
                    logger.warning("ai_mirror: ahïa refused a call (%s): dropped", e.code)
                    f.unlink(missing_ok=True)
                    continue
                break
            except Exception:
                break                                     # ahïa unreachable: try again next round
            f.unlink(missing_ok=True)
            _count_sent()
            n += 1
        return n


def _loop():
    while True:
        try:
            send_waiting()
        except Exception:
            logger.exception("ai_mirror: send round failed")
        time.sleep(30)


def _ensure_thread():
    global _thread
    if _thread is None or not _thread.is_alive():
        _thread = threading.Thread(target=_loop, daemon=True, name="ai-mirror")
        _thread.start()
