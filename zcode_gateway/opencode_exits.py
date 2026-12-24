"""VpnExitAdapter: the generator's Psiphon / Surfshark pools seen through the
ExitPool surface OpenCode already uses.

The generator's tunnels are SOCKS-only (Psiphon runs with
DisableLocalHTTPProxy=True). Bun's fetch needs an HTTP proxy and Psiphon's
SOCKS listener does not answer a CONNECT handshake the way xray's does, so the
adapter runs a small local HTTP-to-SOCKS bridge per ready exit (port+9000) and
hands OpenCode the bridge port. The generator is reached lazily: it is built
on first signup and may be shut down under us."""
from __future__ import annotations

import select
import socket
import threading
import time
from typing import Any


class View:
    """A VPN exit in the shape the chat route reads: ``.ip`` is the ledger key,
    ``.port`` is the local HTTP-bridge port."""
    __slots__ = ("ip", "port", "region")

    def __init__(self, ip: str, port: int, region: str):
        self.ip, self.port, self.region = ip, port, region


def _socks_accepting(port: int) -> bool:
    """The pool marks an exit ready on `Tunnels count>0`, which arrives before
    the SOCKS listener is accepting and lingers a moment after it stops. Bun
    dialing into that gap gets a reset, so the port itself is the truth."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.5) as s:
            s.sendall(b"\x05\x01\x00")
            return s.recv(2) == b"\x05\x00"
    except OSError:
        return False


def _view(x, bridge_port: int) -> View:
    # vpn.Exit fills exit_ip once connected; before that the region is the key
    return View(x.exit_ip or x.region, bridge_port, x.region)


class _Bridge:
    """HTTP-CONNECT front for one SOCKS exit. One accept thread; one worker
    thread per client connection; shut down with the adapter."""

    def __init__(self, socks_port: int):
        self.socks_port = socks_port
        self._stop = threading.Event()
        self._srv = None
        self._threads: list[threading.Thread] = []
        self.port = 0

    def start(self) -> None:
        self._srv = socket.socket()
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(16)
        self.port = self._srv.getsockname()[1]
        t = threading.Thread(target=self._accept, daemon=True, name=f"oc-bridge-{self.socks_port}")
        t.start()
        self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except Exception:
            pass

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._srv.accept()
            except OSError:
                return
            t = threading.Thread(target=self._serve, args=(client,), daemon=True)
            t.start()
            self._threads.append(t)

    def _serve(self, client: socket.socket) -> None:
        try:
            req = b""
            while b"\r\n\r\n" not in req:
                chunk = client.recv(4096)
                if not chunk:
                    return
                req += chunk
                if len(req) > 16384:
                    return
            head = req.split(b"\r\n")[0].decode("latin-1")
            parts = head.split(" ")
            if len(parts) < 3 or parts[0] != "CONNECT":
                client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
                return
            hostport = parts[1]
            up = socket.create_connection(("127.0.0.1", self.socks_port), timeout=15)
            host, _, port = hostport.rpartition(":")
            port_no = int(port) if port.isdigit() else 443
            # SOCKS5, no auth, CONNECT by domain name
            up.sendall(b"\x05\x01\x00")
            if self._read(up, 2) != b"\x05\x00":
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n"); return
            hname = host.encode("idna")
            up.sendall(b"\x05\x01\x00\x03" + bytes([len(hname)]) + hname + port_no.to_bytes(2, "big"))
            rep = self._read(up, 4)
            if len(rep) != 4 or rep[1] != 0:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n"); return
            self._drain_bind_reply(up, rep[3])
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            self._relay(client, up)
        except Exception:
            try:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            except Exception:
                pass
        finally:
            try:
                client.close()
            except Exception:
                pass

    @staticmethod
    def _read(sock, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                return buf
            buf += chunk
        return buf

    @classmethod
    def _drain_bind_reply(cls, sock, atyp: int) -> None:
        """The server's bind address follows its reply; skip it."""
        if atyp == 1:
            cls._read(sock, 4 + 2)
        elif atyp == 4:
            cls._read(sock, 16 + 2)
        elif atyp == 3:
            n = cls._read(sock, 1)
            cls._read(sock, (n[0] if n else 0) + 2)

    @staticmethod
    def _relay(a: socket.socket, b: socket.socket) -> None:
        try:
            while True:
                r, _, _ = select.select([a, b], [], [], 120)
                if not r:
                    return
                for s in r:
                    data = s.recv(65536)
                    if not data:
                        return
                    (b if s is a else a).sendall(data)
        except Exception:
            pass
        finally:
            try:
                b.close()
            except Exception:
                pass


