"""Model switching end to end, with nothing sent or billed: the real Anthropic / OpenAI SDKs inside one process with
the shim installed, procmon's real Flask app (relay + translation) on a spare port, ai_usage.sync and the providers'
HTTP calls stubbed.

    cd ~/Development && set -a && . procmon/.env && set +a && /opt/homebrew/bin/python3.11 -m procmon.tests.ai_routes_check

Also checks the trading guard and the breakdown query against the real database (read only).
"""
import json
import os
import sys
import threading
import time
import uuid

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = 18702
PROJECT = str(uuid.uuid4())

from procmon import ai_env  # noqa: E402

os.environ.update(PROCMON_AI_PROJECT=PROJECT, PROCMON_AI_PROCESS="check", PROCMON_AI_URL="http://127.0.0.1:%d" % PORT,
                  PROCMON_AI_TOKEN=ai_env.client_token(), ANTHROPIC_API_KEY="sk-test", OPENAI_API_KEY="sk-test")
os.environ["HOME_CACHE_SKIP"] = "1"
sys.path.insert(0, os.path.join(HERE, "ai_shim"))
import procmon_ai_shim as shim  # noqa: E402

shim._cache_path = lambda: "/dev/null/none"       # never touch the real lever cache
shim.install()

from procmon import ai_relay, ai_routes, ai_usage  # noqa: E402
from procmon.app import app  # noqa: E402

failures = []


def check(label, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + label + (("  -- " + str(detail)) if not ok and detail else ""))
    if not ok:
        failures.append(label)


# ---- stubs ----------------------------------------------------------------------------------------------------------
events, routes = [], {}


def fake_sync(body):
    events.extend(body.get("events") or [])
    return {"managed": True, "enabled": True, "disabled": [], "routes": routes}


ai_usage.sync = fake_sync
sent = []


def fake_post(url, body, headers):
    sent.append((url, body, headers))
    if "anthropic" in url:
        content = [{"type": "text", "text": "claude says hi"}]
        if body.get("tools"):
            content.append({"type": "tool_use", "id": "toolu_1", "name": body["tools"][0]["name"], "input": {"x": 1}})
        return {"id": "msg_x", "type": "message", "role": "assistant", "model": body["model"], "content": content,
                "stop_reason": "tool_use" if body.get("tools") else "end_turn",
                "usage": {"input_tokens": 11, "output_tokens": 7}}
    message = {"role": "assistant", "content": "other says hi"}
    finish = "stop"
    if body.get("tools"):
        message["tool_calls"] = [{"id": "call_1", "type": "function",
                                  "function": {"name": body["tools"][0]["function"]["name"], "arguments": '{"x": 2}'}}]
        finish = "tool_calls"
    return {"id": "chatcmpl-x", "object": "chat.completion", "created": 1, "model": body["model"],
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 21, "completion_tokens": 5, "total_tokens": 26}}


ai_relay._post = fake_post
ai_relay._ahia_target = lambda: ("https://ai.example/v1/chat/completions", {"Authorization": "Bearer ahk_test"})

from werkzeug.serving import make_server  # noqa: E402

server = make_server("127.0.0.1", PORT, app, threaded=True)
threading.Thread(target=server.serve_forever, daemon=True).start()

import anthropic  # noqa: E402
import anthropic._base_client  # noqa: E402

httpx = getattr(anthropic._base_client, "httpx2", None) or anthropic._base_client.httpx
direct = []


def provider_stub(request):
    """Calls that still go to the provider (unswitched, or a same-provider model swap) land here."""
    body = json.loads(request.content)
    direct.append((str(request.url), body))
    if request.url.path.endswith("/chat/completions"):
        return httpx.Response(200, json={"id": "c", "object": "chat.completion", "created": 1, "model": body["model"],
                                         "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                                                      "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}})
    return httpx.Response(200, json={"id": "m", "type": "message", "role": "assistant", "model": body["model"],
                                     "content": [{"type": "text", "text": "direct"}], "stop_reason": "end_turn",
                                     "usage": {"input_tokens": 3, "output_tokens": 2}})


class Transport(httpx.BaseTransport):
    """Provider hosts are stubbed; procmon (the relay) is real."""
    def __init__(self):
        self.real = httpx.HTTPTransport()

    def handle_request(self, request):
        if request.url.host == "127.0.0.1":
            return self.real.handle_request(request)
        return provider_stub(request)


claude = anthropic.Anthropic(api_key="sk-ant-api03-TESTKEYxxxxxxxxxxxxxxxxxxxxxxxxxabcd", http_client=httpx.Client(transport=Transport()), max_retries=0)


def settle(n):
    deadline = time.time() + 20
    while time.time() < deadline and len(events) < n:
        shim._wake.set()
        time.sleep(0.3)
    return events[n - 1] if len(events) >= n else {}


