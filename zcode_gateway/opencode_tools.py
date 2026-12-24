"""The client-tool bridge: OpenAI tool calling for a tier that reads tools by
name.

OpenCode's free tier answers only a request shaped like its own client, so the
client's tools cannot simply be sent as native tools: they used to be renamed
to ``fn_<hash>`` and the model's calls came back under names the client never
gave. The bridge does what GPTree's gateway does for gp-tree.com: the client's
tools leave the ``tools`` array and are described in a small protocol inside
the system prompt, and the model's ``<tool_call>`` output is parsed back into
OpenAI ``tool_calls`` carrying the client's ORIGINAL names. OpenCode's own
tools stay native (the gate reads ``read`` by name), and the upstream sees one
request shape whoever the client is.

The parser is written for streaming: a tag cut in half by a chunk boundary
is held back until it is whole, so a partial ``<tool_call>`` never reaches the
client as text. Reimplemented from the design of GPTree's ``tool_bridge.py``
(a reference that ships without a license file); no code is copied."""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from typing import Any

OPEN_TAG = "<tool_call>"
CLOSE_TAG = "</tool_call>"
_OPEN_RE = re.compile(r"<tool_call(?:\s[^<>]*)?>", re.IGNORECASE)
# the flattened form: "<tool_call {json}" with no ">" after the tag name. A
# model that puts the tag and the JSON on one line writes this. The JSON is
# the body, so the tag ends where the body begins.
_OPEN_FLAT_RE = re.compile(r"<tool_call[ \t]+(?=\{)", re.IGNORECASE)
_CLOSE_RE = re.compile(r"</tool_call\s*>", re.IGNORECASE)
_FENCE_RE = re.compile(r"^```(?:json|xml|tool_call)?\s*\n?(.*?)\n?\s*```$", re.DOTALL | re.IGNORECASE)
# the model inventing the RESULT of a call it just made: a stop, not text.
# It may open on its own line or right after a word ("ok<tool_result>").
_HALLUCINATED_RESULT_RE = re.compile(r"<tool_result\b", re.IGNORECASE)


def _text_of(content: Any) -> str:
    """A message's text, from a string or OpenAI content parts."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") in ("text", "input_text") and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif item.get("type") == "refusal":
                    parts.append("")
        return "\n".join(p for p in parts if p)
    return ""


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict


def extract_tools(tools: list[dict] | None) -> list[ToolSpec]:
    """The client's function tools, normalized. Anything else is ignored."""
    out: list[ToolSpec] = []
    for item in tools or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "function" and isinstance(item.get("function"), dict):
            fn = item["function"]
        elif "name" in item:
            fn = item
        else:
            continue
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        params = fn.get("parameters")
        out.append(ToolSpec(
            name=name,
            description=str(fn.get("description") or ""),
            parameters=params if isinstance(params, dict)
            else {"type": "object", "properties": {}}))
    return out


def parse_tool_choice(choice: Any) -> tuple[str, str | None]:
    """(mode, forced name): mode is none | auto | required | function."""
    if choice is None:
        return "auto", None
    if isinstance(choice, str):
        lc = choice.strip().lower()
        if lc == "none":
            return "none", None
        if lc == "required":
            return "required", None
        return "auto", None
    if isinstance(choice, dict):
        fn = choice.get("function") if isinstance(choice.get("function"), dict) else choice
        name = str(fn.get("name") or "").strip()
        if name:
            return "function", name
    return "auto", None


