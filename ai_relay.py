"""Answers an app's AI call with a different provider than the one it asked (asked 12/21: "the ability to change the
model that the call is referencing in the application as well from procmon ... point it to use a different api model,
for example open ai, or even call ahia ai").

ai_shim, inside the app, sends a routed call here instead of to its provider: the app's own request body as it was
written (Anthropic Messages or OpenAI Chat Completions), plus where procmon says it should go. This module translates
it, calls the provider with procmon's own key (the apps never see the OpenAI or ahïa keys), and translates the answer
back into the shape the app's SDK expects -- streamed, if the app asked for a stream. A model change that stays with
the same provider never comes here: the shim rewrites the model and sends the call itself.

Standard library only for the HTTP calls, so a provider outage can't take a dependency down with it.
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.request
import uuid

log = logging.getLogger(__name__)

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
TIMEOUT = 900               # ahïa runs on a CPU and can take minutes on a long prompt
DEFAULT_MAX_TOKENS = 4096


class RelayError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


# ---- Anthropic Messages -> OpenAI Chat Completions ------------------------------------------------------------------

def _text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _image_part(block):
    source = block.get("source") or {}
    if source.get("type") == "base64":
        return {"type": "image_url",
                "image_url": {"url": "data:%s;base64,%s" % (source.get("media_type", "image/png"), source.get("data", ""))}}
    if source.get("type") == "url":
        return {"type": "image_url", "image_url": {"url": source.get("url", "")}}
    return None


def anthropic_to_openai(body: dict, model: str, *, completion_tokens_key="max_tokens") -> dict:
    messages = []
    system = body.get("system")
    if system:
        messages.append({"role": "system", "content": _text_of(system)})
    for message in body.get("messages") or []:
        role, content = message.get("role"), message.get("content")
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
            continue
        parts, tool_calls, tool_results = [], [], []
        for block in content or []:
            kind = block.get("type")
            if kind == "text":
                parts.append({"type": "text", "text": block.get("text", "")})
            elif kind == "image":
                part = _image_part(block)
                if part:
                    parts.append(part)
            elif kind == "document":
                source = block.get("source") or {}
                if source.get("type") == "text":
                    parts.append({"type": "text", "text": source.get("data", "")})
            elif kind == "tool_use":
                tool_calls.append({"id": block.get("id"), "type": "function",
                                   "function": {"name": block.get("name"), "arguments": json.dumps(block.get("input") or {})}})
            elif kind == "tool_result":
                result = block.get("content")
                tool_results.append({"role": "tool", "tool_call_id": block.get("tool_use_id"),
                                     "content": _text_of(result) if not isinstance(result, str) else result})
            # thinking, redacted_thinking, server tool blocks: nothing the other side can use
        messages.extend(tool_results)
        if role == "assistant":
            out = {"role": "assistant", "content": "".join(p.get("text", "") for p in parts) or None}
            if tool_calls:
                out["tool_calls"] = tool_calls
            if out["content"] is not None or tool_calls:
                messages.append(out)
        elif parts:
            only_text = all(p["type"] == "text" for p in parts)
            messages.append({"role": role, "content": "\n".join(p["text"] for p in parts) if only_text else parts})

    out = {"model": model, "messages": messages,
           completion_tokens_key: body.get("max_tokens") or DEFAULT_MAX_TOKENS}
    for key in ("temperature", "top_p"):
        if body.get(key) is not None:
            out[key] = body[key]
    if body.get("stop_sequences"):
        out["stop"] = body["stop_sequences"][:4]
    tools = [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""),
                                               "parameters": t.get("input_schema") or {"type": "object"}}}
             for t in body.get("tools") or [] if isinstance(t, dict) and t.get("input_schema") is not None]
    if tools:
        out["tools"] = tools
        choice = body.get("tool_choice") or {}
        kind = choice.get("type")
        if kind == "any":
            out["tool_choice"] = "required"
        elif kind == "tool":
            out["tool_choice"] = {"type": "function", "function": {"name": choice.get("name")}}
        elif kind == "none":
            out["tool_choice"] = "none"
    schema = ((body.get("output_config") or {}).get("format") or body.get("output_format") or {})
    if schema.get("type") == "json_schema" and schema.get("schema"):
        out["response_format"] = {"type": "json_schema",
                                  "json_schema": {"name": "output", "schema": schema["schema"]}}
    return out


_STOP_TO_ANTHROPIC = {"stop": "end_turn", "length": "max_tokens", "tool_calls": "tool_use",
                      "function_call": "tool_use", "content_filter": "refusal"}


def openai_answer_to_anthropic(data: dict, model: str) -> dict:
    choice = (data.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    content = []
    if message.get("content"):
        content.append({"type": "text", "text": message["content"]})
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        try:
            arguments = json.loads(function.get("arguments") or "{}")
        except ValueError:
            arguments = {"_raw": function.get("arguments")}
        content.append({"type": "tool_use", "id": call.get("id") or "toolu_" + uuid.uuid4().hex[:24],
                        "name": function.get("name"), "input": arguments})
    usage = data.get("usage") or {}
    stop = _STOP_TO_ANTHROPIC.get(choice.get("finish_reason"), "end_turn")
    if stop == "end_turn" and any(b["type"] == "tool_use" for b in content):
        stop = "tool_use"
    return {"id": "msg_" + uuid.uuid4().hex[:24], "type": "message", "role": "assistant", "model": model,
            "content": content or [{"type": "text", "text": ""}], "stop_reason": stop, "stop_sequence": None,
            "usage": {"input_tokens": int(usage.get("prompt_tokens") or 0),
                      "output_tokens": int(usage.get("completion_tokens") or 0),
                      "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}


# ---- OpenAI Chat Completions -> Anthropic Messages ------------------------------------------------------------------

def _anthropic_image(url):
    if url.startswith("data:") and ";base64," in url:
        head, data = url[5:].split(";base64,", 1)
        return {"type": "image", "source": {"type": "base64", "media_type": head or "image/png", "data": data}}
    return {"type": "image", "source": {"type": "url", "url": url}}


def openai_to_anthropic(body: dict, model: str) -> dict:
    system, messages = [], []

    def add(role, blocks):
        if messages and messages[-1]["role"] == role:          # Anthropic wants turns to alternate
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": role, "content": blocks})

    for message in body.get("messages") or []:
        role, content = message.get("role"), message.get("content")
        if role in ("system", "developer"):
            system.append(_text_of(content) if not isinstance(content, str) else content)
            continue
        if role == "tool":
            add("user", [{"type": "tool_result", "tool_use_id": message.get("tool_call_id"),
                          "content": content if isinstance(content, str) else _text_of(content)}])
            continue
        blocks = []
        if isinstance(content, str):
            if content:
                blocks.append({"type": "text", "text": content})
        for part in content if isinstance(content, list) else []:
            if part.get("type") == "text":
                blocks.append({"type": "text", "text": part.get("text", "")})
            elif part.get("type") == "image_url":
                blocks.append(_anthropic_image((part.get("image_url") or {}).get("url", "")))
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            try:
                arguments = json.loads(function.get("arguments") or "{}")
            except ValueError:
                arguments = {}
            blocks.append({"type": "tool_use", "id": call.get("id"), "name": function.get("name"), "input": arguments})
        if blocks:
            add("assistant" if role == "assistant" else "user", blocks)

    format_ = body.get("response_format") or {}
    if format_.get("type") == "json_schema":
        schema = (format_.get("json_schema") or {}).get("schema")
        system.append("Answer with one JSON object and nothing else" +
                      (", matching this JSON schema: " + json.dumps(schema) if schema else "."))
    elif format_.get("type") == "json_object":
        system.append("Answer with one JSON object and nothing else.")

    out = {"model": model, "messages": messages,
           "max_tokens": body.get("max_completion_tokens") or body.get("max_tokens") or DEFAULT_MAX_TOKENS}
    if system:
        out["system"] = "\n\n".join(s for s in system if s)
    for key in ("temperature", "top_p"):
        if body.get(key) is not None:
            out[key] = body[key]
    stop = body.get("stop")
    if stop:
        out["stop_sequences"] = [stop] if isinstance(stop, str) else list(stop)
    tools = [{"name": t["function"]["name"], "description": t["function"].get("description", ""),
              "input_schema": t["function"].get("parameters") or {"type": "object", "properties": {}}}
             for t in body.get("tools") or [] if t.get("type") == "function" and t.get("function")]
    if tools:
        out["tools"] = tools
        choice = body.get("tool_choice")
        if choice == "required":
            out["tool_choice"] = {"type": "any"}
        elif choice == "none":
            out["tool_choice"] = {"type": "none"}
        elif isinstance(choice, dict) and choice.get("function"):
            out["tool_choice"] = {"type": "tool", "name": choice["function"].get("name")}
    return out


_STOP_TO_OPENAI = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length", "tool_use": "tool_calls",
                   "refusal": "content_filter", "pause_turn": "stop"}


def anthropic_answer_to_openai(data: dict, model: str) -> dict:
    text, calls = [], []
    for block in data.get("content") or []:
        if block.get("type") == "text":
            text.append(block.get("text", ""))
        elif block.get("type") == "tool_use":
            calls.append({"id": block.get("id"), "type": "function",
                          "function": {"name": block.get("name"), "arguments": json.dumps(block.get("input") or {})}})
    message = {"role": "assistant", "content": "".join(text) or None}
    if calls:
        message["tool_calls"] = calls
    usage = data.get("usage") or {}
    prompt = int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_input_tokens") or 0) \
        + int(usage.get("cache_creation_input_tokens") or 0)
    completion = int(usage.get("output_tokens") or 0)
    return {"id": "chatcmpl-" + uuid.uuid4().hex[:24], "object": "chat.completion", "created": int(time.time()),
            "model": model, "choices": [{"index": 0, "message": message,
                                         "finish_reason": _STOP_TO_OPENAI.get(data.get("stop_reason"), "stop")}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}}


# ---- a finished answer, replayed as the stream the app asked for ----------------------------------------------------

def _sse(event, data):
    return ("event: %s\ndata: %s\n\n" % (event, json.dumps(data))).encode()


def anthropic_stream(message: dict):
    """The SSE events the Anthropic SDK reads, for an answer that is already complete."""
    usage = message.get("usage") or {}
    start = dict(message, content=[], stop_reason=None,
                 usage=dict(usage, output_tokens=0))
    yield _sse("message_start", {"type": "message_start", "message": start})
    for index, block in enumerate(message.get("content") or []):
        if block.get("type") == "tool_use":
            yield _sse("content_block_start", {"type": "content_block_start", "index": index,
                                               "content_block": dict(block, input={})})
            yield _sse("content_block_delta", {"type": "content_block_delta", "index": index,
                                               "delta": {"type": "input_json_delta",
                                                         "partial_json": json.dumps(block.get("input") or {})}})
        else:
            yield _sse("content_block_start", {"type": "content_block_start", "index": index,
                                               "content_block": {"type": "text", "text": ""}})
            yield _sse("content_block_delta", {"type": "content_block_delta", "index": index,
                                               "delta": {"type": "text_delta", "text": block.get("text", "")}})
        yield _sse("content_block_stop", {"type": "content_block_stop", "index": index})
    yield _sse("message_delta", {"type": "message_delta",
                                 "delta": {"stop_reason": message.get("stop_reason"), "stop_sequence": None},
                                 "usage": {"output_tokens": usage.get("output_tokens", 0),
                                           "input_tokens": usage.get("input_tokens", 0)}})
    yield _sse("message_stop", {"type": "message_stop"})


def openai_stream(completion: dict):
    base = {"id": completion["id"], "object": "chat.completion.chunk", "created": completion["created"],
            "model": completion["model"]}
    choice = completion["choices"][0]
    message = choice["message"]
    delta = {"role": "assistant", "content": message.get("content") or ""}
    if message.get("tool_calls"):
        delta["tool_calls"] = [dict(call, index=i) for i, call in enumerate(message["tool_calls"])]
    yield ("data: " + json.dumps(dict(base, choices=[{"index": 0, "delta": delta, "finish_reason": None}])) + "\n\n").encode()
    yield ("data: " + json.dumps(dict(base, choices=[{"index": 0, "delta": {},
                                                      "finish_reason": choice["finish_reason"]}])) + "\n\n").encode()
    yield ("data: " + json.dumps(dict(base, choices=[], usage=completion["usage"])) + "\n\n").encode()
    yield b"data: [DONE]\n\n"


# ---- calling the provider -------------------------------------------------------------------------------------------

def _post(url, body, headers):
    request = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers=dict({"Content-Type": "application/json", "User-Agent": "procmon"}, **headers))
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode())
            message = (detail.get("error") or {}).get("message") if isinstance(detail.get("error"), dict) \
                else detail.get("error")
        except Exception:
            message = None
        raise RelayError("%s answered %d: %s" % (url.split("/")[2], e.code, message or e.reason),
                         429 if e.code == 429 else 502)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise RelayError("couldn't reach %s: %s" % (url.split("/")[2], e))


def _ahia_target():
    from procmon import ahia_models, ahia_models_client
    with ahia_models._lock:
        key = ahia_models._key(ahia_models._load())
    if not key:
        raise RelayError("ahïa isn't linked to procmon (Scoreboard › procmon's own AI)", 503)
    return ahia_models_client.ai_url() + "/v1/chat/completions", {"Authorization": "Bearer " + key}


def call_openai_shaped(provider: str, body: dict) -> dict:
    if provider == "openai":
        key = os.environ.get("OPENAI_API_KEY")
        if not key:
            raise RelayError("procmon has no OPENAI_API_KEY in its .env", 503)
        return _post(OPENAI_URL, dict(body, stream=False), {"Authorization": "Bearer " + key})
    if provider == "ahia":
        url, headers = _ahia_target()
        return _post(url, dict(body, stream=False), headers)
    raise RelayError("unknown provider %s" % provider, 400)


def call_anthropic(body: dict) -> dict:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise RelayError("procmon has no ANTHROPIC_API_KEY in its .env", 503)
    return _post(ANTHROPIC_URL, dict(body, stream=False), {"x-api-key": key, "anthropic-version": "2023-06-01"})


def relay(source: str, body: dict, provider: str, model: str):
    """(answer in the source's shape, streamed?) -- source is the shape the app spoke: 'anthropic' or 'openai'."""
    stream = bool(body.get("stream"))
    if source == "anthropic":
        if provider == "anthropic":
            answer = call_anthropic(dict(body, model=model))
            answer["model"] = model
        else:
            key = "max_completion_tokens" if provider == "openai" else "max_tokens"
            data = call_openai_shaped(provider, anthropic_to_openai(body, model, completion_tokens_key=key))
            answer = openai_answer_to_anthropic(data, model)
        return (anthropic_stream(answer) if stream else answer), stream
    if source == "openai":
        if provider == "anthropic":
            answer = anthropic_answer_to_openai(call_anthropic(openai_to_anthropic(body, model)), model)
        else:
            plain = {k: v for k, v in body.items() if k not in ("stream", "stream_options")}
            if provider == "ahia" and "max_completion_tokens" in plain:
                plain["max_tokens"] = plain.pop("max_completion_tokens")
            data = call_openai_shaped(provider, dict(plain, model=model))
            answer = anthropic_answer_to_openai(openai_answer_to_anthropic(data, model), model) \
                if not data.get("choices") else dict(data, model=model)
            answer.setdefault("id", "chatcmpl-" + uuid.uuid4().hex[:24])
            answer.setdefault("created", int(time.time()))
            answer.setdefault("usage", {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})
        return (openai_stream(answer) if stream else answer), stream
    raise RelayError("procmon can only switch Anthropic Messages and OpenAI Chat Completions calls", 400)


def error_body(source: str, message: str) -> dict:
    if source == "openai":
        return {"error": {"message": "procmon: " + message, "type": "api_error"}}
    return {"type": "error", "error": {"type": "api_error", "message": "procmon: " + message}}
