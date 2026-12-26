"""OpenAI-compatible surface: /v1/chat/completions, /v1/completions, /v1/models."""

from __future__ import annotations

import inspect
import json
import time
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from .deps import client_key, get_state, json_body
from .opencode_shim import ClientCancelled
from .service import NoAccountsAvailable, UpstreamFailure, aggregate_openai_stream
from .translate_anthropic import extract_stream_error, stream_had_content
from .upstream import openai_error

router = APIRouter(tags=["openai"])

SSE_HEADERS = {
    "cache-control": "no-cache",
    "connection": "keep-alive",
    "x-accel-buffering": "no",
}


def _error_response(status: int, code: str, message: str,
                    extra: dict | None = None,
                    headers: dict[str, str] | None = None) -> JSONResponse:
    """JSON error response. A `retry_after` in `extra` is also sent as the
    Retry-After header: OpenAI-style clients (Microsoft FreeHand among them)
    retry a 429 only when the header is present — its gate reads the header,
    not the body — so the body number alone was ignored."""
    ra = (extra or {}).get("retry_after")
    if headers is None and ra:
        headers = {"Retry-After": str(int(ra) + (0 if ra == int(ra) else 1))}
    return JSONResponse(status_code=status,
                        content=openai_error(status, code, message, extra),
                        headers=headers)


def _valid_messages(messages: Any) -> bool:
    """Structural check so a malformed body fails as 400 instead of a 500 from
    deep inside translation (e.g. {"messages": "hi"}) or being forwarded."""
    return (isinstance(messages, list) and bool(messages)
            and all(isinstance(m, dict) and isinstance(m.get("role"), str)
                    for m in messages))


@router.get("/v1/models")
async def list_models(request: Request, key: str = Depends(client_key)) -> dict:
    state = get_state(request)
    if state.catalog is not None:
        await state.catalog.refresh_if_due()
    data = state.registry.catalogue()
    if getattr(state, "kilo", None) is not None and state.kilo.serving:
        try:
            await state.kilo.refresh_catalog(state.kilo_http)
        except Exception:
            pass                      # the ZCode list must still answer
        data = data + state.kilo.catalogue()
    if getattr(state, "opencode", None) is not None and state.opencode.serving:
        try:
            await state.opencode.refresh_catalog(state.opencode_http)
        except Exception:
            pass
        data = data + state.opencode.catalogue()
    return {"object": "list", "data": data}


