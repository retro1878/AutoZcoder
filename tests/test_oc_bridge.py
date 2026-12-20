"""The bridge's SOCKS5 handshake, against a fake SOCKS5 server on loopback."""
import socket
import threading

from zcode_gateway.opencode_exits import _Bridge


class FakeSocks(threading.Thread):
    """Accepts one SOCKS5 CONNECT and then echoes bytes back (a loopback echo)."""

    def __init__(self):
        super().__init__(daemon=True)
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(4)
        self.port = self.srv.getsockname()[1]
        self.seen = None

    def run(self):
        c, _ = self.srv.accept()
        # greet: VER NMETHODS METHODS
        hdr = c.recv(2)
        assert hdr == b"\x05\x01", hdr
        assert c.recv(1) == b"\x00"
        c.sendall(b"\x05\x00")
        # request
        req = c.recv(4)
        v, cmd, _, atyp = req
        assert (v, cmd, atyp) == (5, 1, 3), (v, cmd, atyp)
        n = c.recv(1)[0]
        self.seen = (c.recv(n).decode(), int.from_bytes(c.recv(2), "big"))
        c.sendall(b"\x05\x00\x00\x01" + socket.inet_aton("127.0.0.1") + (0).to_bytes(2, "big"))
        # echo whatever comes
        while True:
            d = c.recv(1024)
            if not d:
                return
            c.sendall(d)


def _connect_through(bridge_port, host, port):
    s = socket.create_connection(("127.0.0.1", bridge_port), timeout=5)
    s.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        buf += s.recv(1024)
    head, _, rest = buf.partition(b"\r\n\r\n")
    return s, head, rest


def test_bridge_connects_by_domain_and_relays():
    srv = FakeSocks(); srv.start()
    b = _Bridge(srv.port); b.start()
    try:
        s, head, _ = _connect_through(b.port, "opencode.ai", 443)
        assert head.startswith(b"HTTP/1.1 200"), head
        s.sendall(b"hello over the bridge")
        assert s.recv(64) == b"hello over the bridge"
        assert srv.seen == ("opencode.ai", 443)
        s.close()
    finally:
        b.stop(); srv.srv.close()


def test_bridge_refuses_non_connect():
    srv = FakeSocks(); srv.start()
    b = _Bridge(srv.port); b.start()
    try:
        s = socket.create_connection(("127.0.0.1", b.port), timeout=5)
        s.sendall(b"GET http://x/ HTTP/1.1\r\n\r\n")
        assert s.recv(64).startswith(b"HTTP/1.1 405")
    finally:
        b.stop(); srv.srv.close()


def test_bridge_502_when_socks_is_dead():
    dead = socket.socket(); dead.bind(("127.0.0.1", 0)); dead.listen(1)
    port = dead.getsockname()[1]; dead.close()        # nothing listens now
    b = _Bridge(port); b.start()
    try:
        s, head, _ = _connect_through(b.port, "opencode.ai", 443)
        assert head.startswith(b"HTTP/1.1 502"), head
    finally:
        b.stop()
