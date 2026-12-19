"""Notification center: bounded in-memory event bus for the dashboard.

Every operational signal worth a human's attention (token expiring, pool
empty, edge block, relay cooled, generator failure) used to live and die in
a log line. This bus collects them with severity + category so the dashboard
bell and the Notifications panel can show what happened while the user wasn't
watching.

Design constraints:
  * writes come from ANY thread (generator workers, watchdogs) — only
    deque.append, which is atomic under the GIL;
  * bounded: oldest events fall off (a personal tool does not need a DB
    table of notifications);
  * ids are monotonic so the UI can poll with ?since=<last_id>.

With a webhook configured (notify.webhook_url) every event is also POSTed
there, off the calling thread: a slow or dead webhook must never stall a
request, a worker, or the dedupe path above.
"""
from __future__ import annotations

import json
import itertools
import os
import queue
import threading
import time
from collections import deque

_LEVELS = ("info", "success", "warning", "error")
_LEVEL_RANK = {"info": 0, "success": 1, "warning": 2, "error": 3}

# dedupe windows per (category, message-shape): a condition that fires every
# poll cycle must not flood the bell — identical events inside the window
# bump `count` on the existing entry instead of appending a new one
_DEDUPE_S = {
    "pool_empty": 300,
    "edge_block": 120,
    "relay_cooled": 300,
    "token_expiring": 3600,
    "account_dead": 0,
    # worker events repeat across the fleet in the same minute (8 workers x
    # the same IP lockout); bump count instead of flooding the bell
    "generator": 300,
    "update": 0,
    "quota": 60,
    "fingerprint_drift": 600,
    "zcode_release": 21600,
    "default": 60,
}


class NotificationCenter:
    def __init__(self, capacity: int = 200, *, post=None) -> None:
        self._events: deque[dict] = deque(maxlen=capacity)
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        # webhook delivery: a small queue drained by one daemon thread
        self._webhook_url = ""
        self._webhook_min_level = "warning"
        self._post = post or _post_json
        self._outbox: queue.Queue = queue.Queue(maxsize=100)
        self._delivery_failures = 0
        self._thread: threading.Thread | None = None

    def configure_webhook(self, url: str, min_level: str = "warning") -> None:
        """Point bell events at a webhook. Empty url switches delivery off.
        `min_level` filters what is sent (never what the bell shows)."""
        self._webhook_url = (url or "").strip()
        self._webhook_min_level = min_level if min_level in _LEVELS else "warning"
        if self._webhook_url and self._thread is None:
            self._thread = threading.Thread(target=self._deliver_loop, daemon=True,
                                            name="notify-webhook")
            self._thread.start()

    def _deliver_loop(self) -> None:
        while True:
            try:
                payload = self._outbox.get()
                if payload is None:
                    return
                url = self._webhook_url
                if url:
                    self._post(url, payload)
            except Exception:
                self._delivery_failures += 1
            finally:
                try:
                    self._outbox.task_done()
                except ValueError:
                    pass

    def deliver(self, title: str, message: str, level: str = "info") -> bool:
        """Send one message out of band (status ticks, the test button).
        Returns False when no webhook is configured or the outbox is full."""
        if not self._webhook_url:
            return False
        return self._enqueue({"title": str(title)[:80], "message": str(message)[:300],
                              "level": level if level in _LEVELS else "info",
                              "source": "zcode-gateway"})

    def _enqueue(self, payload: dict) -> bool:
        try:
            self._outbox.put_nowait(payload)
            return True
        except queue.Full:
            return False

    def emit(self, category: str, message: str, level: str = "info",
             data: dict | None = None) -> int:
        """Record an event. Thread-safe; never raises."""
        try:
            with self._lock:
                window = _DEDUPE_S.get(category, _DEDUPE_S["default"])
                if window:
                    key = (category, message)
                    now = time.time()
                    for e in reversed(self._events):
                        if now - e["ts"] > window:
                            # Dedupe bumps timestamps without reordering entries.
                            continue
                        if (e["category"], e["message"]) == key:
                            e["count"] += 1
                            e["ts"] = now
                            e["level"] = level
                            # a repeat inside the window is not news: the bell
                            # bumps the entry and the webhook stays quiet
                            return e["id"]
                eid = next(self._ids)
                self._events.append({
                    "id": eid,
                    "ts": time.time(),
                    "category": category,
                    "level": level if level in _LEVELS else "info",
                    "message": str(message)[:300],
                    "data": data or {},
                    "count": 1,
                })
                event = dict(self._events[-1])
            # outside the lock: the webhook thread must never wait on the bell
            if (self._webhook_url
                    and _LEVEL_RANK.get(event["level"], 0) >= _LEVEL_RANK[self._webhook_min_level]):
                self._enqueue({"title": event["category"].replace("_", " "),
                               "message": event["message"], "level": event["level"],
                               "category": event["category"], "count": event["count"],
                               "source": "zcode-gateway"})
                return eid
        except Exception:
            return 0

    def list(self, since_id: int = 0, limit: int = 100) -> list[dict]:
        """Events with id > since_id, oldest first."""
        with self._lock:
            return [dict(e) for e in self._events if e["id"] > since_id][-limit:]

    def unread_state(self) -> dict:
        """Bell state: total + counts by level of the last 24h."""
        cutoff = time.time() - 86400
        with self._lock:
            recent = [e for e in self._events if e["ts"] >= cutoff]
        return {
            "total_24h": len(recent),
            "errors_24h": sum(1 for e in recent if e["level"] == "error"),
            "warnings_24h": sum(1 for e in recent if e["level"] == "warning"),
            "last": ({"id": recent[-1]["id"], "message": recent[-1]["message"],
                      "level": recent[-1]["level"], "ts": recent[-1]["ts"]}
                     if recent else None),
        }

    def clear(self) -> None:
        with self._lock:
            self._events.clear()


def _post_json(url: str, payload: dict) -> None:
    """POST one JSON body with a short timeout. Raises on any failure so the
    delivery thread can count it; the caller never sees the exception."""
    import urllib.request
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": "zcode-gateway"})
    with urllib.request.urlopen(req, timeout=8) as resp:
        resp.read(1 << 16)