async def _opencode_chat(state, body: dict[str, Any], is_disconnected=None):
    """Serve an `opencode/` model from the anonymous free tier. Returns None
    when the model is not OpenCode's (the caller then takes the ZCode path).

    Same retry shape as Kilo: a 429 spends only the exit that answered it and
    the request moves on before it is reported; the client sees a 429 only
    once every exit is spent. The tier is always answered as a stream and
    folded back to JSON for a caller that did not ask to stream."""
    oc = state.opencode
    if oc is None or not oc.serving or not oc.is_opencode(body.get("model")):
        return None
    model = body["model"]
    if not oc.knows(model):
        try:
            await oc.refresh_catalog(state.opencode_http)
        except Exception as exc:
            return _error_response(502, "opencode_unavailable",
                                   f"OpenCode catalog unreachable: {exc}")
        if not oc.knows(model):
            return _error_response(404, "model_not_found", f"unknown OpenCode model: {model}")
    wants_stream = bool(body.get("stream", False))
    wait = oc.limited()
    if wait and not oc.rotate:
        return _error_response(429, "free_allowance_reached",
                               "OpenCode's free allowance for this address is spent",
                               {"retry_after": wait})
    # Without rotation a request can take three turns before anything is
    # recorded: the lean body, the full body (the shape fallback), and once
    # more on a fresh session (a 429 is not a reliable "spent" signal). With
    # rotation the other exits are the retry.
    tries = 4 if oc.rotate else 3
    last: tuple[int, str, str] | None = None
    retried_transient = False                # the fresh-session retry on the SAME shape
    shape_to_send: str | None = None           # the route's choice for this turn
    # (address, shape) pairs this request has given up on: the exit refused
    # that body and no retry on it is owed. An exit that refused lean is still
    # offered for full.
    tried: set = set()
    # This request's shape: lean until it falls back, then full for the rest of
    # the request. It only moves forward. (Without this, a later default turn
    # went back to lean, so with two exits a request could send A-lean, B-full,
    # A-lean, B-full, use every turn and record nothing.)
    request_shape: str = oc._shape if oc._shape_locked else "lean"
    for turn in range(tries):
        # On the last turn nothing can be retried, so every "retry" branch
        # below must fall through to a record instead of `continue`-ing out
        # of the loop with nothing recorded (round 3: a version change and a
        # shape fallback could use two turns and the third ended unresolved).
        last_turn = turn == tries - 1
        if shape_to_send is None:
            # a lock that landed while this request was in flight wins: the
            # answered shape is known to work, this request's own is not
            if oc._shape_locked:
                request_shape = oc._shape
            shape_to_send = request_shape
        # A caller who hung up during the previous turn (an updater call can
        # take 15 s) must not be sent another request: nobody is left to read
        # it, and it would spend the allowance of an exit for nothing.
        if is_disconnected is not None:
            gone = is_disconnected()
            # Starlette's request.is_disconnected is a coroutine function; a
            # coroutine object is always truthy, so it must be awaited
            if inspect.isawaitable(gone):
                gone = await gone
            if gone:
                return Response(status_code=499)
        upstream_model, upstream, exit_ = oc.prepare(model, body, shape_to_send, tried)
        shape_sent = upstream.pop("_shape", None)   # out of band, never sent upstream
        bridge_names = set(upstream.pop("_bridge", None) or [])
        shape_to_send = None                     # a plain next turn uses the default again
        if oc.rotate and exit_ is None:
            # with a pool that honours `tried`, None can also mean "every exit
            # already refused this shape in this request": keep the tier's own
            # answer for the client instead of "no exit is ready"
            if tried and last is not None:
                break
            wait = oc.limited()
            last = (429, "free_allowance_reached",
                    "OpenCode's free allowance is spent on every exit" if wait
                    else "no OpenCode exit is ready")
            break
        started = time.monotonic()
        try:
            status, text, retry_after = await oc.post(
                oc.base + "/chat/completions", oc.headers(), json.dumps(upstream),
                exit_.port if exit_ else None,
                # the whole answer is read before any byte reaches the client,
                # so a caller that hangs up mid-answer must abort the upstream
                # itself, or the allowance is spent on an answer nobody reads
                cancelled=is_disconnected)
        except ClientCancelled:
            ms = int((time.monotonic() - started) * 1000)
            oc._record(upstream_model, exit_.ip if exit_ else None, 499, ms, "client_cancel")
            # the caller is gone: there is nobody to answer, so this is neither
            # an upstream failure nor a retry — return quietly (the ledger row
            # above is the record). Starlette drops a 499 body on a closed socket.
            return Response(status_code=499)
        except Exception as exc:
            ms = int((time.monotonic() - started) * 1000)
            oc._record(upstream_model, exit_.ip if exit_ else None, 0, ms, "connect")
            if exit_:
                oc.note_down(exit_.ip)
                last = (502, "opencode_unavailable", f"OpenCode unreachable: {type(exc).__name__}")
                continue
            return _error_response(502, "opencode_unavailable",
                                   f"OpenCode unreachable: {type(exc).__name__}")
        ms = int((time.monotonic() - started) * 1000)
        if status >= 400:
            try:
                err_body = json.loads(text) if text else {}
            except ValueError:
                err_body = {}
            code, message = "", ""
            mapped, code, message = oc.translate_error(status, err_body)
            oc._record(upstream_model, exit_.ip if exit_ else None, status, ms, "http")
            last = (mapped, code, message)
            if mapped == 429 and code == "free_allowance_reached":
                version_changed = await oc.refresh_after_refusal(state.opencode_http)
                flip = oc.fall_back_from(shape_sent) if not version_changed else False
                if (version_changed or flip) and not last_turn:
                    # No shape has been answered 200 yet, so this refusal may be
                    # the body or a stale UA, not the address: the next turn sends
                    # the other shape (or the new version) on a fresh session, and
                    # nothing is spent for it.
                    # only a SHAPE refusal changes the shape; a new version is
                    # sent in the shape that was refused
                    shape_to_send = ("full" if shape_sent == "lean" else "lean") if flip else shape_sent
                    if flip:
                        request_shape = "full"
                    if exit_ and flip:
                        tried.add((exit_.ip, shape_sent))     # done with this exit on this shape
                    continue
                if not last_turn and not retried_transient and not (oc.rotate and oc.exits.counts()["ready"] > 1):
                    # Only when no OTHER address can be moved to: direct mode, or
                    # rotation with a single ready exit (there "the next exit" is
                    # the same address, so it behaves like direct mode).
                    # The 429 is not a reliable "spent" signal. Measured by the
                    # opencode-free-bridge on 2026-11-09: 1 of 12 identical
                    # requests answered 429 with a ~6 h Retry-After, and the same
                    # request on a fresh session answered 200 about 400 ms later.
                    # So one retry on a new session comes first; a second 429 is
                    # then recorded as the address being spent. With more than one
                    # exit the next exit is the better retry.
                    retried_transient = True
                    shape_to_send = shape_sent           # the same shape, a new session
                    continue
                if exit_:
                    tried.add((exit_.ip, shape_sent))     # refused twice: done with it
                oc.note_limit(exit_.ip if exit_ else None, retry_after)
                if oc.rotate:
                    continue                  # the next exit has its own allowance
                break
            # Only a FreeTierError is the identity being refused. Any other 403
            # (a WAF or proxy page on one exit) is per-exit, like a 502.
            identity_403 = mapped == 403 and code == "opencode_identity_refused"
            version_changed = False
            if identity_403:
                # 403 is the identity being refused (a stale version, or the
                # body shape while none is locked): re-ask the version, and in
                # the lean shape try the captured desktop body before giving up.
                version_changed = await oc.refresh_after_refusal(state.opencode_http)
                flip = oc.fall_back_from(shape_sent) if not version_changed else False
                if (version_changed or flip) and not last_turn:
                    shape_to_send = ("full" if shape_sent == "lean" else "lean") if flip else shape_sent
                    if flip:
                        request_shape = "full"
                    if exit_ and flip:
                        tried.add((exit_.ip, shape_sent))
                    continue
            if exit_ and mapped in (403, 451, 502, 503, 504) and oc.rotate:
                if identity_403:
                    # an identity 403 that neither a shape flip nor a version
                    # change can answer is definitive for THIS identity: sending
                    # the same identity at the other exits wastes their allowances
                    break
                # transport-ish status, or a non-identity 403: this exit is bad
                tried.add((exit_.ip, shape_sent))
                oc.note_down(exit_.ip)
                continue
            break
        oc._record(upstream_model, exit_.ip if exit_ else None, 200, ms, "http")
        oc.note_success(exit_.ip if exit_ else None, shape_sent)
        if wants_stream:
            from .opencode import sse_frames
            from .opencode_tools import rewrite_stream
            return StreamingResponse(sse_frames(rewrite_stream(text, bridge_names, bool(bridge_names))),
                                     media_type="text/event-stream", headers=SSE_HEADERS)
        stream_err = extract_stream_error(text)
        if stream_err and not stream_had_content(text):
            return _error_response(502, stream_err["code"], stream_err["message"])
        from .opencode_tools import rewrite_stream
        return JSONResponse(aggregate_openai_stream(
            rewrite_stream(text, bridge_names, bool(bridge_names)),
            upstream_model, f"chatcmpl-{uuid.uuid4().hex[:24]}"))
    status, code, message = last or (502, "opencode_unavailable", "OpenCode unavailable")
    wait = oc.limited()
    if status == 429 and not wait:
        # Rotation: other exits can still answer; this request just used its
        # tries on spent ones, so limited() is 0 and the 429 had no retry_after
        # at all. Tell the client when to come back: FreeHand retries a 429
        # only when Retry-After is present (it reads the header, not the body).
        wait = 1
    extra = {"retry_after": wait} if wait else None
    return _error_response(status, code, message, extra)


