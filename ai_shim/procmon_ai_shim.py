"""
Loaded into every process procmon launches. Sits under the Anthropic and OpenAI SDKs (they send through httpx or its fork httpx2) so
AI calls are counted, and refused when procmon's lever is off, with no change to the app.

Stdlib only, since it loads into every app's venv. Nothing here may raise into the app.

Levers are read in the background, so an AI call never waits on procmon. If procmon is unreachable the last known
levers hold (kept on disk, so an "off" survives an app restart during an outage); with none known, AI is allowed.
A procmon restart must not stop trading AI.

Apps can name what a call is for. `import procmon_ai_shim` only succeeds under procmon, which is how an app senses
it is being managed:
    with procmon_ai_shim.category("pm_decision"): client.messages.create(...)
A call with no name is categorized by the module that made it.
"""
from __future__ import annotations

import atexit
import collections
import contextlib
import contextvars
import importlib.abc
import importlib.util
import json
import zlib
import os
import sys
import threading
import time
import urllib.parse
import urllib.request

POLL_SECONDS = 15
SHIM_VERSION = 4            # 2: model switching (routes) and latency; 3: key hint; 4: mirror. procmon flags older ones
_AI_HOSTS = {"api.anthropic.com": "anthropic", "api.openai.com": "openai", "api.x.ai": "xai",
             "generativelanguage.googleapis.com": "google"}

_category = contextvars.ContextVar("procmon_ai_category", default=None)
_events = collections.deque(maxlen=5000)
_declared = set()
_lock = threading.Lock()
_wake = threading.Event()
_policy = {"enabled": True, "disabled": set(), "known": False, "routes": {}, "mirror": False}
_thread_pid = None
_fetched = False
# Set by outside.py in a Python script procmon didn't start (12/26: a hand-run grading loop spent ~$30 unseen):
# {"script", "cwd", "prefix"}. procmon works out the project from it and answers with the same levers.
_outside = None


def _project():
    return "outside" if _outside else os.environ.get("PROCMON_AI_PROJECT", "")


def _server():
    """(procmon's address, the token) -- from the launch environment, or the defaults for a hand-run script."""
    url, token = os.environ.get("PROCMON_AI_URL", ""), os.environ.get("PROCMON_AI_TOKEN", "")
    if _outside and not (url and token):
        with open(os.path.expanduser("~/.config/procmon/ai_token")) as f:
            url, token = "http://127.0.0.1:8600", f.read().strip()
    return url, token


def _cache_path():
    return os.path.join(os.path.expanduser("~/.cache/procmon_ai"), _project() + ".json")


def _load_cached_policy():
    try:
        with open(_cache_path()) as f:
            saved = json.load(f)
        _policy.update(enabled=bool(saved.get("enabled", True)), disabled=set(saved.get("disabled", [])), known=True,
                       routes=saved.get("routes") if isinstance(saved.get("routes"), dict) else {})
    except Exception:
        pass


def _save_policy():
    try:
        os.makedirs(os.path.dirname(_cache_path()), exist_ok=True)
        tmp = "%s.%d" % (_cache_path(), os.getpid())
        with open(tmp, "w") as f:
            json.dump({"enabled": _policy["enabled"], "disabled": sorted(_policy["disabled"]),
                       "routes": _policy["routes"]}, f)
        os.replace(tmp, _cache_path())
    except Exception:
        pass


