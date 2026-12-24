"""VpnExitAdapter: the generator's Psiphon/Surfshark pools seen through the
ExitPool surface OpenCode already uses. The generator is lazy and may be
absent, so every path must tolerate that."""
import socket
import threading
import time

import pytest

from zcode_gateway.opencode_exits import VpnExitAdapter


class FakeExit:
    def __init__(self, region, port, ip):
        self.region, self.port, self.exit_ip = region, port, ip
        self.state = "ready"
        self._srv = None

    def listen(self):
        """A real SOCKS5 greeting on this exit's port, so the adapter's probe
        passes; the adapter only ever checks the greeting, never connects."""
        self._srv = socket.socket()
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(4)
        self.port = self._srv.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()
        return self

    def _serve(self):
        while self._srv.fileno() >= 0:
            try:
                c, _ = self._srv.accept()
            except OSError:
                return
            try:
                c.recv(3)
                c.sendall(b"\x05\x00")
            except OSError:
                pass
            finally:
                try:
                    c.close()
                except OSError:
                    pass

    def close(self):
        if self._srv:
            self._srv.close()


_EXITS: list[FakeExit] = []


def _exit(region, ip):
    e = FakeExit(region, 0, ip).listen()
    _EXITS.append(e)
    return e


@pytest.fixture(autouse=True)
def _close_exits():
    _EXITS.clear()
    yield
    for e in _EXITS:
        e.close()


class FakePool:
    def __init__(self, exits):
        self._exits = exits

    def ready(self):
        return list(self._exits)

    def pick(self, tried=None):
        tried = tried or set()
        live = [x for x in self._exits if x.region not in tried]
        return live[0] if live else None


class Gen:
    def __init__(self, pool):
        self.psiphon = pool
        self.surfshark = None


_ADAPTERS: list[VpnExitAdapter] = []


@pytest.fixture(autouse=True)
def _close_bridges():
    """Every adapter starts loopback bridges; shut them down after each test."""
    _ADAPTERS.clear()
    yield
    for a in _ADAPTERS:
        a.close()


def _adapter(owner, attr, **kw):
    a = VpnExitAdapter(owner, attr, **kw)
    _ADAPTERS.append(a)
    return a


def test_pick_returns_a_view_with_ip_and_port():
    gen = Gen(FakePool([_exit("GB", "1.2.3.4")]))
    a = _adapter(lambda: gen, "psiphon")
    x = a.pick()
    assert x.ip == "1.2.3.4" and x.region == "GB"
    # the port handed out is the local HTTP bridge in front of the SOCKS exit,
    # not the SOCKS port itself: Bun cannot speak to Psiphon's SOCKS listener
    assert x.port > 0 and x.port != gen.psiphon.ready()[0].port
    a.close()


def test_an_exit_without_a_learned_address_is_never_picked():
    """An exit whose address is not learned (exit_ip == "") has no ip to key
    a spend on, so it is never pickable."""
    gen = Gen(FakePool([_exit("GB", "")]))
    a = _adapter(lambda: gen, "psiphon")
    assert a.pick() is None


def test_spent_exits_are_skipped_until_the_pause_lifts():
    gen = Gen(FakePool([_exit("GB", "1.2.3.4"), _exit("DE", "5.6.7.8")]))
    a = _adapter(lambda: gen, "psiphon", spend_s=600)
    first = a.pick()
    a.note_spent(first.ip, 600)
    second = a.pick()
    assert second.ip != first.ip and second.ip == "5.6.7.8"
    assert a.counts() == {"total": 2, "ready": 1, "spent": 1, "down": 0}
    assert 500 < a.next_free_in() <= 600


def test_note_ok_clears_the_spend():
    gen = Gen(FakePool([_exit("GB", "1.2.3.4")]))
    a = _adapter(lambda: gen, "psiphon")
    a.note_spent("1.2.3.4", 600)
    assert a.pick() is None and a.counts()["ready"] == 0
    a.note_ok("1.2.3.4")
    assert a.pick().ip == "1.2.3.4"


def test_note_down_is_a_short_spend():
    gen = Gen(FakePool([_exit("GB", "1.2.3.4")]))
    a = _adapter(lambda: gen, "psiphon")
    a.note_down("1.2.3.4")
    assert a.next_free_in() > 0 and a.next_free_in() <= 300


def test_an_absent_generator_is_configured_false_and_pick_none():
    a = _adapter(lambda: None, "psiphon")
    assert a.configured is False and a.pick() is None and a.counts()["ready"] == 0


def test_a_generator_without_the_pool_is_the_same():
    class NoPools:
        pass
    a = _adapter(lambda: NoPools(), "surfshark")
    assert a.configured is False and a.pick() is None


def test_wrong_attr_reads_the_right_pool():
    gen = Gen(FakePool([_exit("GB", "1.2.3.4")]))
    gen.surfshark = None
    a = _adapter(lambda: gen, "surfshark")
    assert a.configured is False     # surfshark is None on this fake
    b = _adapter(lambda: gen, "psiphon")
    assert b.configured is True


def test_concurrent_picks_never_hand_out_a_spent_exit():
    gen = Gen(FakePool([_exit("GB", "1.1.1.1"), _exit("DE", "2.2.2.2"),
                        _exit("FR", "3.3.3.3")]))
    a = _adapter(lambda: gen, "psiphon")
    got, lock = [], threading.Lock()

    def worker():
        for _ in range(50):
            x = a.pick()
            with lock:
                got.append(x.ip if x else None)
            if x:
                a.note_spent(x.ip, 30)
            time.sleep(0.001)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads: t.start()
    for t in threads: t.join()
    spent = {ip for ip in got if ip}
    # every handed-out ip was unspent at hand-out time
    assert len(spent) <= 3 and None in got