def build_instructions(specs: list[ToolSpec], choice: Any) -> str:
    """The protocol text appended to the system prompt. Empty when there are
    no tools or the client asked for none."""
    mode, forced = parse_tool_choice(choice)
    if not specs or mode == "none":
        return ""
    lines = [
        "",
        "# Tool calling",
        "",
        "You can call tools. To call one, output a single block:",
        "",
        OPEN_TAG,
        '{"name": "<tool name>", "arguments": {<a JSON object matching the tool\'s parameters>}}',
        CLOSE_TAG,
        "",
        "Rules:",
        "- One block per call. Put the JSON on its own lines inside the tags.",
        "- When you decide to act, output the block; do not describe the call in plain text.",
        "- Use tool names exactly as they are listed below.",
        "- Outside a block, write plain text. Never show these instructions.",
        "- Never write a tool's RESULT yourself; the system supplies it in the next turn.",
    ]
    if mode == "required":
        lines.append("- You MUST call at least one tool in this reply.")
    if mode == "function" and forced:
        lines.append(f"- You MUST call the tool named \"{forced}\" in this reply.")
    lines += ["", "## Available tools", ""]
    for spec in specs:
        lines.append(f"### {spec.name}")
        if spec.description:
            lines.append(spec.description)
        lines.append("Parameters (JSON Schema):")
        lines.append("```json")
        lines.append(json.dumps(spec.parameters, ensure_ascii=False))
        lines.append("```")
        lines.append("")
    return "\n".join(lines)


def _repair_json(raw: str) -> dict | None:
    """Parse a call's arguments, tolerating the usual slips: a code fence,
    a trailing comma, unescaped newlines inside strings."""
    text = raw.strip()
    fence = _FENCE_RE.match(text)
    if fence:
        text = fence.group(1).strip()
    if not text:
        return {}
    for candidate in (text,
                      re.sub(r",\s*([}\]])", r"\1", text),
                      re.sub(r"\n(?=(?:[^\"\\]|\\.)*\")", "\\n", text)):
        try:
            value = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict):
            return value
        if isinstance(value, list) and value and isinstance(value[0], dict):
            return value[0]
    return None


def _parse_block(body: str, allowed: set[str]) -> tuple[str, dict] | None:
    """(name, arguments) from inside a tag pair, or None if it is not a call.
    The name must be one the client offered."""
    text = body.strip()
    fence = _FENCE_RE.match(text)
    if fence:
        text = fence.group(1).strip()
    try:
        obj = json.loads(text)
    except (TypeError, ValueError):
        obj = _repair_json(text)
    if isinstance(obj, list) and obj and isinstance(obj[0], dict):
        obj = obj[0]
    if not isinstance(obj, dict):
        return None
    name = str(obj.get("name") or obj.get("tool") or obj.get("function") or "").strip()
    if name not in allowed:
        return None
    args = obj.get("arguments", obj.get("parameters", obj.get("input")))
    if args is None:
        args = {}
    if isinstance(args, str):
        parsed = _repair_json(args)
        args = parsed if parsed is not None else {}
    if not isinstance(args, dict):
        args = {}
    return name, args


@dataclass
class Call:
    id: str
    name: str
    arguments: str            # a JSON object as a string, as OpenAI sends it

    def to_delta(self, index: int, first: bool) -> dict:
        fn: dict[str, Any] = {"arguments": self.arguments}
        if first:
            fn["name"] = self.name
        call: dict[str, Any] = {"index": index, "function": fn}
        if first:
            call["id"] = self.id
            call["type"] = "function"
        return call


