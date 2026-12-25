"""Incremental SSE frame assembly: whole frames out, arbitrary chunks in."""
from __future__ import annotations

from typing import Any

import re as _re

from .upstream import iter_sse_events

_FRAME_END = _re.compile(r"\r\n\r\n|\n\n|\r\r")


class SseFrameSplitter:
    """Feed it upstream chunks (bytes or str, cut anywhere); it yields the
    parsed events of every complete frame, keeping any trailing partial frame
    for the next feed. Frame boundaries are the same three separators
    `iter_sse_events` splits on, so one definition for the whole codebase."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, chunk) -> None:
        self._buf += chunk if isinstance(chunk, (bytes, bytearray)) else str(chunk).encode("utf-8")

    def events(self) -> list:
        text = self._buf.decode("utf-8", "replace")
        end = 0
        for m in _FRAME_END.finditer(text):
            end = m.end()
        if not end:
            return []
        events = iter_sse_events(text[:end])
        del self._buf[:len(text[:end].encode("utf-8"))]
        return events

    def clear(self) -> None:
        self._buf = bytearray()