def use(category):
    return shim.category(category)


# 1. no route: goes direct, untouched
with use("plain"):
    r = claude.messages.create(model="claude-sonnet-5", max_tokens=50, messages=[{"role": "user", "content": "hi"}])
e = settle(1)
check("no route: call goes to Anthropic as written", direct[-1][1]["model"] == "claude-sonnet-5" and r.content[0].text == "direct")
check("key hint recorded, redacted like the Console", e.get("key_hint") is None or "..." in e["key_hint"], e)
check("no route: latency recorded, nothing marked switched", "latency_ms" in e and not e.get("routed_from"), e)

# 2. same-provider swap
routes.update({"cheap": {"provider": "anthropic", "model": "claude-haiku-5-5"}})
shim._sync()
with use("cheap"):
    r = claude.messages.create(model="claude-opus-5-5", max_tokens=50, messages=[{"role": "user", "content": "hi"}])
e = settle(2)
check("Claude -> Claude: model rewritten, still direct", direct[-1][1]["model"] == "claude-haiku-5-5", direct[-1][1])
check("Claude -> Claude: recorded as haiku, from opus", e.get("model") == "claude-haiku-5-5"
      and e.get("routed_from") == "claude-opus-5-5", e)

# 3. Anthropic SDK -> OpenAI, with a system prompt, tools and an image
routes.update({"gpt": {"provider": "openai", "model": "gpt-test"}})
shim._sync()
n_direct = len(direct)
with use("gpt"):
    r = claude.messages.create(
        model="claude-sonnet-5", max_tokens=99, system="be brief",
        tools=[{"name": "lookup", "description": "d", "input_schema": {"type": "object", "properties": {"x": {"type": "integer"}}}}],
        messages=[{"role": "user", "content": [{"type": "text", "text": "what is this"},
                                               {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAA"}}]}])
e = settle(3)
url, body, headers = sent[-1]
check("Claude -> OpenAI: nothing went to Anthropic", len(direct) == n_direct)
check("Claude -> OpenAI: OpenAI URL with procmon's key", url == ai_relay.OPENAI_URL and headers["Authorization"] == "Bearer sk-test")
check("Claude -> OpenAI: system, image, tools, max_completion_tokens translated",
      body["messages"][0] == {"role": "system", "content": "be brief"}
      and body["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
      and body["tools"][0]["function"]["name"] == "lookup" and body["max_completion_tokens"] == 99, body)
check("Claude -> OpenAI: SDK gets text + tool_use back", r.content[0].text == "other says hi"
      and r.content[1].type == "tool_use" and r.content[1].input == {"x": 2} and r.stop_reason == "tool_use", r)
check("Claude -> OpenAI: billed to procmon's own key", e.get("key_hint") == "procmon:openai", e)
check("Claude -> OpenAI: recorded under openai/gpt-test with tokens", e.get("provider") == "openai"
      and e.get("model") == "gpt-test" and e.get("input_tokens") == 21 and e.get("routed_from") == "claude-sonnet-5", e)

# 4. streamed Anthropic call -> ahïa
routes.update({"local": {"provider": "ahia", "model": "local/qwen3:4b-instruct"}})
shim._sync()
with use("local"):
    with claude.messages.stream(model="claude-haiku-5-5", max_tokens=40,
                                messages=[{"role": "user", "content": "hello"}]) as stream:
        text = "".join(stream.text_stream)
        final = stream.get_final_message()
e = settle(4)
url, body, headers = sent[-1]
check("stream -> ahïa: ahïa's URL and key, max_tokens kept", url.startswith("https://ai.example")
      and body["max_tokens"] == 40 and body.get("stream") is False, body)
check("stream -> ahïa: SDK streams the answer", text == "other says hi" and final.usage.output_tokens == 5, (text, final))
check("stream -> ahïa: recorded as ahia with tokens", e.get("provider") == "ahia" and e.get("output_tokens") == 5, e)

# 5. project-wide route, a use without its own
routes.clear()
routes.update({"": {"provider": "anthropic", "model": "claude-sonnet-5-5"}})
shim._sync()
with use("anything"):
    claude.messages.create(model="claude-opus-4-8", max_tokens=5, messages=[{"role": "user", "content": "x"}])
settle(5)
check("whole-app route applies to every use", direct[-1][1]["model"] == "claude-sonnet-5-5", direct[-1][1])

# 6. OpenAI SDK -> Claude, and OpenAI -> ahïa streamed
try:
    import openai
except ImportError:
    openai = None
if openai:
    import openai._base_client as ob
    ohttpx = getattr(ob, "httpx2", None) or ob.httpx

    class OTransport(ohttpx.BaseTransport):
        def __init__(self):
            self.real = ohttpx.HTTPTransport()

        def handle_request(self, request):
            return self.real.handle_request(request) if request.url.host == "127.0.0.1" else provider_stub(request)

    gpt = openai.OpenAI(api_key="sk-test", http_client=ohttpx.Client(transport=OTransport()), max_retries=0)
    routes.clear()
    routes.update({"to_claude": {"provider": "anthropic", "model": "claude-haiku-5-5"},
                   "to_ahia": {"provider": "ahia", "model": "local/qwen3:1.7b"}})
    shim._sync()
    with use("to_claude"):
        r = gpt.chat.completions.create(
            model="gpt-4o", max_completion_tokens=30,
            messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
            tools=[{"type": "function", "function": {"name": "f", "parameters": {"type": "object", "properties": {}}}}],
            response_format={"type": "json_object"})
    e = settle(6)
    url, body, headers = sent[-1]
    check("OpenAI -> Claude: Anthropic URL, system + JSON instruction, tools", url == ai_relay.ANTHROPIC_URL
          and body["system"].startswith("sys") and "JSON" in body["system"] and body["tools"][0]["name"] == "f"
          and body["max_tokens"] == 30 and headers["x-api-key"] == "sk-test", body)
    check("OpenAI -> Claude: SDK gets content + tool_calls", r.choices[0].message.content == "claude says hi"
          and r.choices[0].message.tool_calls[0].function.name == "f" and r.choices[0].finish_reason == "tool_calls", r)
    check("OpenAI -> Claude: recorded", e.get("provider") == "anthropic" and e.get("model") == "claude-haiku-5-5"
          and e.get("routed_from") == "gpt-4o", e)
    with use("to_ahia"):
        chunks = list(gpt.chat.completions.create(model="gpt-4o", stream=True, stream_options={"include_usage": True},
                                                  messages=[{"role": "user", "content": "hi"}]))
    e = settle(7)
    text = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
    check("OpenAI stream -> ahïa: streamed text + usage", text == "other says hi" and chunks[-1].usage.completion_tokens == 5, chunks)
    check("OpenAI stream -> ahïa: recorded", e.get("provider") == "ahia" and e.get("output_tokens") == 5, e)
else:
    print("SKIP OpenAI SDK cases (no openai in this python)")

# 7. relay refuses without the token and for a provider error says so
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402

req = urllib.request.Request("http://127.0.0.1:%d/api/ai/relay" % PORT, data=b"{}", method="POST",
                             headers={"Content-Type": "application/json"})
try:
    urllib.request.urlopen(req, timeout=5)
    check("relay without token refused", False)
except urllib.error.HTTPError as err:
    check("relay without token refused", err.code == 401)


def failing(url, body, headers):
    raise ai_relay.RelayError("api.openai.com answered 500: boom")


ai_relay._post = failing
routes.clear()
routes.update({"gpt": {"provider": "openai", "model": "gpt-test"}})
shim._sync()
try:
    with use("gpt"):
        claude.messages.create(model="claude-sonnet-5", max_tokens=5, messages=[{"role": "user", "content": "x"}])
    check("provider failure raises in the app", False)
except anthropic.APIStatusError as err:
    check("provider failure raises in the app, with procmon's reason", "boom" in str(err) and err.status_code == 502, err)

# 8. the guard
check("guard: pomtrader trading agent stays on Claude", bool(ai_routes.claude_only("pomtrader", "pm_decision")))
check("guard: pomtrader whole app stays on Claude", bool(ai_routes.claude_only("pomtrader", "")))
check("guard: pomtrader unknown use stays on Claude", bool(ai_routes.claude_only("pomtrader", "not_a_job")))
check("guard: pomtrader morning_macro may switch", ai_routes.claude_only("pomtrader", "morning_macro") is None)
check("guard: prediction_mm stays on Claude", bool(ai_routes.claude_only("prediction_mm", "news.sentiment")))
check("guard: forall may switch", ai_routes.claude_only("forall", "screenshot") is None)
jobs = ai_routes.pomtrader_jobs()
check("pomtrader's job list read (labels + trading)", len(jobs) > 20 and jobs["pm_decision"]["trading"]
      and jobs["morning_macro"]["what"], len(jobs))

# 9. the breakdown against the real database
data = ai_routes.breakdown("30d")
check("breakdown has uses with models and processes", data["uses"] and data["uses"][0]["models"]
      and data["total"]["calls"] > 0, data["total"])
pm = [u for u in data["uses"] if u["project"] == "pomtrader" and u["category"] == "pm_decision"]
check("pomtrader's uses are documented from its job list", not pm or (pm[0]["label"] and pm[0]["claude_only"]))

server.shutdown()
print("\n%d failed" % len(failures) if failures else "\nall passed")
sys.exit(1 if failures else 0)