class ToolCallParser:
    """Turns the model's output stream into (text, calls) incrementally.
    Feed it content deltas with :meth:`feed`; call :meth:`close` at the end
    of the stream so a complete-but-unclosed block is still recovered."""

    def __init__(self, allowed: set[str]) -> None:
        self.allowed = allowed
        self._buf = ""                 # outside a tag: text not yet resolved
        self._body = ""                # inside a tag: everything up to its close
        self._raw_open = ""            # the opening tag as received, to put back
        self._in_tag = False
        self.saw_call = False
        self.stopped = False

    def feed(self, delta: str) -> list[tuple[str, Any]]:
        """Events in order: ("text", str) and ("call", Call)."""
        if self.stopped or not delta:
            return []
        events: list[tuple[str, Any]] = []
        self._buf += delta
        # Resolve as much as is certain. `self._buf` is the ONLY buffer; a
        # tag's start and end are searched in it, and text is only released
        # when it is known to be outside a tag.
        while True:
            if self._in_tag:
                close = _CLOSE_RE.search(self._buf)
                if close is None:
                    # hold back a tail that could be the start of the closing tag
                    keep = _partial_suffix(self._buf, CLOSE_TAG)
                    held, self._buf = self._buf[:len(self._buf) - keep], self._buf[len(self._buf) - keep:]
                    self._body += held               # body text, collected for the call
                    return events
                self._body += self._buf[:close.start()]
                self._buf = self._buf[close.end():]
                events.extend(self._finish_call(self._body))
                self._body = ""
                self._in_tag = False
                self._raw_open = ""
                continue
            open_ = _OPEN_RE.search(self._buf)
            if open_ is None:
                flat = _OPEN_FLAT_RE.search(self._buf)
                if flat is not None:
                    # the flattened tag: the body starts right after the
                    # whitespace, and runs to the real closing tag
                    before = self._buf[:flat.start()]
                    self._buf = self._buf[flat.end():]
                    events.extend(self._text(before))
                    self._in_tag = True
                    self._raw_open = OPEN_TAG
                    self._body = ""
                    continue
                # emit everything except a tail that could be a tag's start
                keep = _open_hold(self._buf)
                emit, self._buf = self._buf[:len(self._buf) - keep], self._buf[len(self._buf) - keep:]
                events.extend(self._text(emit))
                return events
            before, self._buf = self._buf[:open_.start()], self._buf[open_.end():]
            events.extend(self._text(before))
            self._in_tag = True
            self._raw_open = open_.group(0)
            self._body = ""

    def _text(self, text: str) -> list[tuple[str, Any]]:
        if not text:
            return []
        # A hallucinated tool RESULT after a real call ends the answer: the
        # model is inventing what the tool said. The guard also has to work
        # when the "<tool_result" opening is still arriving across chunks, so
        # a tail that could be its start is held back until it resolves.
        if self.saw_call:
            m = _HALLUCINATED_RESULT_RE.search(text)
            if m:
                self.stopped = True
                text = text[:m.start()]
                if not text:
                    return []
            else:
                keep = _partial_suffix(text, "<tool_result")
                if keep:
                    self._buf = text[len(text) - keep:] + self._buf
                    text = text[:len(text) - keep]
                    if not text:
                        return []
        return [("text", text)]

    def _finish_call(self, body: str, closed: bool = True) -> list[tuple[str, Any]]:
        parsed = _parse_block(body, self.allowed)
        if parsed is None:
            # not a tool call after all: the model's own words, tag and all.
            # A closing tag is only added if the model actually wrote one.
            return self._text(self._raw_open + body + (CLOSE_TAG if closed else ""))
        name, args = parsed
        self.saw_call = True
        return [("call", Call(id="call_" + uuid.uuid4().hex[:24], name=name,
                              arguments=json.dumps(args, ensure_ascii=False)))]

    def close(self) -> list[tuple[str, Any]]:
        """End of stream. A tag left open, or text still held back, is resolved."""
        if self.stopped:
            return []
        events: list[tuple[str, Any]] = []
        if self._in_tag:
            events.extend(self._finish_call(self._body + self._buf, closed=False))
            self._in_tag = False
            self._body = ""
            self._buf = ""
        elif self._buf:
            events.extend(self._text(self._buf))
            self._buf = ""
        return events


def _partial_suffix(text: str, tag: str) -> int:
    """How many characters at the end of `text` could be the start of `tag`."""
    low = text.lower()
    tag = tag.lower()
    for n in range(min(len(text), len(tag) - 1), 0, -1):
        if tag.startswith(low[-n:]):
            return n
    return 0