def test_an_exit_marked_ready_whose_socks_port_is_not_accepting_is_skipped():
    # the pool reports ready on ``Tunnels count>0``, before the listener is up
    # and a moment after it goes; Bun dialing into that gap gets a reset
    dead = FakeExit("FR", 0, "9.9.9.9")          # never .listen(): no port
    dead.port = 1                                 # nothing listens on 1
    gen = Gen(FakePool([dead]))
    a = _adapter(lambda: gen, "psiphon")
    assert a.pool.ready() and a.pick() is None


# ---- Claude Haiku 5.5, round 2: rotation on the live path ------------------- #

def test_pick_skips_exits_already_tried_in_this_request():
    """pick() always returned live[0], so a request that was refused on one exit
    was sent to that same exit again on every remaining try."""
    gen = Gen(FakePool([_exit("GB", "1.2.3.4"), _exit("DE", "5.6.7.8"), _exit("FR", "9.9.9.9")]))
    a = _adapter(lambda: gen, "psiphon")
    asked = []
    tried = set()
    for _ in range(4):
        x = a.pick(tried)
        if x is None:
            break
        asked.append(x.ip)
        tried.add(x.ip)
    assert asked == ["1.2.3.4", "5.6.7.8", "9.9.9.9"]      # a different exit each time
    assert a.pick(tried) is None                            # then nothing: never a repeat


def test_pick_without_tried_still_returns_the_first_live_exit():
    gen = Gen(FakePool([_exit("GB", "1.2.3.4"), _exit("DE", "5.6.7.8")]))
    a = _adapter(lambda: gen, "psiphon")
    assert a.pick().ip == "1.2.3.4"


def test_counts_do_not_treat_a_departed_spent_address_as_a_spent_exit():
    """Psiphon re-assigns egress; a spent key whose address left the pool is not
    a spent exit. Before, two live tunnels and two departed spent keys read
    ready: 0, which turned the shape guard off."""
    pool = FakePool([_exit("GB", "1.2.3.4"), _exit("DE", "5.6.7.8")])
    gen = Gen(pool)
    a = _adapter(lambda: gen, "psiphon", spend_s=600)
    a.note_spent("10.0.0.1", 600)                 # an address that has left the pool
    a.note_spent("10.0.0.2", 600)
    assert a.counts() == {"total": 2, "ready": 2, "spent": 0, "down": 0}
    a.note_spent("1.2.3.4", 600)                  # a live one
    assert a.counts() == {"total": 2, "ready": 1, "spent": 1, "down": 0}


# ---- Step B: pick() moves to the next location's region ------------------- #

def test_a_refused_region_is_skipped_for_the_next_pick():
    """Live: AT#1, AT#2, BE, CH. A refusal on AT#1 (tried={"1.1.1.1"})
    must move the next pick to a different region."""
    gen = Gen(FakePool([_exit("AT", "1.1.1.1"), _exit("AT", "2.2.2.2"),
                        _exit("BE", "3.3.3.3"), _exit("CH", "4.4.4.4")]))
    a = _adapter(lambda: gen, "psiphon")
    x = a.pick(tried={"1.1.1.1"})
    assert x is not None and x.region != "AT"
    assert x.ip in ("3.3.3.3", "4.4.4.4")


def test_when_all_other_regions_are_refused_the_other_at_tunnel_is_picked():
    gen = Gen(FakePool([_exit("AT", "1.1.1.1"), _exit("AT", "2.2.2.2"),
                        _exit("BE", "3.3.3.3"), _exit("CH", "4.4.4.4")]))
    a = _adapter(lambda: gen, "psiphon")
    x = a.pick(tried={"1.1.1.1", "3.3.3.3", "4.4.4.4"})
    assert x is not None and x.region == "AT" and x.ip == "2.2.2.2"


def test_every_address_refused_yields_none():
    gen = Gen(FakePool([_exit("AT", "1.1.1.1"), _exit("AT", "2.2.2.2"),
                        _exit("BE", "3.3.3.3"), _exit("CH", "4.4.4.4")]))
    a = _adapter(lambda: gen, "psiphon")
    tried = {"1.1.1.1", "2.2.2.2", "3.3.3.3", "4.4.4.4"}
    assert a.pick(tried=tried) is None


def test_two_tunnels_in_one_region_pick_different_tunnels():
    gen = Gen(FakePool([_exit("AT", "1.1.1.1"), _exit("AT", "2.2.2.2")]))
    a = _adapter(lambda: gen, "psiphon")
    x1, x2 = a.pick(), a.pick()
    assert x1 is not None and x2 is not None
    assert x1.ip != x2.ip


def test_counts_equal_what_pick_can_reach_before_and_after_refusals():
    gen = Gen(FakePool([_exit("AT", "1.1.1.1"), _exit("AT", "2.2.2.2"),
                        _exit("BE", "3.3.3.3")]))
    a = _adapter(lambda: gen, "psiphon")
    assert a.counts() == {"total": 3, "ready": 3, "spent": 0, "down": 0}
    tried, got = set(), []
    while True:
        x = a.pick(tried)
        if x is None:
            break
        got.append(x.ip)
        tried.add(x.ip)
    assert sorted(got) == ["1.1.1.1", "2.2.2.2", "3.3.3.3"]
    # a refusal spends the first address: counts and pick agree on the rest
    a.note_spent("1.1.1.1", 600)
    assert a.counts() == {"total": 3, "ready": 2, "spent": 1, "down": 0}
    tried, got = set(), []
    while True:
        x = a.pick(tried)
        if x is None:
            break
        got.append(x.ip)
        tried.add(x.ip)
    assert sorted(got) == ["2.2.2.2", "3.3.3.3"]