class VpnExitAdapter:
    """``vpn.ExitPool`` (Psiphon / Surfshark) seen as a Kilo-style exit source.

    The pool is reached through ``owner`` lazily: the generator may not exist
    yet when OpenCode is built, and it may be shut down under us."""

    def __init__(self, owner, attr: str, spend_s: int = 1800):
        self._owner = owner                 # callable -> object holding the pool
        self._attr = attr                   # "psiphon" | "surfshark"
        self._spend_s = spend_s
        self._spent: dict[str, float] = {}
        self._lock = threading.Lock()
        self._bridges: dict[tuple[str, int], _Bridge] = {}
        self._rr = 0                          # round-robin over a region's tunnels

    # ---- pool reachability ---------------------------------------------- #
    @property
    def attr(self) -> str:
        """Which generator pool this adapter reads: "psiphon" | "surfshark"."""
        return self._attr

    @property
    def pool(self):
        owner = self._owner() if callable(self._owner) else self._owner
        return getattr(owner, self._attr, None) if owner is not None else None

    @property
    def configured(self) -> bool:
        pool = self.pool
        return pool is not None and bool(pool.ready())

    def available(self) -> int:
        pool = self.pool
        return len(pool.ready()) if pool is not None else 0

    # ---- the ExitPool surface OpenCode uses ----------------------------- #
    def _live(self, now: float) -> list[View]:
        pool = self.pool
        if pool is None:
            return []
        out = []
        for x in pool.ready():
            if self._spent.get(x.exit_ip or x.region, 0) > now:
                continue
            if not _socks_accepting(x.port):
                continue                     # ready on paper, reconnecting in fact
            key = (x.region, x.port)
            bridge = self._bridges.get(key)
            if bridge is None or bridge.socks_port != x.port:
                bridge = _Bridge(x.port)
                bridge.start()
                self._bridges[key] = bridge
            out.append(_view(x, bridge.port))
        return out

    def pick(self, tried=None):
        """The next untried location's exit: prefer a live exit whose REGION
        was not tried in this request, so a refusal on one region moves the
        request to the next region's tunnel at once; an already-tried
        region is only reached as a fallback when no untried region is left.
        `tried` is a set of addresses (View.ip); the refused addresses are
        mapped back to their regions through the pool's exits."""
        tried = tried or set()
        with self._lock:
            now = time.time()
            live = self._live(now)
            pool = self.pool
            exits = pool.ready() if pool is not None else []
            # an exit whose address is not learned yet (exit_ip == "") is
            # never pickable: there is no address to park or to key a spend on
            known = {x.region for x in exits if x.exit_ip}
            # a refused address taints its whole region for this request
            refused_regions = {x.region for x in exits if (x.exit_ip or x.region) in tried}
            cands = [v for v in live if v.ip not in tried and v.region in known]
            free = [v for v in cands if v.region not in refused_regions]
            seq = free if free else cands
            if not seq:
                return None
            # first untried region in live order; within it, round-robin so
            # two tunnels in one region do not always resolve to the first
            region = seq[0].region
            tunnels = [v for v in seq if v.region == region]
            chosen = tunnels[self._rr % len(tunnels)]
            self._rr += 1
            return chosen

    def note_spent(self, key: str, pause_s: int | None = None) -> None:
        with self._lock:
            self._spent[key] = time.time() + (pause_s or self._spend_s)

    def note_down(self, key: str) -> None:
        self.note_spent(key, 300)

    def note_ok(self, key: str) -> None:
        with self._lock:
            self._spent.pop(key, None)

    def next_free_in(self) -> int:
        with self._lock:
            now = time.time()
            future = [t for t in self._spent.values() if t > now]
            return int(min(future) - now + .999) if future else 0

    def counts(self) -> dict:
        with self._lock:
            now = time.time()
            # the same filter _live() applies, so counts() and pick() can never
            # disagree (round 3, Gemini Carbon: a dead SOCKS port read as ready,
            # and ready then blocked the fresh-session retry in the route)
            live = [x for x in (self.pool.ready() if self.pool else [])
                    if _socks_accepting(x.port)]
            total = len(live)
            spent = sum(1 for x in live if self._spent.get(x.exit_ip or x.region, 0) > now)
            return {"total": total, "ready": max(0, total - spent), "spent": spent, "down": 0}

    def other_ready(self, ip: str) -> int:
        """How many live exits besides `ip` could answer right now."""
        with self._lock:
            return sum(1 for v in self._live(time.time()) if v.ip != ip)

    def close(self) -> None:
        with self._lock:
            for b in self._bridges.values():
                b.stop()
            self._bridges.clear()