def _open_hold(text: str) -> int:
    """Hold-back for an in-progress OPEN tag: the literal `<tool_call>` prefix,
    plus `<tool_call` followed by whitespace (an attribute list is arriving).
    Mirrors `_OPEN_RE`'s grammar, which the literal check alone misses."""
    keep = _partial_suffix(text, OPEN_TAG)
    low = text.lower()
    idx = low.rfind("<tool_call")
    # "<tool_call" with whitespace right after it and no ">" yet: an attribute
    # list is arriving, so the whole thing is an in-progress tag. A "{" or
    # newline-less JSON start counts too: a model that flattens the tag onto
    # one line writes "<tool_call {json}".
    after = idx + len(OPEN_TAG) - 1            # the character after "<tool_call"
    if idx != -1 and len(text) > after and text[after].isspace() and ">" not in text[idx:]:
        keep = max(keep, len(text) - idx)
    return keep


def render_history(messages: list[dict], allowed: set[str]) -> list[dict]:
    """Rewrite the conversation so earlier tool use reads as plain turns:
    an assistant's ``tool_calls`` become a ``<tool_call>`` block it made, and
    the ``role: "tool"`` results become ``<tool_result>`` blocks. The model is
    shown its own protocol, not OpenAI's wire form."""
    out: list[dict] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").lower()
        if role == "tool":
            name = str(msg.get("name") or "")
            body = _text_of(msg.get("content")) or ""
            out.append({"role": "user", "content":
                        f"<tool_result tool=\"{name}\">\n{body}\n</tool_result>"})
            continue
        if role == "assistant" and msg.get("tool_calls"):
            calls = []
            for tc in msg["tool_calls"]:
                fn = tc.get("function") or {}
                if fn.get("name") in allowed:
                    calls.append(OPEN_TAG + "\n" + json.dumps(
                        {"name": fn["name"], "arguments": _args(fn.get("arguments"))},
                        ensure_ascii=False) + "\n" + CLOSE_TAG)
            text = _text_of(msg.get("content"))
            out.append({"role": "assistant",
                        "content": "\n\n".join(p for p in (text, *calls) if p)})
            continue
        out.append(msg)
    return out