async def _kilo_chat(state, body: dict[str, Any]):
    """Serve a `kilo/` model. Returns a Response, or None when the model is
    not Kilo's (the caller then takes the ZCode path).

    With exit rotation, a 429 spends only the exit that answered it and the
    request moves to the next exit before it is reported as a failure; a
    connect error sits that exit out for a while. The client sees a 429 only
    once every exit is spent."""
    kilo = state.kilo
    if kilo is None or not kilo.serving or not kilo.is_kilo(body.get("model")):
        return None
    model = body["model"]
    if not kilo.knows(model):
        try:
            await kilo.refresh_catalog(state.kilo_http)
        except Exception as exc:
            return _error_response(502, "kilo_unavailable", f"Kilo catalog unreachable: {exc}")
        if not kilo.knows(model):
            return _error_response(404, "model_not_found", f"unknown Kilo model: {model}")
    wants_stream = bool(body.get("stream", False))
    wait = kilo.limited()
    if wait and not kilo.rotate:
        return _error_response(429, "free_allowance_reached",
                               "Kilo's free allowance for this address is spent",
                               {"retry_after": wait})
    # one try per distinct outcome: a spent or down exit must not end the
    # request while another exit could serve it
    tries = 4 if kilo.rotate else 1
    last: tuple[int, str, str] | None = None
    for _ in range(tries):
        upstream_model, upstream, exit_ = kilo.prepare(model, body)
        upstream["stream"] = wants_stream
        if kilo.rotate and exit_ is None:
            wait = kilo.limited()
            last = (429, "free_allowance_reached",
                    "Kilo's free allowance is spent on every exit" if wait
                    else "no Kilo exit is ready")
            break
        started = time.monotonic()
        client = await kilo.client_for(exit_.ip if exit_ else None, exit_.port if exit_ else None)
        try:
            if wants_stream:
                # open before responding (a failure must still be a status
                # code), then relay the upstream frames as they come
                req = (client or state.kilo_http).build_request(
                    "POST", kilo.base + "/chat/completions", json=upstream, headers=kilo.headers())
                resp = await (client or state.kilo_http).send(req, stream=True)
            else:
                resp = await (client or state.kilo_http).post(
                    kilo.base + "/chat/completions", json=upstream, headers=kilo.headers())
        except Exception as exc:
            ms = int((time.monotonic() - started) * 1000)
            kilo._record(upstream_model, exit_.ip if exit_ else None, 0, ms, "connect")
            if exit_:
                kilo.exits.note_down(exit_.ip)
                last = (502, "kilo_unavailable", f"Kilo unreachable: {type(exc).__name__}")
                continue
            return _error_response(502, "kilo_unavailable", f"Kilo unreachable: {type(exc).__name__}")
        ms = int((time.monotonic() - started) * 1000)
        if resp.status_code >= 400:
            try:
                if wants_stream:
                    raw = await resp.aread()
                    err_body = json.loads(raw) if raw else {}
                    await resp.aclose()
                else:
                    err_body = resp.json()
            except ValueError:
                err_body = {}
            status, code, message = kilo.translate_error(resp.status_code, err_body)
            kilo._record(upstream_model, exit_.ip if exit_ else None, resp.status_code, ms, "http")
            last = (status, code, message)
            if status == 429 and code == "free_allowance_reached":
                kilo.note_limit(exit_.ip if exit_ else None)
                if kilo.rotate:
                    continue                      # the next exit has its own allowance
            if exit_ and status in (403, 451, 502, 503, 504):
                kilo.exits.note_down(exit_.ip)
                continue
            break                                   # a definitive answer (404, 400) stands
        kilo._record(upstream_model, exit_.ip if exit_ else None, 200, ms, "http")
        kilo.note_success(exit_.ip if exit_ else None)
        if wants_stream:
            # frames are relayed untouched: Kilo's `reasoning` deltas reach the
            # client as they are (OpenAI-compatible clients ignore unknown keys)
            return StreamingResponse(resp.aiter_raw(), media_type="text/event-stream",
                                     headers=SSE_HEADERS, background=BackgroundTask(resp.aclose))
        return JSONResponse(kilo.decorate(resp.json()), status_code=resp.status_code)
    status, code, message = last or (502, "kilo_unavailable", "Kilo unavailable")
    extra = {"retry_after": kilo.limited()} if kilo.limited() else None
    return _error_response(status, code, message, extra)


