import json, time
from typing import Any
from .upstream import iter_sse_events


class ChatStreamState:
    """One Chat stream being accumulated: feed it SSE events, read the pieces.

    The aggregation loop that used to live inside `aggregate_openai_stream`,
    lifted into an object so a live relay (the Responses route) can consume
    events one at a time and emit deltas as they arrive while building exactly
    the state the final completion is made from. `aggregate_openai_stream`
    feeds it a whole captured stream; nothing else differs."""

    def __init__(self, model: str, fallback_id: str) -> None:
        self.model = model
        self.content_parts: list[str] = []
        self.reasoning_parts: list[str] = []
        self.refusal_parts: list[str] = []
        self.tool_calls: dict[int, dict] = {}
        self.finish_reason: str | None = None
        self.completion_id = fallback_id
        self.created = int(time.time())
        self.usage: dict = {}
        self.upstream_error: str | None = None
        # the error frame itself, so a live relay can report its code rather
        # than only its text (the buffered path re-parsed the frame for this)
        self.upstream_error_obj: dict | None = None
        # set by feed() when a tool call's first fragment arrives, so a live
        # relay can give each call its output index in arrival order
        self.tool_order: list[int] = []
        # tool index -> argument fragments as they arrived. Appending to the
        # slot's string on every fragment copied the whole argument on
        # every step (quadratic: 16k fragments cost 528 ms); they are joined
        # once, in completion(), and a live relay emits the fragments themselves
        self._tool_args: dict[int, list[str]] = {}

    def feed(self, event: Any) -> None:
        """Accumulate one parsed SSE event (a dict). Other values are ignored."""
        if not isinstance(event, dict):
            return
        # A later frame may carry "id": null / "created": null (a trailing
        # usage-only frame does); only a real value replaces the earlier one.
        if event.get("id"):
            self.completion_id = event["id"]
        if event.get("created") is not None:
            self.created = event["created"]
        if event.get("model"):
            self.model = event["model"]
        if event.get("usage"):
            self.usage = event["usage"]
        if event.get("error"):
            err = event["error"]
            self.upstream_error = (str(err.get("message") or err)
                                   if isinstance(err, dict) else str(err))
            if isinstance(err, dict):
                self.upstream_error_obj = dict(err)
        for choice in (event.get("choices") or []):
            delta = choice.get("delta") or {}
            if delta.get("content"):
                self.content_parts.append(delta["content"])
            # Reasoning models stream their thinking in a `reasoning` delta
            # (captured 2026-09-19, zcode-free/kimi-k3) and/or the OpenAI
            # `reasoning_content` delta. Collect BOTH so non-streaming
            # callers receive it instead of losing it, and emit both keys
            # so every dialect of consumer (OpenAI readers look for
            # reasoning_content, OpenRouter-style readers look for
            # reasoning) finds it.
            if delta.get("reasoning"):
                self.reasoning_parts.append(delta["reasoning"])
            elif delta.get("reasoning_content"):
                self.reasoning_parts.append(delta["reasoning_content"])
            # Providers signal a policy refusal with a `refusal` delta, not
            # `content`. Dropping it leaves the caller with an empty answer and
            # only a `content_filter` code, so they invent their own message.
            # It streams in fragments like content does, so collect them;
            # keeping only the last one truncates the refusal.
            if delta.get("refusal"):
                self.refusal_parts.append(delta["refusal"])
            for call in (delta.get("tool_calls") or []):
                # "index": null (some providers send it for a single call)
                # must not become a dict key: sorting None against int raises.
                try:
                    idx = 0 if call.get("index") is None else int(call["index"])
                except (TypeError, ValueError):
                    idx = 0
                slot = self.tool_calls.get(idx)
                if slot is None:
                    slot = {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
                    self.tool_calls[idx] = slot
                    self.tool_order.append(idx)
                if call.get("id"):
                    slot["id"] = call["id"]
                fn = call.get("function") or {}
                if fn.get("name"):
                    slot["function"]["name"] = fn["name"]
                args = fn.get("arguments")
                # A non-string fragment cannot be joined; ignore it rather
                # than crash the whole non-streaming response.
                if isinstance(args, str) and args:
                    self._tool_args.setdefault(idx, []).append(args)
            if choice.get("finish_reason"):
                self.finish_reason = choice["finish_reason"]

    @property
    def text(self) -> str:
        return "".join(self.content_parts)

    def tool_arguments(self, idx: int) -> str:
        """The argument fragments received so far for one tool call, joined."""
        return "".join(self._tool_args.get(idx, ()))

    def tool_fragments(self, idx: int) -> tuple[str, ...]:
        """The argument fragments received so far for one tool call, in order."""
        return tuple(self._tool_args.get(idx, ()))

    def tool_fragments_since(self, idx: int, start: int) -> list[str]:
        """The fragments received after the first "start", as a list to join."""
        # A live relay calls this once per event; copying the whole list
        # each time (tuple(...) of everything so far) is quadratic in the
        # stream: 16k fragments took 4 s. The slice copies only what is new.
        return self._tool_args.get(idx, [])[start:]

    def completion(self) -> dict:
        """The chat.completion object this state adds up to."""
        for idx, parts in self._tool_args.items():
            if idx in self.tool_calls:
                self.tool_calls[idx]["function"]["arguments"] = "".join(parts)
        message: dict[str, Any] = {"role": "assistant",
                                   # '' not None when only reasoning streamed:
                                   # None is only correct for tool-call-only
                                   # messages, and clients doing
                                   # msg["content"].strip() crash on it.
                                   "content": self.text}
        if self.reasoning_parts:
            # OpenRouter-style additive field AND the OpenAI-style field: clients
            # that understand either key read it, everyone else ignores it.
            reasoning = "".join(self.reasoning_parts)
            message["reasoning"] = reasoning
            message["reasoning_content"] = reasoning
        finish_reason = self.finish_reason
        if self.tool_calls:
            message["tool_calls"] = [self.tool_calls[k] for k in sorted(self.tool_calls)]
            if not self.content_parts:
                # tool-call-only message: None is the OpenAI-correct value here
                message["content"] = None
            if finish_reason is None:
                # Clients that loop on finish_reason == "tool_calls" would
                # otherwise stop without running the tools.
                finish_reason = "tool_calls"
        refusal = "".join(self.refusal_parts) or None
        if refusal:
            # OpenAI's message object has a `refusal` field for exactly this
            message["refusal"] = refusal
            if finish_reason is None:
                finish_reason = "content_filter"
        # Only an otherwise empty answer is replaced by the error text: a
        # refusal or reasoning that streamed first is the real result.
        if self.upstream_error and not self.content_parts and not self.tool_calls \
                and not self.refusal_parts and not self.reasoning_parts:
            message["content"] = self.upstream_error

        return {
            "id": self.completion_id,
            "object": "chat.completion",
            "created": self.created,
            "model": self.model,
            "choices": [{
                "index": 0,
                "message": message,
                "finish_reason": finish_reason or "stop",
            }],
            "usage": self.usage or {"prompt_tokens": 0, "completion_tokens": 0,
                                    "total_tokens": 0},
        }


def aggregate_openai_stream(text: str, model: str, fallback_id: str) -> dict:
    """Collapse a captured SSE stream into a single chat.completion object."""
    state = ChatStreamState(model, fallback_id)
    for event in iter_sse_events(text):
        state.feed(event)
    return state.completion()
