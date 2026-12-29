"""The same call on ahïa (ai_mirror.py, shim v4): runs the shim against the real Anthropic SDK with fake responses and
a stub procmon, then the queue with a fake ahïa. Nothing is sent or billed.
    cd procmon && PYTHONPATH=ai_shim:.. PROCMON_AI_PROJECT=mirror-check PROCMON_AI_PROCESS=check PROCMON_AI_TOKEN=t \
        PROCMON_AI_URL=http://127.0.0.1:18698 <venv>/bin/python tests/ai_mirror_check.py
Needs httpx and anthropic in that venv."""
import http.server
import io
import json
import os
import pathlib
import tempfile
import threading
import time
import urllib.error

received, policy = [], {"managed": True, "enabled": True, "disabled": [], "mirror": True}


class Stub(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        received.extend(body["events"])
        answer = json.dumps(policy).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    def log_message(self, *args):
        pass


server = http.server.ThreadingHTTPServer(("127.0.0.1", 18698), Stub)
threading.Thread(target=server.serve_forever, daemon=True).start()

import procmon_ai_shim as shim  # noqa: E402
import anthropic  # noqa: E402
import anthropic._base_client  # noqa: E402
from procmon import ai_mirror  # noqa: E402

httpx = getattr(anthropic._base_client, "httpx2", None) or anthropic._base_client.httpx
BODY = {"id": "m", "type": "message", "role": "assistant", "model": "claude-opus-5-5", "stop_reason": "end_turn",
        "stop_sequence": None, "content": [{"type": "text", "text": "A calm day."}],
        "usage": {"input_tokens": 100, "output_tokens": 5}}
TOOL = dict(BODY, stop_reason="tool_use", content=[{"type": "tool_use", "id": "t", "name": "report",
                                                    "input": {"mood": "calm", "score": 3}}])
SSE = "".join("event: %s\ndata: %s\n\n" % (n, json.dumps(d)) for n, d in [
    ("message_start", {"type": "message_start", "message": dict(BODY, content=[], stop_reason=None,
                                                                usage={"input_tokens": 7, "output_tokens": 1})}),
    ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Up "}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "2%"}}),
    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}}),
    ("message_stop", {"type": "message_stop"})]).encode()


def handler(request):
    body = json.loads(request.content)
    if body.get("stream"):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=httpx.ByteStream(SSE))
    return httpx.Response(200, json=TOOL if body.get("tools") else BODY)


