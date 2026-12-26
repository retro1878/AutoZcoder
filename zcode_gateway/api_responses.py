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

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

from .deps import client_key, get_state, json_body
from .api_openai import _kilo_fallback
from .aggregate import ChatStreamState
from .frames import SseFrameSplitter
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
    -> Chat content parts. Raises ValueError on a part this gateway cannot
    carry: a dropped attachment is answered as if it never existed."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    out = []
    for n, part in enumerate(content or []):
        if not isinstance(part, dict):
            raise ValueError(f"content part {n} must be an object")
        kind = part.get("type")
        if kind in ("input_text", "output_text", "text", "summary_text"):
            out.append({"type": "text", "text": str(part.get("text", ""))})
        elif kind == "input_image":
            url = part.get("image_url")
            if isinstance(url, dict):
                url = url.get("url")
            if not isinstance(url, str) or not url:
                raise ValueError(f"content part {n}: input_image needs a usable image_url.url")
            out.append({"type": "image_url", "image_url": {"url": url}})
        elif kind == "refusal":
            out.append({"type": "refusal", "refusal": str(part.get("refusal", ""))})
        else:
            raise ValueError(f"content part {n}: unsupported content type {kind!r}")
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
    for index, item in enumerate(raw_input):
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
            try:
                content = _content_to_chat(item.get("content"))
            except ValueError as exc:
                raise ValueError(f"input item {index}: {exc}") from None
            if not content:
                # instructions alone would make this look like a valid request
                raise ValueError(f"input item {index}: the message carries no content this gateway can send")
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
        # an item must not read "completed" inside an incomplete response
        out["output"] = [dict(item, status="incomplete") for item in items]
    usage = completion.get("usage") or {}
    if usage:
        out["usage"] = {"input_tokens": usage.get("prompt_tokens", 0),
                        "output_tokens": usage.get("completion_tokens", 0),
                        "total_tokens": usage.get("total_tokens", 0)}
    return out