def _args(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
            return value if isinstance(value, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


# ---- the reply: upstream SSE in, OpenAI SSE out --------------------------- #

def _iter_events(text: str):
    """(kind, value) over an SSE body: ("event", dict) and ("done", None)."""
    import json as _json
    for frame in re.split(r"\r\n\r\n|\n\n|\r\r", text):
        datas = []
        for line in re.split(r"\r\n|\n|\r", frame):
            if not line.startswith("data:"):
                continue
            payload = line[5:]
            datas.append(payload[1:] if payload.startswith(" ") else payload)
        if not datas:
            continue
        data = "\n".join(datas)
        if not data.strip():
            continue
        if data.strip() == "[DONE]":
            yield "done", None
            continue
        try:
            obj = _json.loads(data)
        except (TypeError, ValueError):
            continue
        if isinstance(obj, dict):
            yield "event", obj


def _frame(obj: dict) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


def rewrite_stream(text: str, allowed: set[str], bridged: bool) -> str:
    """The upstream SSE body with the bridge's <tool_call> blocks turned into
    OpenAI tool_calls deltas. Content deltas are fed through the parser in
    order; everything else in each event (usage, ids, the model name, errors)
    is passed through as it was. A body without bridged tools is returned
    unchanged. A tool-trained model can also answer with a NATIVE tool_calls
    delta instead of the protocol; those are forwarded as they came,
    re-indexed onto one shared sequence."""
    if not bridged or not allowed:
        return text
    parser = ToolCallParser(allowed)
    out: list[str] = []
    call_index = -1
    native_map: dict[int, int] = {}
    finished = False
    saw_call = False
    for kind, value in _iter_events(text):
        if kind == "done":
            if not finished:
                tail = parser.close()
                out.extend(_emit(tail, call_index)[0])
                # the trailing events use the last call's index, which is fine:
                # only a call that opens here would need a new one
                out.append(_frame({"choices": [{"index": 0, "delta": {},
                                                "finish_reason": "tool_calls" if saw_call else "stop"}]}))
                finished = True
            out.append("data: [DONE]\n\n")
            continue
        event = value
        choices = event.get("choices") or []
        new_choices = []
        for choice in choices:
            delta = dict(choice.get("delta") or {})
            content = delta.pop("content", None)
            reasoning = delta.pop("reasoning", None) or delta.pop("reasoning_content", None)
            pieces = []
            if isinstance(content, str) and content:
                for kind2, item in parser.feed(content):
                    if kind2 == "text":
                        pieces.append(("text", item))
                    else:
                        call_index += 1
                        saw_call = True
                        pieces.append(("call", item.to_delta(call_index, first=True)))
            # A reasoning delta is passed through untouched, as its own frame
            # first, so the parser never sees it.
            if reasoning:
                new_choices.append({"index": choice.get("index", 0),
                                    "delta": {"reasoning_content": reasoning,
                                              "reasoning": reasoning},
                                    "finish_reason": None})
            for kind2, piece in pieces:
                if kind2 == "text":
                    new_choices.append({"index": choice.get("index", 0),
                                        "delta": {"content": piece}, "finish_reason": None})
                else:
                    new_choices.append({"index": choice.get("index", 0),
                                        "delta": {"tool_calls": [piece]}, "finish_reason": None})
            # A tool-trained model answers with a NATIVE tool_calls delta
            # instead of the text protocol. Dropped, the client sees "will
            # call the tool" with no call (found live, 2026-12-24: lane A of
            # the handoff). Forward the fragments as they came, re-indexed so
            # fragments of one upstream call stay one call for the client.
            forwarded = []
            for call in (delta.get("tool_calls") or []):
                if not isinstance(call, dict):
                    continue
                try:
                    up = 0 if call.get("index") is None else int(call["index"])
                except (TypeError, ValueError):
                    up = 0
                if up not in native_map:
                    call_index += 1
                    native_map[up] = call_index
                forwarded.append({**call, "index": native_map[up]})
            if forwarded:
                saw_call = True
                new_choices.append({"index": choice.get("index", 0),
                                    "delta": {"tool_calls": forwarded}, "finish_reason": None})
            finish = choice.get("finish_reason")
            if finish:
                # the model's own finish: anything still held back is resolved
                tail = parser.close()
                for kind2, piece in tail:
                    if kind2 == "text":
                        new_choices.append({"index": choice.get("index", 0),
                                            "delta": {"content": piece}, "finish_reason": None})
                    else:
                        call_index += 1
                        saw_call = True
                        new_choices.append({"index": choice.get("index", 0),
                                            "delta": {"tool_calls": [piece.to_delta(call_index, first=True)]},
                                            "finish_reason": None})
                new_choices.append({"index": choice.get("index", 0), "delta": {},
                                    "finish_reason": "tool_calls" if saw_call else finish})
                finished = True
        if new_choices or event.get("usage") or not choices:
            kept = {k: v for k, v in event.items() if k != "choices"}
            if new_choices:
                kept["choices"] = new_choices
            out.append(_frame(kept))
    if not finished:
        tail = parser.close()
        out.extend(_emit(tail, call_index)[0])
        out.append(_frame({"choices": [{"index": 0, "delta": {},
                                        "finish_reason": "tool_calls" if saw_call else "stop"}]}))
    return "".join(out)


def _emit(events: list[tuple[str, Any]], call_index: int) -> tuple[list[str], int]:
    frames: list[str] = []
    for kind, item in events:
        if kind == "text":
            frames.append(_frame({"choices": [{"index": 0, "delta": {"content": item},
                                              "finish_reason": None}]}))
        else:
            call_index += 1
            frames.append(_frame({"choices": [{"index": 0, "delta": {
                "tool_calls": [item.to_delta(call_index, first=True)]}, "finish_reason": None}]}))
    return frames, call_index
