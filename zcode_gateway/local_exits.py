"""Local SOCKS exits published by an external tool (zc-xray) through a manifest.

The gateway never starts, stops or rewrites these exits: zc-xray-refresh owns
them and writes a JSON list of {"port", "exit_ip", "protocol", "latency_s"}.
This module only reads that list, hands one exit to each signup after checking
it end to end, and records which exit addresses were spent.

The spent ledger is keyed by exit IP, not by port: zc-xray maps fresh exits
onto the same ports at each refresh, so a port says nothing about the address
a signup came from. zc-xray reads the ledger to retire spent addresses.
"""
from __future__ import annotations

import json
import logging
import os
import random
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

from .process_env import external_process_env

log = logging.getLogger(__name__)

LEDGER = "zc_xray_used.json"
# Touching this file asks for a refresh: a root systemd path unit watches it and
# starts the refresh service, so the gateway never needs root itself.
REFRESH_REQUEST = "zc-xray-refresh.request"
CHECK_URL = "https://zcode.z.ai/auth"
DOWN_SECONDS = 600          # an exit that failed its check sits out this long


def _check_exit(port: int, timeout: float = 8.0) -> bool:
    """True when a real HTTPS request to z.ai gets an answer through the exit.
    A TCP connect to 127.0.0.1 would only prove xray is listening."""
    import httpx
    try:
        with httpx.Client(proxy=f"socks5://127.0.0.1:{port}", timeout=timeout,
                          follow_redirects=False) as client:
            return client.get(CHECK_URL).status_code < 500
    except Exception:
        return False