client = anthropic.Anthropic(api_key="k", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
ARGS = dict(model="claude-opus-5-5", max_tokens=50, system="You review trading days.",
            messages=[{"role": "user", "content": "P&L +12"}])


def last(n):
    deadline = time.time() + 25
    while len(received) < n and time.time() < deadline:
        time.sleep(0.2)
    assert len(received) >= n, received
    return received[n - 1]


shim._sync()
with shim.category("day_review"):
    assert client.messages.create(**ARGS).content[0].text == "A calm day."
m = last(1)["mirror"]
assert m["answer"] == "A calm day." and m["request"]["system"] == "You review trading days." and m["model"]
print("ok  plain call: request and Claude's answer handed over")

with shim.category("stream"), client.messages.stream(**ARGS) as s:
    assert "".join(s.text_stream) == "Up 2%"
assert last(2)["mirror"]["answer"] == "Up 2%" and last(2)["output_tokens"] == 3
print("ok  stream: the app gets its text, the copy gets the whole answer")

tool = {"name": "report", "description": "r", "input_schema": {"type": "object", "properties": {
    "mood": {"type": "string"}, "score": {"type": "integer"}}, "required": ["mood"]}}
with shim.category("form"):
    client.messages.create(**ARGS, tools=[tool], tool_choice={"type": "tool", "name": "report"})
assert last(3)["mirror"]["answer"] == {"mood": "calm", "score": 3}
print("ok  forced tool: the tool's input is the answer")

policy["mirror"] = False
shim._sync()
client.messages.create(**ARGS)
assert "mirror" not in last(4)
print("ok  procmon says no: nothing extra handed over")

# ---- requests ahïa can and can't answer the same way ----
t = ai_mirror.to_task(received[0]["mirror"]["request"], "A calm day.")
assert t["body"] == {"task": "You review trading days.", "input": "P&L +12", "model": "default"}
t = ai_mirror.to_task(received[2]["mirror"]["request"], {"mood": "calm"})
assert t["body"]["schema"]["required"] == ["mood"] and json.loads(t["answer"]) == {"mood": "calm"}
convo = dict(ARGS, system=[{"type": "text", "text": "Be brief."}],
             messages=[{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"},
                       {"role": "user", "content": [{"type": "text", "text": "c"}]}])
t = ai_mirror.to_task(convo, "d")
assert t["body"]["task"] == "Be brief." and [x["content"] for x in t["body"]["input"]["conversation"]] == ["a", "b", "c"]
photo = dict(ARGS, messages=[{"role": "user", "content": [{"type": "image", "source": {}}, {"type": "text", "text": "?"}]}])
search = dict(ARGS, tools=[{"type": "web_search_20260209", "name": "web_search"}])
loop = dict(ARGS, tools=[tool, dict(tool, name="other")])
long = dict(ARGS, messages=[{"role": "user", "content": "x" * 60_000}])
for bad in (photo, search, loop, long):
    assert ai_mirror.to_task(bad, "answer") is None
assert ai_mirror.to_task(ARGS, "  ") is None
print("ok  photos, web search, tool loops, too long, empty answers: left out")

# ---- the queue: skip list, sending, cap, ahïa refusing or away ----
tmp = pathlib.Path(tempfile.mkdtemp())
ai_mirror.QUEUE, ai_mirror.CONFIG = tmp / "q", tmp / "ai_mirror.json"
ai_mirror._ahia_key = lambda: "key"
ai_mirror._ensure_thread = lambda: None
assert not ai_mirror.wanted("practiceos") and not ai_mirror.wanted("coffee-chats") and ai_mirror.wanted("pomtrader")
assert ai_mirror.take("pomtrader", "day_review", received[0]["mirror"])
assert not ai_mirror.take("practiceos", "note", received[0]["mirror"])
assert not ai_mirror.take("pomtrader", "x", {"request": photo, "answer": "a"})
sent = []
assert ai_mirror.send_waiting(lambda body, key: sent.append(body)) == 1
b = sent[0]
assert b["label"] == "pomtrader · day_review" and b["mirror"]["answer"] == "A calm day." and b["mirror"]["app"] == "pomtrader"
assert "A calm day." not in b["task"] + json.dumps(b["input"])
print("ok  queued and sent with Claude's answer kept apart from the prompt")


def away(body, key):
    raise urllib.error.URLError("down")


ai_mirror.take("pomtrader", "day_review", received[0]["mirror"])
assert ai_mirror.send_waiting(away) == 0 and len(list(ai_mirror.QUEUE.glob("1*.json"))) == 1    # kept for later


def cloudflare(body, key):
    raise urllib.error.HTTPError("u", 403, "Forbidden", {}, io.BytesIO(b"error code: 1010\n"))


assert ai_mirror.send_waiting(cloudflare) == 0 and len(list(ai_mirror.QUEUE.glob("1*.json"))) == 1  # not ahïa's: kept


def refuse(body, key):
    raise urllib.error.HTTPError("u", 400, "bad", {}, io.BytesIO(b'{"error": "too long"}'))


assert ai_mirror.send_waiting(refuse) == 0 and not list(ai_mirror.QUEUE.glob("1*.json"))         # dropped
ai_mirror.CONFIG.write_text(json.dumps({"day_cap": 1}))
ai_mirror.take("pomtrader", "day_review", received[0]["mirror"])
assert ai_mirror.send_waiting(lambda b, k: sent.append(b)) == 0 and len(sent) == 1                # cap reached
ai_mirror.CONFIG.write_text(json.dumps({"on": False}))
assert not ai_mirror.wanted("pomtrader")
print("ok  ahïa away or Cloudflare: kept; ahïa refuses: dropped; day cap; turned off")
print("ALL PASSED")
pathlib.Path(shim._cache_path()).unlink(missing_ok=True)