def _sync(timeout=5.0):
    with _lock:
        batch = list(_events)
        _events.clear()
        categories = sorted(_declared)
    body = {"project_id": _project(), "process": os.environ.get("PROCMON_AI_PROCESS", ""),
            "categories": categories, "events": batch, "shim": SHIM_VERSION}
    if _outside:
        body["outside"] = dict(_outside, pid=os.getpid())
    try:
        url, token = _server()
        request = urllib.request.Request(url + "/api/ai/sync", data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json", "X-Procmon-AI-Token": token})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            answer = json.loads(response.read().decode())
    except Exception:
        with _lock:
            _events.extendleft(reversed(batch))    # procmon is restarting or down: keep them for the next try
        return False
    if answer.get("managed"):
        routes = answer.get("routes") if isinstance(answer.get("routes"), dict) else _policy["routes"]
        changed = (answer["enabled"], set(answer["disabled"]), routes) != \
            (_policy["enabled"], _policy["disabled"], _policy["routes"])
        _policy.update(enabled=answer["enabled"], disabled=set(answer["disabled"]), known=True, routes=routes)
        _policy["mirror"] = bool(answer.get("mirror"))
        if changed:
            _save_policy()
    return True


def _loop():
    while True:
        woken = _wake.wait(POLL_SECONDS)
        _wake.clear()
        if woken:
            time.sleep(2)       # let a burst of calls share one request
        _sync()


def _ensure_thread():
    # A forked child (multiprocessing) inherits the pid check but not the thread, so it starts its own.
    global _thread_pid
    if _thread_pid != os.getpid():
        _thread_pid = os.getpid()
        threading.Thread(target=_loop, daemon=True, name="procmon-ai").start()


def _ensure_policy():
    global _fetched
    _ensure_thread()
    if not _fetched:
        _fetched = True
        _load_cached_policy()
        _sync(timeout=1.5)


def _record(name, status, **fields):
    event = {"ts": time.time(), "category": name, "status": status}
    event.update(fields)
    with _lock:
        _declared.add(name)
        _events.append(event)
    _wake.set()
    _ensure_thread()


# ---- what apps call -----------------------------------------------------------------------------------------------

@contextlib.contextmanager
def category(name):
    """Names what the AI calls inside this block are for."""
    token = _category.set(name)
    try:
        yield
    finally:
        _category.reset(token)


def check(name=None):
    """False if procmon's levers refuse this right now, counted as a blocked call. name=None asks about the whole
    project. Lets an app refuse up front with its own message instead of failing at the HTTP call."""
    try:
        if _is_on(name):
            return True
        _record(name or "general", "blocked")
        return False
    except Exception:
        return True


def _is_on(name):
    _ensure_policy()
    return _policy["enabled"] and name not in _policy["disabled"]


def declare(names):
    """Registers an app's categories so their levers exist before the first call of each."""
    try:
        with _lock:
            _declared.update(names)
        _wake.set()
        _ensure_thread()
    except Exception:
        pass


# ---- the hook under the SDKs ---------------------------------------------------------------------------------------

def _classify(request):
    """The provider if this request is a billable AI call, else None."""
    try:
        if request.method != "POST":
            return None
        host, path = request.url.host, request.url.path
        if path.endswith("/count_tokens"):
            return None
        if host in _AI_HOSTS:
            return _AI_HOSTS[host]
        if path.endswith(("/chat/completions", "/v1/messages")):
            return host
    except Exception:
        pass
    return None


def _caller_category():
    """The module that made the call, skipping the SDKs and the standard library: prediction_mm.news.sentiment ->
    news.sentiment."""
    frame = sys._getframe(2)
    for _ in range(80):
        if frame is None:
            break
        filename = frame.f_code.co_filename
        if (filename != __file__ and "site-packages" not in filename and "/lib/python3" not in filename
                and not filename.startswith("<")):
            module = frame.f_globals.get("__name__", "")
            if module == "__main__":
                return os.path.splitext(os.path.basename(filename))[0]
            return module.split(".", 1)[-1] or "general"
        frame = frame.f_back
    return "general"


def _usage_fields(usage):
    if not isinstance(usage, dict):
        return {}
    details = usage.get("prompt_tokens_details") or {}
    cached = int(details.get("cached_tokens") or 0)
    fields = {
        "input_tokens": int(usage.get("input_tokens") or 0) or max(int(usage.get("prompt_tokens") or 0) - cached, 0),
        "output_tokens": int(usage.get("output_tokens") or usage.get("completion_tokens") or 0),
        "cache_write_tokens": int(usage.get("cache_creation_input_tokens") or 0),
        "cache_read_tokens": int(usage.get("cache_read_input_tokens") or 0) or cached,
        "web_searches": int((usage.get("server_tool_use") or {}).get("web_search_requests") or 0),
    }
    return {key: value for key, value in fields.items() if value}


def _request_model(request):
    try:
        return json.loads(request.content).get("model")
    except Exception:
        return None


def _decoder(encoding):
    """A function turning one wire chunk into plain bytes, or None when the stream isn't compressed."""
    encoding = (encoding or "").lower().strip()
    if encoding in ("", "identity"):
        return None
    if encoding in ("gzip", "x-gzip", "deflate"):
        d = zlib.decompressobj(zlib.MAX_WBITS | 32)      # 32: gzip or zlib header, whichever it is
        return d.decompress
    if encoding == "br":
        try:
            import brotli
        except ImportError:
            try:
                import brotlicffi as brotli
            except ImportError:
                return lambda chunk: b""
        d = brotli.Decompressor()
        return getattr(d, "process", None) or d.decompress
    if encoding == "zstd":
        try:
            import zstandard
        except ImportError:
            return lambda chunk: b""
        return zstandard.ZstdDecompressor().decompressobj().decompress
    return lambda chunk: b""


class _StreamScan:
    """Reads the token counts out of a streamed response as the app consumes it."""

    def __init__(self, on_done, encoding="", collect=False):
        self.on_done, self.carry, self.fields, self.model, self.done = on_done, b"", {}, None, False
        self.decoder = _decoder(encoding)
        self.collect, self.blocks = collect, {}       # collect: the answer too, for ahïa's copy (ai_mirror.py)

    def feed(self, chunk):
        # The tee sees the bytes as they came off the wire, so a gzip/deflate/br stream is unpacked here first (the
        # app's own copy is untouched). Without this every compressed stream recorded 0 tokens.
        try:
            if self.decoder is not None:
                chunk = self.decoder(chunk)
            lines = (self.carry + chunk).split(b"\n")
            self.carry = lines.pop()
            for line in lines:
                if line.startswith(b"data:") and b'"usage"' in line:
                    self._read(json.loads(line[5:]))
                elif self.collect and line.startswith(b"data:") and b'"content_block_' in line:
                    self._block(json.loads(line[5:]))
        except Exception:
            self.carry = b""

    def _block(self, data):
        i = data.get("index", 0)
        if data.get("type") == "content_block_start":
            b = data.get("content_block") or {}
            self.blocks[i] = {"type": b.get("type"), "text": b.get("text") or "", "json": ""}
        elif data.get("type") == "content_block_delta" and i in self.blocks:
            d = data.get("delta") or {}
            self.blocks[i]["text"] += d.get("text") or ""
            self.blocks[i]["json"] += d.get("partial_json") or ""

    def answer(self):
        return _answer_of([{"type": b["type"], "text": b["text"],
                            "input": json.loads(b["json"] or "{}") if b["type"] == "tool_use" else None}
                           for _, b in sorted(self.blocks.items())])

    def _read(self, data):
        message = data.get("message") if isinstance(data.get("message"), dict) else data
        self.model = message.get("model") or self.model
        for key, value in _usage_fields(message.get("usage")).items():
            self.fields[key] = max(self.fields.get(key, 0), value)      # message_delta's counts are cumulative

    def finish(self):
        if not self.done:
            self.done = True
            self.on_done(self.fields, self.model)


class _BodyScan:
    """A plain JSON answer the SDK hasn't read yet (newer SDKs send with stream=True and read afterwards): its usage is
    read once the app has pulled the whole body through."""

    def __init__(self, on_done, encoding=""):
        self.on_done, self.parts, self.size, self.done, self.data = on_done, [], 0, False, None
        self.decoder = _decoder(encoding)

    def feed(self, chunk):
        try:
            if self.decoder is not None:
                chunk = self.decoder(chunk)
            if self.size < 8_000_000:
                self.parts.append(chunk)
                self.size += len(chunk)
        except Exception:
            pass

    def finish(self):
        if self.done:
            return
        self.done = True
        fields, model = {}, None
        try:
            self.data = json.loads(b"".join(self.parts))
            fields, model = _usage_fields(self.data.get("usage")), self.data.get("model")
        except Exception:
            pass
        self.on_done(fields, model)


def _blocked_response(httpx, request, name):
    # A refusal the SDKs already understand: raises their PermissionDeniedError, never retried, and lands in whatever
    # the app already does when an AI call fails.
    return httpx.Response(403, request=request, headers={"x-should-retry": "false"},
                          json={"type": "error", "error": {"type": "permission_error",
                                                           "message": "AI is turned off in procmon (%s)" % name}})


def _name():
    if _outside:
        return "script: " + _outside["script"]
    return _category.get() or _caller_category()


def _before(httpx, request):
    """(provider, category, blocked response or None); provider None means not an AI call."""
    provider = _classify(request)
    if not provider:
        return None, None, None
    name = _name()
    if not _is_on(name):
        _record(name, "blocked", provider=provider, model=_request_model(request))
        return provider, name, _blocked_response(httpx, request, name)
    return provider, name, None


def _route(httpx, request, provider, name):
    """(request to send, provider to record, model the app asked for) when procmon switches this use's model, else
    None. Same provider: the model is rewritten and the call goes where it was going. Another provider: the call goes
    to procmon's /api/ai/relay, which translates it and answers in the shape the app's SDK expects."""
    routes = _policy.get("routes") or {}
    route = routes.get(name) or routes.get("")
    if not route or not route.get("model") or not route.get("provider"):
        return None
    path = request.url.path
    source = "anthropic" if path.endswith("/v1/messages") else "openai" if path.endswith("/chat/completions") else None
    if source is None:
        return None
    body = json.loads(request.content)
    asked = body.get("model")
    target, model = route["provider"], route["model"]
    if target == provider:
        if model == asked:
            return None
        body["model"] = model
        headers = [(k, v) for k, v in request.headers.multi_items() if k.lower() != "content-length"]
        return (httpx.Request(request.method, request.url, headers=headers, content=json.dumps(body).encode(),
                              extensions=request.extensions), target, asked)
    headers = {"Content-Type": "application/json", "Accept": request.headers.get("accept", "application/json"),
               "X-Procmon-AI-Token": os.environ.get("PROCMON_AI_TOKEN", ""),
               "X-Procmon-Route": json.dumps({"source": source, "provider": target, "model": model,
                                              "project_id": _project(), "category": name})}
    return (httpx.Request("POST", os.environ.get("PROCMON_AI_URL", "") + "/api/ai/relay", headers=headers,
                          content=request.content, extensions=request.extensions), target, asked)


def _key_hint(request):
    """The key a call is billed to, redacted the way Anthropic's Console shows it (first 16 characters ... last 4), so
    procmon can line its records up with the providers' usage reports. A call procmon relayed is billed to procmon's
    own key."""
    try:
        if request.url.path.endswith("/api/ai/relay"):
            return "procmon:" + json.loads(request.headers.get("x-procmon-route") or "{}").get("provider", "")
        key = request.headers.get("x-api-key") or ""
        if not key:
            auth = request.headers.get("authorization") or ""
            key = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        return key[:16] + "..." + key[-4:] if len(key) > 24 else None
    except Exception:
        return None


def _answer_of(blocks):
    """Claude's answer from its content blocks: a tool's input (structured output) or the text."""
    for b in blocks or []:
        if isinstance(b, dict) and b.get("type") == "tool_use" and isinstance(b.get("input"), dict):
            return b["input"]
    text = "".join(b.get("text") or "" for b in blocks or [] if isinstance(b, dict) and b.get("type") == "text")
    return text or None


def _mirror_request(request, provider, routed_from):
    """The request as JSON when this call should be copied to ahïa (procmon says so, a plain Claude Messages call that
    went through), else None."""
    if not _policy.get("mirror") or provider != "anthropic" or routed_from or _outside:
        return None
    if not request.url.path.endswith("/v1/messages") or len(request.content or b"") > 300_000:
        return None
    try:
        body = json.loads(request.content)
    except Exception:
        return None
    return body if isinstance(body, dict) and isinstance(body.get("messages"), list) else None


def _with_mirror(fields, req, answer, model):
    if req is not None and answer:
        fields = dict(fields, mirror={"request": req, "answer": answer, "model": model or req.get("model")})
    return fields


def _after(response, request, provider, name, scan_factory, started=None, routed_from=None):
    base = {"provider": provider, "model": _request_model(request), "key_hint": _key_hint(request)}
    if routed_from:
        base["routed_from"] = routed_from
    if started is not None:
        base["latency_ms"] = int((time.time() - started) * 1000)
    status = "ok" if response.status_code < 400 else "error"
    content_type = response.headers.get("content-type", "")
    req = None
    if status == "ok":
        try:
            req = _mirror_request(request, provider, routed_from)
        except Exception:
            req = None
    if "text/event-stream" in content_type and status == "ok":
        scan = None

        def done(fields, model):
            if started is not None:
                base["latency_ms"] = int((time.time() - started) * 1000)
            answer = None
            if req is not None:
                try:
                    answer = scan.answer()
                except Exception:
                    answer = None
            _record(name, status, **_with_mirror(dict(base, model=model or base["model"], **fields), req, answer,
                                                 model))
        scan = _StreamScan(done, response.headers.get("content-encoding", ""), collect=req is not None)
        scan_factory(scan)
        return
    try:
        response.content
    except Exception:                       # not read yet: read the usage as the app reads the body
        body_scan = None

        def done_body(fields, model):
            if started is not None:
                base["latency_ms"] = int((time.time() - started) * 1000)
            data = body_scan.data if isinstance(body_scan.data, dict) else {}
            _record(name, status, **_with_mirror(dict(base, model=model or base["model"], **fields), req,
                                                 _answer_of(data.get("content")), model))
        body_scan = _BodyScan(done_body, response.headers.get("content-encoding", ""))
        scan_factory(body_scan)
        return
    fields = {}
    answer = None
    try:
        data = json.loads(response.content)
        fields = _usage_fields(data.get("usage"))
        base["model"] = data.get("model") or base["model"]
        answer = _answer_of(data.get("content")) if req is not None else None
    except Exception:
        pass
    _record(name, status, **_with_mirror(dict(base, **fields), req, answer, base["model"]))


def _patch(httpx):
    if getattr(httpx.Client.send, "_procmon", False):      # once per library, however many times install() runs
        return
    class _SyncTee(httpx.SyncByteStream):
        def __init__(self, inner, scan):
            self.inner, self.scan = inner, scan

        def __iter__(self):
            for chunk in self.inner:
                self.scan.feed(chunk)
                yield chunk
            self.scan.finish()

        def close(self):
            self.scan.finish()
            self.inner.close()

    class _AsyncTee(httpx.AsyncByteStream):
        def __init__(self, inner, scan):
            self.inner, self.scan = inner, scan

        async def __aiter__(self):
            async for chunk in self.inner:
                self.scan.feed(chunk)
                yield chunk
            self.scan.finish()

        async def aclose(self):
            self.scan.finish()
            await self.inner.aclose()

    sync_send, async_send = httpx.Client.send, httpx.AsyncClient.send

    def pretend(client):
        # a test's stand-in for the network, in a script procmon didn't start: nothing is billed
        return _outside and (isinstance(client._transport, httpx.MockTransport) or "respx" in sys.modules)

    def send(self, request, **kwargs):
        try:
            if pretend(self):
                return sync_send(self, request, **kwargs)
            provider, name, blocked = _before(httpx, request)
        except Exception:
            return sync_send(self, request, **kwargs)
        if blocked is not None:
            return blocked
        if not provider:
            return sync_send(self, request, **kwargs)
        routed_from = None
        try:
            switched = _route(httpx, request, provider, name)
            if switched is not None:
                request, provider, routed_from = switched
        except Exception:
            pass                                            # a switch that can't be built: the call goes as written
        started = time.time()
        try:
            response = sync_send(self, request, **kwargs)
        except Exception:
            _record(name, "error", provider=provider, model=_request_model(request), routed_from=routed_from,
                    key_hint=_key_hint(request),
                    latency_ms=int((time.time() - started) * 1000))
            raise
        try:
            def wrap(scan):
                response.stream = _SyncTee(response.stream, scan)
            _after(response, request, provider, name, wrap, started, routed_from)
        except Exception:
            pass
        return response

    async def asend(self, request, **kwargs):
        try:
            if pretend(self):
                return await async_send(self, request, **kwargs)
            provider, name, blocked = _before(httpx, request)
        except Exception:
            return await async_send(self, request, **kwargs)
        if blocked is not None:
            return blocked
        if not provider:
            return await async_send(self, request, **kwargs)
        routed_from = None
        try:
            switched = _route(httpx, request, provider, name)
            if switched is not None:
                request, provider, routed_from = switched
        except Exception:
            pass                                            # a switch that can't be built: the call goes as written
        started = time.time()
        try:
            response = await async_send(self, request, **kwargs)
        except Exception:
            _record(name, "error", provider=provider, model=_request_model(request), routed_from=routed_from,
                    key_hint=_key_hint(request),
                    latency_ms=int((time.time() - started) * 1000))
            raise
        try:
            def wrap(scan):
                response.stream = _AsyncTee(response.stream, scan)
            _after(response, request, provider, name, wrap, started, routed_from)
        except Exception:
            pass
        return response

    send._procmon = asend._procmon = True
    httpx.Client.send = send
    httpx.AsyncClient.send = asend


def _raw_provider(method, url):
    """The provider for a call made without an SDK; only the providers' own addresses count."""
    parts = urllib.parse.urlsplit(str(url))
    if str(method).upper() != "POST" or parts.path.endswith("/count_tokens"):
        return None
    return _AI_HOSTS.get(parts.hostname or "")


def _speech(url, body):
    """OpenAI's text-to-speech answers with sound and no token counts, so they're worked out from the text: about 900
    characters a minute, 1,250 audio tokens a minute."""
    if not (urllib.parse.urlsplit(str(url)).path.endswith("/audio/speech") and isinstance(body, dict)):
        return {}
    chars = len(str(body.get("input") or ""))
    return {"input_tokens": chars // 4, "output_tokens": int(chars * 1.39)}


def _hint_of(headers):
    low = {str(k).lower(): str(v) for k, v in dict(headers or {}).items()}
    key = low.get("x-api-key") or low.get("authorization", "")
    key = key[7:].strip() if key.lower().startswith("bearer ") else key
    return key[:16] + "..." + key[-4:] if len(key) > 24 else None


def _patch_requests(requests):
    real = requests.Session.send
    if getattr(real, "_procmon", False):
        return

    def send(self, request, **kwargs):
        try:
            provider = _raw_provider(request.method, request.url)
            name = _name() if provider else None
            refused = bool(provider) and not _is_on(name)
            if refused:
                _record(name, "blocked", provider=provider)
        except Exception:
            provider, refused = None, False
        if refused:
            raise requests.exceptions.RequestException("AI is turned off in procmon (%s)" % name)
        response = real(self, request, **kwargs)
        if provider:
            try:
                fields, model = {}, None
                try:
                    model = json.loads(request.body or b"{}").get("model")
                except Exception:
                    pass
                if not kwargs.get("stream"):
                    try:
                        data = response.json()
                        fields, model = _usage_fields(data.get("usage")), data.get("model") or model
                    except Exception:
                        pass
                _record(name, "ok" if response.status_code < 400 else "error", provider=provider, model=model,
                        key_hint=_hint_of(request.headers), **fields)
            except Exception:
                pass
        return response
    send._procmon = True
    requests.Session.send = send


class _AioTee:
    """An aiohttp response's body, read through a scan. Everything else is the real one's."""

    def __init__(self, inner, scan):
        self._inner, self._scan = inner, scan

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def _seen(self, chunk):
        if chunk:
            self._scan.feed(chunk)
        if self._inner.at_eof():
            self._scan.finish()
        return chunk

    async def read(self, n=-1):
        return self._seen(await self._inner.read(n))

    async def readany(self):
        return self._seen(await self._inner.readany())

    async def readexactly(self, n):
        return self._seen(await self._inner.readexactly(n))

    async def readuntil(self, *args, **kwargs):
        return self._seen(await self._inner.readuntil(*args, **kwargs))

    async def readline(self, *args, **kwargs):
        return self._seen(await self._inner.readline(*args, **kwargs))

    async def readchunk(self):
        chunk, end = await self._inner.readchunk()
        return self._seen(chunk), end

    def read_nowait(self, n=-1):
        return self._seen(self._inner.read_nowait(n))

    async def __aiter__(self):
        while True:
            line = await self.readline()
            if not line:
                return
            yield line

    async def iter_any(self):
        while True:
            chunk = await self.readany()
            if not chunk:
                return
            yield chunk

    async def iter_chunked(self, n):
        while True:
            chunk = await self.read(n)
            if not chunk:
                return
            yield chunk

    async def iter_chunks(self):
        while True:
            chunk, end = await self.readchunk()
            if not chunk and not end:
                return
            yield chunk, end

    def __del__(self):
        try:
            self._scan.finish()         # the app stopped reading early
        except Exception:
            pass


def _patch_aiohttp(aiohttp):
    real = aiohttp.ClientSession._request
    if getattr(real, "_procmon", False):
        return

    async def _request(self, method, str_or_url, **kwargs):
        try:
            provider = _raw_provider(method, str_or_url)
            name = _name() if provider else None
            refused = bool(provider) and not _is_on(name)
            if refused:
                _record(name, "blocked", provider=provider)
        except Exception:
            provider, refused = None, False
        if refused:
            raise aiohttp.ClientError("AI is turned off in procmon (%s)" % name)
        response = await real(self, method, str_or_url, **kwargs)
        if provider:
            try:
                base = {"provider": provider, "key_hint": _hint_of(kwargs.get("headers")) or _hint_of(self.headers)}
                asked = kwargs.get("json").get("model") if isinstance(kwargs.get("json"), dict) else None
                status = "ok" if response.status < 400 else "error"
                spoken = _speech(str_or_url, kwargs.get("json")) if status == "ok" else {}

                def done(fields, model):
                    _record(name, status, **dict(base, model=model or asked, **dict(fields, **spoken)))
                streamed = "text/event-stream" in response.headers.get("content-type", "")
                response.content = _AioTee(response.content, (_StreamScan if streamed else _BodyScan)(done))
            except Exception:
                pass
        return response
    _request._procmon = True
    aiohttp.ClientSession._request = _request


class _PatchHttpxOnImport(importlib.abc.MetaPathFinder):
    # Newer Anthropic SDKs send through a fork named httpx2, older ones and OpenAI's through httpx.
    # requests and aiohttp are for apps that call a provider without its SDK (Harbor).
    NAMES = {"httpx": _patch, "httpx2": _patch, "requests": _patch_requests, "aiohttp": _patch_aiohttp}

    def __init__(self):
        self.resolving = set()

    def find_spec(self, name, path=None, target=None):
        if name not in self.NAMES or name in self.resolving:
            return None
        self.resolving.add(name)
        try:
            spec = importlib.util.find_spec(name)
        finally:
            self.resolving.discard(name)
        if spec and spec.loader:
            load = spec.loader.exec_module

            def exec_module(module):
                load(module)
                try:
                    self.NAMES[name](module)
                except Exception:
                    pass
            spec.loader.exec_module = exec_module
        return spec


def _flush_at_exit():
    if _events:
        _sync(timeout=1.0)


def install(outside=None):
    global _outside
    _outside = outside
    sys.meta_path.insert(0, _PatchHttpxOnImport())
    atexit.register(_flush_at_exit)