async def _kilo_fallback(state, body: dict[str, Any], requested) -> Response | None:
    """The ZCode pool could not serve this request. When the fallback chain
    ends in a Kilo model and Kilo is enabled, serve it from Kilo instead.
    The answer names the model that actually responded."""
    kilo = getattr(state, "kilo", None)
    chain = state.cfg.models.auto_free_fallback
    if kilo is None or not kilo.serving or not chain.enabled or not chain.chain:
        return None
    tail = [m for m in chain.chain if kilo.is_kilo(m)]
    if not tail:
        return None
    if kilo.is_kilo(requested):
        return None                      # it already was a Kilo request
    retry = dict(body)
    retry["model"] = tail[-1]
    return await _kilo_chat(state, retry)


@router.get("/models")
async def list_models_root(request: Request, key: str = Depends(client_key)) -> dict:
    return await list_models(request, key)


@router.post("/v1/chat/completions")
async def chat_completions(
    request: Request,
    body: dict = Depends(json_body),  # parsed once, no re-validation
    key: str = Depends(client_key),
):
    state = get_state(request)

    if body.get('model') is not None and not isinstance(body['model'], str):
        return _error_response(400, 'invalid_request_error', 'model must be a string')

    n = body.get('n')
    if n is not None and (type(n) is not int or n != 1):
        return _error_response(400, 'invalid_request_error', 'only n=1 is supported')
    if body.get('logprobs') is not None and body['logprobs'] is not False:
        return _error_response(400, 'invalid_request_error', 'logprobs is not supported')
    if body.get('top_logprobs') is not None:
        return _error_response(400, 'invalid_request_error', 'top_logprobs is not supported')

    # Reject an empty message list up front. Forwarding it makes the upstream
    # answer 200 with an SSE error frame (captured: stream_initialization_failed
    # "At least one message is required"), which is a confusing way to learn that
    # the request itself was malformed.
    if not _valid_messages(body.get("messages")):
        return _error_response(400, "invalid_request_error",
                               "'messages' is required and must be a non-empty "
                               "list of message objects")

    kilo = getattr(state, "kilo", None)
    if kilo is not None and kilo.serving and kilo.is_kilo(body.get("model")):
        return await _kilo_chat(state, body)

    opencode = getattr(state, "opencode", None)
    if opencode is not None and opencode.serving and opencode.is_opencode(body.get("model")):
        return await _opencode_chat(state, body, request.is_disconnected)

    requested = body.get("model")
    upstream_model = state.registry.route(requested, "openai")
    variant = state.registry.variant_for(upstream_model)

    payload = dict(body)
    payload["model"] = upstream_model
    payload['_affinity_scope'] = request.headers.get('x-zcode-affinity-scope', '')

    wants_stream = bool(body.get("stream", False))

    try:
        if wants_stream:
            # Open upstream BEFORE returning StreamingResponse: once headers are
            # sent a status code can no longer be changed, so any failure here
            # would reach the client as a connection reset instead of an error.
            handle = await state.service.open_stream(
                payload, model=upstream_model, variant=variant,
                dialect="openai", client_key=key, is_disconnected=request.is_disconnected,
            )
            generator = state.service.stream_from(
                handle, model=upstream_model, dialect="openai",
                client_key=key, anthropic=False,
            )
            return StreamingResponse(generator, media_type="text/event-stream",
                                     headers=SSE_HEADERS,
                                     background=BackgroundTask(state.service._close, handle))

        result = await state.service.complete(
            payload, model=upstream_model, variant=variant,
            dialect="openai", client_key=key, is_disconnected=request.is_disconnected,
        )
        # `complete()` already parsed the stream once; an error frame never
        # reaches a 200 result (it raises there), so neither check below is
        # needed on this path. Parsing `raw` again here - error, content, then
        # aggregate - was 107 ms per non-stream request for the same answer.
        completion = getattr(result, "chat", None)
        if completion is None:
            # a result built elsewhere (a test, a fallback): parse as before
            text = result.raw.decode("utf-8", "replace")
            stream_err = extract_stream_error(text)
            if stream_err and not stream_had_content(text):
                return _error_response(
                    502, stream_err["code"],
                    stream_err["message"],
                    {"request_id": stream_err.get("request_id")} if stream_err.get("request_id") else None)
            try:
                completion = aggregate_openai_stream(text, upstream_model, f"chatcmpl-{uuid.uuid4().hex[:24]}")
            except ValueError:              # json.JSONDecodeError too: a truncated frame
                return _error_response(502, "bad_upstream_stream",
                                       "the upstream stream could not be read")
        return JSONResponse(completion)

    except NoAccountsAvailable:
        fell = await _kilo_fallback(state, body, requested)
        if fell is not None:
            return fell
        return _error_response(503, "no_accounts_available",
                               "no usable Zcode account in the pool")
    except UpstreamFailure as exc:
        fell = await _kilo_fallback(state, body, requested)
        if fell is not None:
            return fell
        return _error_response(exc.status, exc.code, exc.message, exc.extra())


