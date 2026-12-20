"""OpenAI Responses API: POST /v1/responses.

The Responses format is OpenAI's newer request shape (what Codex and the
OpenAI SDKs speak by default): a flat `input` instead of `messages[]`, an
`instructions` field for the system prompt, typed output *items*, and SSE
events named `response.*`. This module converts both directions and reuses
the existing Chat pipeline in between, so pooling, affinity, fallback and
error handling are the ZCode path's, not a second copy.

Scope (the same Polygate draws): no `previous_response_id` — every request
carries its own history, which is also how Codex uses it.
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

from .deps import client_key, get_state
from .api_openai import _kilo_fallback
from .service import NoAccountsAvailable, UpstreamFailure, aggregate_openai_stream
from .translate_anthropic import extract_stream_error, stream_had_content
from .upstream import openai_error

router = APIRouter(tags=["responses"])

SSE_HEADERS = {
    "cache-control": "no-cache",
    "connection": "keep-alive",
    "x-accel-buffering": "no",
}

# input item types we can carry; anything else is refused up front rather
# than silently dropped (a dropped tool output corrupts the conversation)
_SUPPORTED_INPUT = {"message", "function_call_output", "function_call"}


def _err(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status,
                        content={"error": {"message": message, "type": "invalid_request_error",
                                           "param": None, "code": code}})


# --------------------------------------------------------------------------- #
# request: Responses -> Chat
# --------------------------------------------------------------------------- #

def _content_to_chat(content: Any) -> list[dict]:
    """Responses content (string or [{type,input_text|input_image|output_text}])
    -> Chat content parts."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    out = []
    for part in content or []:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind in ("input_text", "output_text", "text", "summary_text"):
            out.append({"type": "text", "text": str(part.get("text", ""))})
        elif kind == "input_image":
            url = part.get("image_url")
            if isinstance(url, dict):
                url = url.get("url")
            if url:
                out.append({"type": "image_url", "image_url": {"url": url}})
        elif kind == "refusal":
            out.append({"type": "refusal", "refusal": str(part.get("refusal", ""))})
    return out


def request_to_chat(body: dict[str, Any]) -> dict[str, Any]:
    """Responses request -> Chat Completions request. Raises ValueError on an
    input item this gateway cannot carry."""
    messages: list[dict] = []
    if body.get("instructions"):
        messages.append({"role": "system", "content": body["instructions"]})
    raw_input = body.get("input")
    if isinstance(raw_input, str):
        raw_input = [{"type": "message", "role": "user", "content": raw_input}]
    if not isinstance(raw_input, list) or not raw_input:
        raise ValueError("'input' must be a string or a non-empty list of items")
    for item in raw_input:
        if not isinstance(item, dict):
            raise ValueError("each input item must be an object")
        kind = item.get("type", "message")
        if kind not in _SUPPORTED_INPUT:
            raise ValueError(f"unsupported input item type: {kind}")
        if kind == "message":
            role = item.get("role") or "user"
            if role not in ("system", "user", "assistant", "developer"):
                raise ValueError(f"unsupported role: {role}")
            if role == "developer":
                role = "system"
            content = _content_to_chat(item.get("content"))
            if content:
                messages.append({"role": role, "content": content})
        elif kind == "function_call":
            messages.append({"role": "assistant", "content": None,
                             "tool_calls": [{"id": item.get("call_id") or item.get("id") or "",
                                             "type": "function",
                                             "function": {"name": item.get("name", ""),
                                                          "arguments": item.get("arguments") or "{}"}}]})
        elif kind == "function_call_output":
            out = item.get("output")
            messages.append({"role": "tool",
                             "tool_call_id": item.get("call_id", ""),
                             "content": out if isinstance(out, str) else json.dumps(out)})
    if not messages:
        raise ValueError("'input' carried no message")

    chat: dict[str, Any] = {
        "model": body.get("model"),
        "messages": messages,
        "stream": bool(body.get("stream", False)),
    }
    if body.get("max_output_tokens") is not None:
        chat["max_tokens"] = body["max_output_tokens"]
    for src, dst in (("temperature", "temperature"), ("top_p", "top_p"),
                     ("reasoning", None), ("tools", "tools"), ("tool_choice", "tool_choice"),
                     ("metadata", None), ("parallel_tool_calls", "parallel_tool_calls")):
        if src in body and dst:
            chat[dst] = body[src]
    # reasoning: {effort: low|medium|high} -> the gateway's effort vocabulary
    reasoning = body.get("reasoning")
    if isinstance(reasoning, dict) and reasoning.get("effort"):
        chat["reasoning_effort"] = reasoning["effort"]
    if isinstance(body.get("tools"), list):
        # Responses tools are flat ({type,name,description,parameters});
        # Chat nests them under "function"
        tools = []
        for t in body["tools"]:
            if not isinstance(t, dict):
                continue
            if t.get("type") == "function":
                tools.append({"type": "function", "function": {
                    "name": t.get("name"), "description": t.get("description"),
                    "parameters": t.get("parameters") or {"type": "object", "properties": {}}}})
        if tools:
            chat["tools"] = tools
        else:
            chat.pop("tools", None)
    tc = body.get("tool_choice")
    if isinstance(tc, str):                     # "auto" | "none" | "required"
        chat["tool_choice"] = tc
    elif isinstance(tc, dict) and tc.get("name"):
        chat["tool_choice"] = {"type": "function", "function": {"name": tc["name"]}}
    chat["_affinity_scope"] = body.get("metadata", {}).get("affinity_scope", "") \
        if isinstance(body.get("metadata"), dict) else ""
    return chat


