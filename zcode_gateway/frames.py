"""Incremental SSE frame assembly: whole frames out, arbitrary chunks in."""
from __future__ import annotations

import json
import re as _re

from .upstream import iter_sse_events

_FRAME_END = _re.compile(r"\r\n\r\n|\n\n|\r\r")


class SseFrameSplitter:
    """Feed it upstream chunks (bytes or str, cut anywhere); it yields the
    parsed events of every complete frame, keeping any trailing partial frame
    for the next feed. Frame boundaries are the same three separators
    `iter_sse_events` splits on, so one definition for the whole codebase.

    Almost every chunk the translator hands out is one single-line
    `data: {...}\\n\\n` frame. That case takes a fast path — one find, one
    slice, one json.loads — because the general path re-splits the text
    through three regex passes and costs about twice as much per token."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, chunk) -> None:
        self._buf += chunk if isinstance(chunk, (bytes, bytearray)) else str(chunk).encode("utf-8")

    def events(self) -> list:
        buf = self._buf
        if buf.endswith(b"\n\n") and b"\n" not in buf[:-2]:
            # exactly one complete single-line frame
            if buf.startswith(b"data: ") and not buf.startswith(b"data: [DONE]"):
                try:
                    event = json.loads(buf[6:-2])
                except ValueError:
                    pass
                else:
                    if isinstance(event, dict):
                        buf.clear()
                        return [event]
            elif buf.startswith(b"data: [DONE]\n\n"):
                buf.clear()
                return ["[DONE]"]
        if not buf:
            return []
        # general path: any other shape (multi-frame, CRLF, multi-line data,
        # a partial tail) goes through the one parser that handles them all
        text = buf.decode("utf-8", "replace")
        end = 0
        for m in _FRAME_END.finditer(text):
            end = m.end()
        if not end:
            return []
        events = iter_sse_events(text[:end])
        del buf[:len(text[:end].encode("utf-8"))]
        return events

    def clear(self) -> None:
        self._buf = bytearray()