def _listening(port: int, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


class LocalExitPool:
    def __init__(self, manifest: str | os.PathLike | None, data_dir: Path,
                 check: Callable[[int], bool] = _check_exit, refresh_unit: str = "") -> None:
        self.manifest = Path(manifest) if manifest else None
        self.ledger = Path(data_dir) / LEDGER
        self.request_file = Path(data_dir) / REFRESH_REQUEST
        self.refresh_unit = refresh_unit
        # ips -> {ip: country code}; the manager plugs in proxy_pool.countries_for
        self.country_of: Callable[[list[str]], dict] | None = None
        self._check = check
        self._lock = threading.Lock()
        self._down: dict[str, float] = {}
        self._claimed: set[str] = set()       # exits being checked for a signup right now
        self.last_rejections: list[str] = []

    # ---- reading ------------------------------------------------------------
    def configured(self) -> bool:
        return bool(self.manifest) and self.manifest.is_file()

    def exits(self) -> list[dict]:
        if not self.configured():
            return []
        try:
            rows = json.loads(self.manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        out = []
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and isinstance(row.get("port"), int) and row.get("exit_ip"):
                out.append({"port": row["port"], "exit_ip": str(row["exit_ip"]),
                            "protocol": str(row.get("protocol") or ""),
                            "latency_s": row.get("latency_s")})
        return out

    def used(self) -> dict[str, float]:
        try:
            data = json.loads(self.ledger.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _is_down(self, ip: str) -> bool:
        until = self._down.get(ip, 0)
        return until > time.time()

    def ready(self) -> list[dict]:
        used = self.used()
        return [e for e in self.exits() if e["exit_ip"] not in used and not self._is_down(e["exit_ip"])]

    # ---- handing out --------------------------------------------------------
    def mark_used(self, ip: str) -> None:
        with self._lock:
            used = self.used()
            used[ip] = time.time()
            fd, tmp = tempfile.mkstemp(prefix=LEDGER + ".", dir=self.ledger.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(used, f)
                os.replace(tmp, self.ledger)
            finally:
                Path(tmp).unlink(missing_ok=True)

    def release(self, ip: str) -> None:
        """Undo mark_used for an exit whose signup never started."""
        with self._lock:
            used = self.used()
            if used.pop(ip, None) is None:
                return
            fd, tmp = tempfile.mkstemp(prefix=LEDGER + ".", dir=self.ledger.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(used, f)
                os.replace(tmp, self.ledger)
            finally:
                Path(tmp).unlink(missing_ok=True)

    def take(self, prefer_ip: str = "", accept: Callable[[str], tuple] | None = None) -> dict | None:
        """Check and spend one ready exit, `prefer_ip` first; None if none passes.
        An exit that fails its check is skipped for DOWN_SECONDS. `accept(exit_ip)` ->
        (ok, reason) is an extra gate for this pick only (the run's AbuseIPDB check)."""
        ready = self.ready()
        random.shuffle(ready)
        ready.sort(key=lambda e: e["exit_ip"] != prefer_ip)
        rejections = []
        for exit_ in ready:
            ip = exit_["exit_ip"]
            # reserve it first: concurrent signups must never share one exit
            with self._lock:
                if ip in self._claimed or ip in self.used():
                    continue
                self._claimed.add(ip)
            try:
                if accept is not None:
                    ok, why = accept(ip)
                    if not ok:
                        rejections.append(f"{ip}: {why}")
                        continue
                if self._check(exit_["port"]):
                    self.mark_used(ip)
                    return exit_
                log.warning("zc-xray exit %s (port %s) failed its check; skipping it for %d min",
                            ip, exit_["port"], DOWN_SECONDS // 60)
                self._down[ip] = time.time() + DOWN_SECONDS
            finally:
                with self._lock:
                    self._claimed.discard(ip)
        self.last_rejections = rejections
        return None

    # ---- manual refresh -----------------------------------------------------
    def refresh_state(self) -> dict | None:
        """The refresh service as systemd reports it (readable without root);
        None when no unit is configured or this is not a systemd host."""
        if not self.refresh_unit or not sys.platform.startswith("linux"):
            return None
        try:
            out = subprocess.run(
                ["systemctl", "show", self.refresh_unit, "--timestamp=unix",
                 "-p", "ActiveState,Result,ExecMainStartTimestamp,ExecMainExitTimestamp"],
                # the frozen binary's LD_LIBRARY_PATH would break system tools
                capture_output=True, text=True, timeout=5, env=external_process_env()).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        kv = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)

        def ts(key):
            v = kv.get(key, "").lstrip("@").strip()
            return float(v) if v.isdigit() else None

        return {"running": kv.get("ActiveState") in ("activating", "active", "reloading"),
                "result": kv.get("Result", ""), "started_at": ts("ExecMainStartTimestamp"),
                "finished_at": ts("ExecMainExitTimestamp")}

    def request_refresh(self) -> dict:
        state = self.refresh_state()
        if state is None:
            return {"error": "Manual refresh is not set up on this host "
                             "(generator.local_exits_refresh_unit)."}
        if state["running"]:
            return {"error": "A refresh is already running."}
        self.request_file.write_text(f"{time.time()}\n", encoding="utf-8")
        return {"requested": True}

    def refresh_log(self, lines: int = 60) -> list[str]:
        if not self.manifest:
            return []
        try:
            text = (self.manifest.parent / "refresh.log").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        return [l for l in text.splitlines() if "dropping a vless config" not in l][-lines:]

    # ---- reporting ----------------------------------------------------------
    def unavailable(self) -> str:
        if not self.manifest:
            return "zc-xray exits are not configured (generator.local_exits_manifest)."
        if not self.manifest.is_file():
            return f"zc-xray manifest {self.manifest} is missing; has zc-xray-refresh run?"
        exits = self.exits()
        if not exits:
            return "The zc-xray manifest lists no exits."
        if self.last_rejections and self.ready():
            return ("No ready zc-xray exit matched this run's rules: "
                    + "; ".join(self.last_rejections[:5]))
        used = self.used()
        n_used = sum(e["exit_ip"] in used for e in exits)
        n_down = sum(self._is_down(e["exit_ip"]) for e in exits if e["exit_ip"] not in used)
        return (f"No zc-xray exit is ready: {n_used} of {len(exits)} already served a signup, "
                f"{n_down} failed their check. The next zc-xray refresh brings fresh exits.")

    def status(self) -> dict:
        if not self.configured():
            return {"configured": False, "reason": self.unavailable(), "exits": []}
        used = self.used()
        rows = []
        exits = self.exits()
        try:
            countries = self.country_of([e["exit_ip"] for e in exits]) if self.country_of else {}
        except Exception:
            log.warning("zc-xray country lookup failed", exc_info=True)
            countries = {}
        for e in exits:
            ip = e["exit_ip"]
            state = ("used" if ip in used else "down" if self._is_down(ip)
                     else "ready" if _listening(e["port"]) else "not listening")
            rows.append({**e, "state": state, "used_at": used.get(ip), "country": countries.get(ip, "")})
        return {
            "configured": True,
            "refresh": self.refresh_state(),
            "log": self.refresh_log(),
            "manifest": str(self.manifest),
            "refreshed_at": self.manifest.stat().st_mtime,
            "ready": sum(r["state"] == "ready" for r in rows),
            "total": len(rows),
            "exits": rows,
        }