# --------------------------------------------------------------------------- #
# response: Chat -> Responses
# --------------------------------------------------------------------------- #

def _output_items(message: dict, item_ids: dict[str, str]) -> tuple[list[dict], list[str]]:
    """Assistant message -> (output items, output text pieces)."""
    items: list[dict] = []
    texts: list[str] = []
    content = message.get("content")
    if content:
        items.append({"type": "message", "id": item_ids["msg"], "role": "assistant",
                      "status": "completed", "content": [
                          {"type": "output_text", "text": content, "annotations": []}]})
        texts.append(content)
    for call in message.get("tool_calls") or []:
        fn = call.get("function") or {}
        try:
            arguments = fn.get("arguments") or "{}"
            json.loads(arguments)                 # must be a JSON object string
        except ValueError:
            arguments = json.dumps({"input": arguments})
        items.append({"type": "function_call",
                      "id": item_ids.setdefault("fc_" + (call.get("id") or ""), "fc_" + uuid.uuid4().hex[:24]),
                      "call_id": call.get("id") or ("call_" + uuid.uuid4().hex[:16]),
                      "name": fn.get("name", ""), "arguments": arguments,
                      "status": "completed"})
    return items, texts


_STOP_MAP = {"stop": "completed", "length": "incomplete", "tool_calls": "tool_calls",
             "content_filter": "content_filter"}


def _response_shell(resp_id: str, model: str) -> dict:
    now = int(time.time())
    return {"id": resp_id, "object": "response", "created_at": now,
            "status": "in_progress", "model": model, "output": [],
            "error": None, "incomplete_details": None, "usage": None,
            "instructions": None, "metadata": {}, "parallel_tool_calls": True,
            "temperature": None, "top_p": None, "tools": [], "tool_choice": "auto"}