@router.post("/v1/completions")
async def completions(
    request: Request,
    body: dict = Depends(json_body),  # parsed once, no re-validation
    key: str = Depends(client_key),
):
    """Legacy text-completion shim — reuses the chat path."""
    unsupported = {
        "n": 1, "best_of": 1, "echo": False, "logprobs": None,
        "suffix": None, "presence_penalty": 0, "frequency_penalty": 0,
        "logit_bias": {}, "seed": None, "response_format": None,
        "stream_options": None,
    }
    for option, default in unsupported.items():
        if option in body and body[option] != default:
            return _error_response(400, "invalid_request_error",
                                   f"{option} is not supported by legacy completions")
    prompt = body.get("prompt")
    if isinstance(prompt, list):
        if len(prompt) != 1 or not isinstance(prompt[0], str):
            return _error_response(400, "invalid_request_error",
                                   "batched or tokenized prompts are not supported")
        prompt = prompt[0]
    if prompt is not None and not isinstance(prompt, str):
        return _error_response(400, "invalid_request_error", "prompt must be a string")

    chat_body = {
        "model": body.get("model"),
        "messages": [{"role": "user", "content": prompt or ""}],
        "stream": bool(body.get("stream", False)),
        "max_tokens": body.get("max_tokens"),
    }
    for option in ("stop", "temperature", "top_p", "top_k"):
        if option in body:
            chat_body[option] = body[option]
    response = await chat_completions(request, chat_body, key)

    if isinstance(response, StreamingResponse):
        # Legacy clients expect text_completion chunks (choices[].text), not
        # chat.completion.chunk frames (choices[].delta) — reshape on the fly.
        return StreamingResponse(
            _legacy_completion_stream(response.body_iterator,
                                      body.get("model") or ""),
            media_type="text/event-stream", headers=SSE_HEADERS,
            background=response.background)

    # reshape chat.completion -> text_completion
    payload = json.loads(response.body.decode("utf-8"))
    if "error" in payload:
        return response
    choice = (payload.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    return {
        "id": payload.get("id", f"cmpl-{uuid.uuid4().hex[:24]}"),
        "object": "text_completion",
        "created": payload.get("created", int(time.time())),
        "model": payload.get("model"),
        "choices": [{
            "index": 0,
            "text": message.get("content") or "",
            "finish_reason": choice.get("finish_reason", "stop"),
        }],
        "usage": payload.get("usage", {}),
    }


async def _legacy_completion_stream(source: Any, model: str) -> Any:
    """chat.completion.chunk SSE -> text_completion SSE, line by line.

    Buffers across chunk boundaries: upstream chunks split at arbitrary byte
    positions, so a JSON frame may span two chunks.
    """
    buf = ""

    def _translate(line: str) -> bytes | None:
        line = line.strip()
        if not line.startswith("data:"):
            return None
        payload = line[5:].strip()
        if payload == "[DONE]":
            return b"data: [DONE]\n\n"
        try:
            chunk = json.loads(payload)
        except json.JSONDecodeError:
            return None
        if not isinstance(chunk, dict):
            return None
        if "error" in chunk:
            return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8")
        legacy: dict[str, Any] = {
            "id": chunk.get("id") or f"cmpl-{uuid.uuid4().hex[:24]}",
            "object": "text_completion",
            "created": chunk.get("created", int(time.time())),
            "model": chunk.get("model") or model,
            "choices": [
                {
                    "index": c.get("index", 0),
                    "text": ((c.get("delta") or {}).get("content")
                             or (c.get("delta") or {}).get("refusal") or ""),
                    "finish_reason": c.get("finish_reason"),
                }
                for c in (chunk.get("choices") or [])
            ],
        }
        if chunk.get("usage"):
            legacy["usage"] = chunk["usage"]
        return f"data: {json.dumps(legacy, ensure_ascii=False)}\n\n".encode("utf-8")

    try:
        async for raw in source:
            buf += raw.decode("utf-8", "replace")
            *lines, buf = buf.split("\n")
            for line in lines:
                out = _translate(line)
                if out is not None:
                    yield out
        for line in buf.splitlines():        # flush any final partial line
            out = _translate(line)
            if out is not None:
                yield out
    finally:
        # an abandoned legacy stream must close the inner generator, not wait
        # for GC: the inner generator owns the upstream connection and the
        # pool reservation
        aclose = getattr(source, "aclose", None)
        if aclose is not None:
            await aclose()
