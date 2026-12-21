"""Talks to the Bun shim (opencode_shim.mjs) over one long-lived child process.

The shim exists because the tier reads the client's TLS/HTTP stack: the same
bytes from httpx answer 429 where from Bun they answer 200 (proven 2026-12-20).
"""
from __future__ import annotations

import asyncio
import json
import shutil
import time
from pathlib import Path
from typing import Any

SHIM = Path(__file__).with_name("opencode_shim.mjs")
# Bun is not on PATH on the gateway box; the installer puts it here.
BUN_CANDIDATES = ("/root/.bun/bin/bun", "bun", "bun.exe")


def bun_path() -> str | None:
    for candidate in BUN_CANDIDATES:
        found = shutil.which(candidate)
        if found:
            return found
    return None


class ShimUnavailable(RuntimeError):
    """Bun could not be started (not installed, or the shim exited)."""


class ClientCancelled(Exception):
    """The caller went away while the upstream was still answering; the
    upstream request was aborted so its allowance is not spent on nobody."""


class Shim:
    """One child process; requests are serialised through it."""

    def __init__(self, timeout_s: float = 300.0) -> None:
        self.timeout_s = timeout_s
        self._proc: asyncio.subprocess.Process | None = None
        self._id = 0
        self._lock = asyncio.Lock()

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(self) -> None:
        bun = bun_path()
        if bun is None:
            raise ShimUnavailable("bun is not installed (expected /root/.bun/bin/bun)")
        if not SHIM.is_file():
            raise ShimUnavailable(f"shim missing: {SHIM}")
        self._proc = await asyncio.create_subprocess_exec(
            bun, "run", str(SHIM),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)

    async def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
            proc.terminate()
        except Exception:
            pass
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    async def post(self, url: str, headers: dict[str, str], body: str,
                   port: int | None, cancelled=None) -> tuple[int, str, int]:
        """(status, text, retry_after_s). Raises ShimUnavailable on a failure,
        ClientCancelled when `cancelled()` (an async callable) turns true
        before the answer lands."""
        async with self._lock:
            if not self.running:
                await self.start()
            assert self._proc is not None and self._proc.stdin and self._proc.stdout
            self._id += 1
            rid = self._id
            msg = json.dumps({"id": rid, "port": port, "url": url,
                              "headers": headers, "body": body})
            try:
                self._proc.stdin.write(msg.encode() + b"\n")
                await self._proc.stdin.drain()
                line = await self._read_line(rid, cancelled)
            except (asyncio.TimeoutError, OSError, ValueError) as exc:
                await self.stop()
                raise ShimUnavailable(f"shim: {type(exc).__name__}") from exc
            if not line:
                await self.stop()
                raise ShimUnavailable("shim exited")
            try:
                out: dict[str, Any] = json.loads(line)
            except ValueError as exc:
                raise ShimUnavailable("shim sent a bad line") from exc
            if out.get("error"):
                raise ShimUnavailable(str(out["error"]))
            return (int(out.get("status") or 0), str(out.get("body") or ""),
                    int(out.get("retryAfter") or 0))

    async def _read_line(self, rid: int, cancelled) -> bytes:
        """One reply line, or ClientCancelled if the caller hangs up first.
        An aborted request's reply still arrives (`aborted: true`); it is read
        here so it can never be mistaken for the next request's answer."""
        if cancelled is None:
            return await asyncio.wait_for(self._proc.stdout.readline(), self.timeout_s)
        deadline = time.monotonic() + self.timeout_s
        while True:
            read = asyncio.ensure_future(self._proc.stdout.readline())
            try:
                while not read.done() and time.monotonic() < deadline:
                    if await cancelled():
                        self._proc.stdin.write(json.dumps({"abort": rid}).encode() + b"\n")
                        await self._proc.stdin.drain()
                        await asyncio.wait_for(read, 10)        # swallow the aborted reply
                        raise ClientCancelled()
                    await asyncio.wait({read}, timeout=0.25)
                if read.done():
                    return read.result()
                raise asyncio.TimeoutError()
            finally:
                if not read.done():
                    read.cancel()