def chat_to_response(completion: dict, model: str, resp_id: str | None = None) -> dict:
    """Chat completion (non-stream) -> a Responses object."""
    resp_id = resp_id or "resp_" + uuid.uuid4().hex[:24]
    out = _response_shell(resp_id, model)
    choice = (completion.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    items, _ = _output_items(message, {"msg": "msg_" + uuid.uuid4().hex[:24]})
    out["output"] = items
    finish = choice.get("finish_reason")
    out["status"] = _STOP_MAP.get(finish, "completed") if finish != "tool_calls" else "completed"
    if finish == "length":
        out["incomplete_details"] = {"reason": "max_output_tokens"}
    usage = completion.get("usage") or {}
    if usage:
        out["usage"] = {"input_tokens": usage.get("prompt_tokens", 0),
                        "output_tokens": usage.get("completion_tokens", 0),
                        "total_tokens": usage.get("total_tokens", 0)}
    return out


def _sse(event: str, data: dict) -> bytes:
    return (f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n").encode("utf-8")


def stream_chat_to_responses(text: str, model: str, resp_id: str) -> Any:
    """Relay an aggregated Chat SSE body as Responses events. The Chat stream
    is consumed to completion first (it is already buffered by the service
    layer for aggregation), then re-emitted in the Responses event order."""
    completion = aggregate_openai_stream(text, model, "chatcmpl-" + uuid.uuid4().hex[:24])
    final = chat_to_response(completion, model, resp_id)
    msg_item = next((i for i in final["output"] if i["type"] == "message"), None)
    text_out = (msg_item["content"][0]["text"] if msg_item else "")

    def frames():
        # one counter for the whole stream: every event carries its number
        seq = 0

        def ev(kind, **fields):
            nonlocal seq
            frame = {"type": kind, "sequence_number": seq, **fields}
            seq += 1
            return _sse(kind, frame)

        created = dict(final, status="in_progress", output=[], usage=None)
        yield ev("response.created", response=created)
        yield ev("response.in_progress", response=created)
        if msg_item:
            item = dict(msg_item, content=[])
            yield ev("response.output_item.added", output_index=0, item=item)
            yield ev("response.content_part.added", item_id=item["id"], output_index=0, content_index=0,
                     part={"type": "output_text", "text": "", "annotations": []})
            if text_out:
                yield ev("response.output_text.delta", item_id=item["id"], output_index=0,
                         content_index=0, delta=text_out)
            yield ev("response.output_text.done", item_id=item["id"], output_index=0,
                     content_index=0, text=text_out)
            yield ev("response.content_part.done", item_id=item["id"], output_index=0, content_index=0,
                     part={"type": "output_text", "text": text_out, "annotations": []})
            yield ev("response.output_item.done", output_index=0, item=msg_item)
        for n, item in enumerate(final["output"]):
            if item["type"] != "function_call":
                continue
            yield ev("response.output_item.added", output_index=n, item=item)
            yield ev("response.function_call_arguments.delta", item_id=item["id"], output_index=n,
                     delta=item["arguments"])
            yield ev("response.function_call_arguments.done", item_id=item["id"], output_index=n,
                     arguments=item["arguments"])
            yield ev("response.output_item.done", output_index=n, item=item)
        yield ev("response.completed", response=final)
    return frames()


# --------------------------------------------------------------------------- #
# route
# --------------------------------------------------------------------------- #

@router.post("/v1/responses")
async def create_response(
    request: Request,
    body: dict[str, Any] = Body(...),
    key: str = Depends(client_key),
):
    state = get_state(request)
    if body.get("previous_response_id"):
        return _err(400, "previous_response_id_unsupported",
                    "this gateway is stateless: send the full conversation in 'input' each time")
    try:
        chat = request_to_chat(body)
    except ValueError as exc:
        return _err(400, "invalid_request_error", str(exc))
    upstream_model = state.registry.route(chat.get("model"), "openai")
    chat["model"] = upstream_model
    resp_id = "resp_" + uuid.uuid4().hex[:24]
    wants_stream = chat.get("stream", False)

    try:
        if wants_stream:
            handle = await state.service.open_stream(
                chat, model=upstream_model, variant=state.registry.variant_for(upstream_model),
                dialect="openai", client_key=key, is_disconnected=request.is_disconnected)
            agg = state.service.stream_from(handle, model=upstream_model, dialect="openai",
                                            client_key=key, anthropic=False)

            async def relay():
                # the Chat stream is aggregated, then re-emitted as Responses
                # events: the event order must be exact, which is simpler to
                # guarantee over a complete answer than over live deltas
                chunks = []
                async for chunk in agg:
                    chunks.append(chunk)
                text = b"".join(c if isinstance(c, bytes) else str(c).encode() for c in chunks).decode("utf-8", "replace")
                stream_err = extract_stream_error(text)
                if stream_err and not stream_had_content(text):
                    err = openai_error(502, stream_err["code"], stream_err["message"])
                    yield _sse("error", {"type": "error", "code": stream_err["code"],
                                         "message": stream_err["message"], "param": None,
                                         "sequence_number": 0})
                    return
                for frame in stream_chat_to_responses(text, upstream_model, resp_id):
                    yield frame
            return StreamingResponse(relay(), media_type="text/event-stream", headers=SSE_HEADERS,
                                     background=BackgroundTask(state.service._close, handle))

        result = await state.service.complete(
            chat, model=upstream_model, variant=state.registry.variant_for(upstream_model),
            dialect="openai", client_key=key, is_disconnected=request.is_disconnected)
        text = result.raw.decode("utf-8", "replace")
        stream_err = extract_stream_error(text)
        if stream_err and not stream_had_content(text):
            return JSONResponse(status_code=502, content=openai_error(
                502, stream_err["code"], stream_err["message"]))
        completion = aggregate_openai_stream(text, upstream_model, "chatcmpl-" + uuid.uuid4().hex[:24])
        return JSONResponse(chat_to_response(completion, upstream_model, resp_id))

    except NoAccountsAvailable:
        fell = await _kilo_fallback(state, {**chat, "stream": False}, body.get("model"))
        if fell is not None:
            return _as_response(fell, resp_id, wants_stream)
        return _err(503, "no_accounts_available", "no usable Zcode account in the pool")
    except UpstreamFailure as exc:
        fell = await _kilo_fallback(state, {**chat, "stream": False}, body.get("model"))
        if fell is not None:
            return _as_response(fell, resp_id, wants_stream)
        return JSONResponse(status_code=exc.status, content=openai_error(exc.status, exc.code, exc.message, exc.extra()))
    except ValueError:
        return _err(502, "bad_upstream_stream", "the upstream stream could not be read")


def _as_response(fell, resp_id: str, wants_stream: bool):
    """A Kilo fallback answers in Chat shape; a Responses client needs the
    Responses shape (or an error, passed through unchanged)."""
    if fell.status_code != 200 or wants_stream:
        return fell
    model = (fell.body and json.loads(fell.body).get("model")) or "kilo"
    return JSONResponse(chat_to_response(json.loads(fell.body), model, resp_id))