def _sse(event: str, data: dict) -> bytes:
    return (f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n").encode("utf-8")


class LiveResponsesStream:
    """Relay a Chat SSE stream as Responses events WHILE it arrives.

    The buffered formatter below (`completion_to_responses`) consumes the whole
    answer before its first event, so a long answer shows nothing until it has
    fully arrived (F05). This consumes the same Chat frames one at a time,
    emits every text and tool-argument delta as it lands, and ends with the
    same terminal event the buffered path would have produced — built by the
    same `chat_to_response` over the same accumulated state, so the two never
    disagree on one stream.

    Event order is the Responses order: created, in_progress, then per item
    (output_item.added, content_part.added for a message, deltas, done,
    part.done, output_item.done), then one terminal event. Items take their
    output index in arrival order: a message item is opened on its first text
    delta, a function call on its first fragment, so a tool-first answer and a
    text-first answer are both well-formed.

    The terminal event follows the response status, as F02 requires:
    `response.incomplete` when the output hit its limit, `response.failed`
    when the upstream failed after producing something — never a completion
    the body contradicts. An error frame before any content is an `error`
    event, as before."""

    def __init__(self, model: str, resp_id: str) -> None:
        self.model = model
        self.resp_id = resp_id
        self.state = ChatStreamState(model, "chatcmpl-" + uuid.uuid4().hex[:24])
        self._split = SseFrameSplitter()
        self._seq = 0
        self._started = False
        self._msg_index: int | None = None
        self._msg_id = "msg_" + uuid.uuid4().hex[:24]
        self._tool_index: dict[int, int] = {}      # chat tool index -> output index
        self._tool_ids: dict[int, str] = {}
        self._next_index = 0
        self._text_len = 0
        # how many argument fragments per tool call have already gone out as
        # deltas; the state keeps fragments, not a growing string (that copy
        # was quadratic), so the delta is the fragments since the last one
        self._tool_len: dict[int, int] = {}
        self._error_seen = False

    # -- frames ------------------------------------------------------------- #

    def feed(self, chunk) -> None:
        """Hand one upstream chunk (bytes/str, whole or partial frames) to the
        stream; yields nothing. Use `events()` after each chunk to drain."""
        self._split.feed(chunk if isinstance(chunk, (bytes, bytearray)) else str(chunk))

    def events(self):
        """Every Responses event the frames fed so far make, in order."""
        for event in self._split.events():
            yield from self._on_event(event)
        self._split.clear()

    # -- one Chat event ----------------------------------------------------- #

    def _ev(self, kind: str, **fields) -> bytes:
        frame = {"type": kind, "sequence_number": self._seq, **fields}
        self._seq += 1
        return _sse(kind, frame)

    def _on_event(self, event):
        if not isinstance(event, dict):
            return
        if not self._started and event.get("error") and not (event.get("choices") or []):
            # an error before anything was produced: the route answers with a
            # bare `error` event, as it always did; the response never opens
            self.state.feed(event)
            return
        if not self._started:
            self._started = True
            shell = _response_shell(self.resp_id, self.model)
            created = dict(shell, status="in_progress", output=[], usage=None)
            yield self._ev("response.created", response=created)
            yield self._ev("response.in_progress", response=created)
        if event.get("error"):
            # an error frame: feed it (the state records it) and remember it;
            # the terminal event decides what it means once the stream ends
            self._error_seen = True
            self.state.feed(event)
            return
        # capture what the delta adds, feed it to the state, emit it as deltas
        text_before = len(self.state.content_parts)
        self.state.feed(event)
        if len(self.state.content_parts) > text_before:
            text = self.state.content_parts[-1]
            if self._msg_index is None:
                self._msg_index = self._next_index
                self._next_index += 1
                item = {"type": "message", "id": self._msg_id, "role": "assistant",
                        "status": "in_progress", "content": []}
                yield self._ev("response.output_item.added", output_index=self._msg_index, item=item)
                yield self._ev("response.content_part.added", item_id=self._msg_id, output_index=self._msg_index,
                               content_index=0, part={"type": "output_text", "text": "", "annotations": []})
            self._text_len += len(text)
            yield self._ev("response.output_text.delta", item_id=self._msg_id, output_index=self._msg_index,
                           content_index=0, delta=text)
        for idx in self.state.tool_order:
            slot = self.state.tool_calls[idx]
            if idx not in self._tool_index:
                self._tool_index[idx] = self._next_index
                self._next_index += 1
                self._tool_ids[idx] = slot["id"] or ("fc_" + uuid.uuid4().hex[:24])
                self._tool_len[idx] = 0
                item = {"type": "function_call", "id": self._tool_ids[idx], "call_id": self._tool_ids[idx],
                        "name": slot["function"]["name"], "arguments": "", "status": "in_progress"}
                yield self._ev("response.output_item.added", output_index=self._tool_index[idx], item=item)
            fragments = self.state.tool_fragments(idx)
            if len(fragments) > self._tool_len[idx]:
                delta = "".join(fragments[self._tool_len[idx]:])
                self._tool_len[idx] = len(fragments)
                yield self._ev("response.function_call_arguments.delta", item_id=self._tool_ids[idx],
                               output_index=self._tool_index[idx], delta=delta)
        if event.get("error"):
            self._error_seen = True

    # -- the end ------------------------------------------------------------ #

    def finish(self, stream_err: dict | None = None):
        """Close every open item and emit the one terminal event."""
        final = chat_to_response(self.state.completion(), self.model, self.resp_id)
        # keep the ids the deltas already carried, so the terminal object names
        # the same items the client saw
        for item in final["output"]:
            if item["type"] == "message" and self._msg_index is not None:
                item["id"] = self._msg_id
        text_out = self.state.text
        item_status = "completed" if final["status"] == "completed" and not stream_err else "incomplete"
        if self._msg_index is not None:
            yield self._ev("response.output_text.done", item_id=self._msg_id, output_index=self._msg_index,
                           content_index=0, text=text_out)
            yield self._ev("response.content_part.done", item_id=self._msg_id, output_index=self._msg_index,
                           content_index=0, part={"type": "output_text", "text": text_out, "annotations": []})
            msg_item = next((i for i in final["output"] if i["type"] == "message"), None) or {}
            yield self._ev("response.output_item.done", output_index=self._msg_index,
                           item=dict(msg_item, id=self._msg_id, status=item_status))
        for idx in self.state.tool_order:
            slot = self.state.tool_calls[idx]
            fc = next((i for i in final["output"] if i["type"] == "function_call" and i.get("call_id") == self._tool_ids[idx]), None) or {}
            yield self._ev("response.function_call_arguments.done", item_id=self._tool_ids[idx],
                           output_index=self._tool_index[idx], arguments=slot["function"]["arguments"])
            yield self._ev("response.output_item.done", output_index=self._tool_index[idx],
                           item=dict(fc, id=self._tool_ids[idx], call_id=self._tool_ids[idx],
                                     name=slot["function"]["name"], arguments=slot["function"]["arguments"],
                                     status=item_status))
        if stream_err:
            failed = dict(final, status="failed", incomplete_details=None,
                          output=[dict(i, status="incomplete") for i in final["output"]], error={
                              "type": stream_err.get("type") or "server_error", "code": stream_err["code"],
                              "message": stream_err["message"]})
            yield self._ev("response.failed", response=failed)
        else:
            yield self._ev("response.completed" if final["status"] == "completed" else "response.incomplete",
                           response=final)


def completion_to_responses(completion: dict, model: str, resp_id: str,
                            stream_err: dict | None = None) -> Any:
    """Relay one aggregated Chat completion as Responses events, in the
    Responses event order. The terminal event follows the response status:
    `response.incomplete` when the output hit its limit, `response.failed`
    when the upstream failed after producing something — never a completion
    the body contradicts."""
    final = chat_to_response(completion, model, resp_id)
    msg_item = next((i for i in final["output"] if i["type"] == "message"), None)
    text_out = (msg_item["content"][0]["text"] if msg_item else "")
    item_status = "completed" if final["status"] == "completed" and not stream_err else "incomplete"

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
            # an item never reads "completed" inside a response that is not
            item = dict(msg_item, content=[], status=item_status)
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
            yield ev("response.output_item.done", output_index=0, item=dict(msg_item, status=item_status))
        if not stream_err:
            for n, item in enumerate(final["output"]):
                if item["type"] != "function_call":
                    continue
                yield ev("response.output_item.added", output_index=n, item=item)
                yield ev("response.function_call_arguments.delta", item_id=item["id"], output_index=n,
                         delta=item["arguments"])
                yield ev("response.function_call_arguments.done", item_id=item["id"], output_index=n,
                         arguments=item["arguments"])
                yield ev("response.output_item.done", output_index=n, item=item)
        if stream_err:
            failed = dict(final, status="failed", incomplete_details=None,
                          output=[dict(i, status="incomplete") for i in final["output"]], error={
                "type": stream_err.get("type") or "server_error", "code": stream_err["code"],
                "message": stream_err["message"]})
            yield ev("response.failed", response=failed)
        else:
            yield ev("response.completed" if final["status"] == "completed" else "response.incomplete",
                     response=final)
    return frames()


def stream_chat_to_responses(text: str, model: str, resp_id: str) -> Any:
    """Relay an aggregated Chat SSE body as Responses events. The Chat stream
    is consumed to completion first, then re-emitted in the Responses event order."""
    completion = aggregate_openai_stream(text, model, "chatcmpl-" + uuid.uuid4().hex[:24])
    return completion_to_responses(completion, model, resp_id)


# --------------------------------------------------------------------------- #
# route
# --------------------------------------------------------------------------- #

@router.post("/v1/responses")
async def create_response(
    request: Request,
    body: dict = Depends(json_body),  # parsed once, no re-validation
    key: str = Depends(client_key),
):
    """POST /v1/responses.

    Streaming is live (F05): text and tool-argument deltas are emitted as the
    upstream produces them, so a long answer shows as it arrives instead of
    only once complete. The terminal event is built from the same accumulated
    state over the same `chat_to_response` the buffered path used, so the
    F02 guarantees hold unchanged: `response.incomplete` on a length limit,
    `response.failed` when the upstream fails after producing something,
    an `error` event when it fails before producing anything."""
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
                live = LiveResponsesStream(upstream_model, resp_id)
                try:
                    async for chunk in agg:
                        live.feed(chunk)
                        for frame in live.events():
                            yield frame
                finally:
                    # A client that hangs up cancels this generator mid-stream;
                    # the background task below only runs after a response that
                    # finished, so the upstream handle is closed here as well.
                    # `_close` is idempotent, so a normal ending closes it once
                    # here and the background task's second call is a no-op.
                    await state.service._close(handle)
                # the stream is over: decide the ending from what it produced
                tail = live.state
                if tail.upstream_error and not tail.content_parts and not tail.tool_calls \
                        and not tail.refusal_parts and not tail.reasoning_parts:
                    # nothing was produced: an error event, as before
                    code = (tail.upstream_error_obj or {}).get("code") or "bad_upstream_stream"
                    yield _sse("error", {"type": "error", "code": code,
                                         "message": tail.upstream_error, "param": None,
                                         "sequence_number": live._seq})
                    return
                stream_err = None
                if tail.upstream_error:
                    # partial text, then the upstream failed: deliver what was
                    # produced and end in response.failed, never a completion
                    obj = tail.upstream_error_obj or {}
                    stream_err = {"code": obj.get("code") or "bad_upstream_stream",
                                  "message": tail.upstream_error}
                for frame in live.finish(stream_err=stream_err):
                    yield frame
            return StreamingResponse(relay(), media_type="text/event-stream", headers=SSE_HEADERS,
                                     background=BackgroundTask(state.service._close, handle))

        result = await state.service.complete(
            chat, model=upstream_model, variant=state.registry.variant_for(upstream_model),
            dialect="openai", client_key=key, is_disconnected=request.is_disconnected)
        # parsed once in complete(); an error frame never reaches a 200 result
        completion = getattr(result, "chat", None)
        if completion is None:
            text = result.raw.decode("utf-8", "replace")
            stream_err = extract_stream_error(text)
            if stream_err and not stream_had_content(text):
                return JSONResponse(status_code=502, content=openai_error(
                    502, stream_err["code"], stream_err["message"]))
            completion = aggregate_openai_stream(text, upstream_model, "chatcmpl-" + uuid.uuid4().hex[:24])
            if stream_err:
                # partial text, then an upstream error: an error, not a completed answer
                return JSONResponse(status_code=502, content=openai_error(
                    502, stream_err["code"], stream_err["message"]))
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
    Responses shape (or an error, passed through unchanged). A streaming
    caller gets the fallback re-emitted as Responses events, the same
    formatter as the primary path."""
    if fell.status_code != 200:
        return fell
    model = (fell.body and json.loads(fell.body).get("model")) or "kilo"
    if wants_stream:
        return StreamingResponse(completion_to_responses(json.loads(fell.body), model, resp_id),
                                 media_type="text/event-stream", headers=SSE_HEADERS)
    return JSONResponse(chat_to_response(json.loads(fell.body), model, resp_id))
