"""The same 429 that spends an exit also answers the likeness and TLS
refusals, and those are not per address. If every exit refuses within one
minute the request is what changed; spending them then parks good exits for
an hour behind a body-shape regression."""
import json

import pytest

from zcode_gateway.config import OpenCodeConfig
from zcode_gateway.kilo import ExitPool
from zcode_gateway.opencode import OpenCode

EXITS = [{"exit_ip": f"10.0.0.{i}", "port": 20000 + i} for i in range(1, 4)]


class Bell:
    def __init__(self):
        self.events = []

    # same parameter order as NotificationCenter.emit, so a drift in the real
    # signature cannot hide behind a fake
    def emit(self, category, message, level="info"):
        self.events.append((category, level, message))


def _oc(tmp_path, exits=EXITS):
    manifest = tmp_path / "selected.json"
    manifest.write_text(json.dumps(exits), encoding="utf-8")
    pool = ExitPool(manifest, tmp_path, ledger="opencode_exits.json")
    bell = Bell()
    return OpenCode(OpenCodeConfig(rotate_exits=True), exits=pool, notifications=bell,
                    directory="/srv/app"), pool, bell


# ---- the guard ---------------------------------------------------------------- #
#
# A refusal is HELD, not spent at once: until the other exits have answered in
# the same minute it is not known whether this is an ordinary spent address or
# a request-shape fault. So after N-1 refusals of N exits nothing is spent yet;
# the Nth refusal decides.


def test_all_exits_refusing_at_once_is_a_shape_fault_and_spends_nothing(tmp_path):
    oc, pool, bell = _oc(tmp_path)
    for x in EXITS:
        oc.note_limit(x["exit_ip"], 3600)
    # not one exit was parked: the addresses were never the problem
    assert pool.counts()["spent"] == 0 and pool.next_free_in() == 0
    faults = [e for e in bell.events if e[0] == "opencode_shape_fault"]
    assert len(faults) == 1 and faults[0][1] == "error"
    assert "request shape" in faults[0][2]
    assert not [e for e in bell.events if e[0] == "opencode_allowance"]


def test_a_held_refusal_is_committed_once_the_minute_passes_without_a_fault(tmp_path, monkeypatch):
    """One exit refused, the others stayed quiet: it was a real spent address."""
    import zcode_gateway.opencode as ocmod
    oc, pool, bell = _oc(tmp_path)
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(ocmod.time, "time", lambda: clock["t"])
    oc.note_limit("10.0.0.1", 3600)
    assert pool.counts()["spent"] == 0                 # held, verdict pending
    clock["t"] += 61
    oc.note_limit("10.0.0.2", 3600)                    # first hold has outlived the window
    assert pool.counts()["spent"] == 1                 # committed: an ordinary spend
    assert pool.next_free_in() > 3500
    assert not [e for e in bell.events if e[0] == "opencode_shape_fault"]


def test_a_success_commits_the_held_refusals(tmp_path):
    """An answer came through: the held refusals were real spent addresses."""
    oc, pool, bell = _oc(tmp_path)
    oc.note_limit("10.0.0.1", 3600)
    oc.note_limit("10.0.0.2", 3600)
    assert pool.counts()["spent"] == 0
    oc.note_success("10.0.0.3")
    assert pool.counts()["spent"] == 2
    assert not [e for e in bell.events if e[0] == "opencode_shape_fault"]


def test_two_of_three_is_never_a_fault_even_after_the_window(tmp_path, monkeypatch):
    import zcode_gateway.opencode as ocmod
    oc, pool, bell = _oc(tmp_path)
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(ocmod.time, "time", lambda: clock["t"])
    oc.note_limit("10.0.0.1", 3600)
    clock["t"] += 30
    oc.note_limit("10.0.0.2", 3600)
    clock["t"] += 61                                   # both holds outlive the window
    oc.note_limit("10.0.0.3", 3600)                    # 1 in-window refusal of 3: no fault
    assert not [e for e in bell.events if e[0] == "opencode_shape_fault"]
    assert pool.counts()["spent"] == 2                 # the first two committed
    clock["t"] += 61
    oc.limited()                                       # the route reads this before each request
    assert pool.counts()["spent"] == 3                 # all three were ordinary spends


def test_refusals_from_different_minutes_do_not_add_up(tmp_path, monkeypatch):
    import zcode_gateway.opencode as ocmod
    oc, pool, bell = _oc(tmp_path)
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(ocmod.time, "time", lambda: clock["t"])
    for ip in ("10.0.0.1", "10.0.0.2", "10.0.0.3"):
        oc.note_limit(ip, 3600)
        clock["t"] += 61                               # one per minute: never all at once
    assert not [e for e in bell.events if e[0] == "opencode_shape_fault"]
    oc.limited()                                       # settles the last hold
    assert pool.counts()["spent"] == 3


def test_one_bell_per_fault_not_one_per_request(tmp_path):
    oc, pool, bell = _oc(tmp_path)
    for _ in range(3):
        for x in EXITS:
            oc.note_limit(x["exit_ip"], 3600)
    assert len([e for e in bell.events if e[0] == "opencode_shape_fault"]) == 1


def test_a_success_clears_the_fault_and_rings_recovery(tmp_path):
    oc, pool, bell = _oc(tmp_path)
    for x in EXITS:
        oc.note_limit(x["exit_ip"], 3600)
    assert oc._was_shape_fault and pool.counts()["spent"] == 0
    oc.note_success("10.0.0.1")
    assert not oc._was_shape_fault
    recovered = [e for e in bell.events if e[0] == "opencode_recovered"]
    assert len(recovered) == 1 and "never at fault" in recovered[0][2]
    # the next single refusal is an ordinary hold again
    oc.note_limit("10.0.0.2", 3600)
    assert pool.counts()["spent"] == 0                 # held, verdict pending


def test_a_single_exit_has_nothing_to_compare_against(tmp_path):
    """With one exit there is no second address: an ordinary spend, no guard."""
    oc, pool, bell = _oc(tmp_path, exits=EXITS[:1])
    oc.note_limit("10.0.0.1", 3600)
    assert pool.counts()["spent"] == 1
    assert not [e for e in bell.events if e[0] == "opencode_shape_fault"]
    assert len([e for e in bell.events if e[0] == "opencode_allowance"]) == 1


def test_the_last_spent_exit_still_rings_allowance(tmp_path, monkeypatch):
    """The ordinary all-spent bell still fires once every exit is really spent."""
    import zcode_gateway.opencode as ocmod
    oc, pool, bell = _oc(tmp_path)
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(ocmod.time, "time", lambda: clock["t"])
    for ip in ("10.0.0.1", "10.0.0.2", "10.0.0.3"):
        oc.note_limit(ip, 3600)
        clock["t"] += 61
    oc.limited()
    assert pool.counts()["spent"] == 3                     # every exit really is spent
    assert len([e for e in bell.events if e[0] == "opencode_allowance"]) == 1


def test_direct_mode_is_untouched_by_the_guard(tmp_path):
    """No rotation, no exits: the address-level pause is the only mechanism."""
    bell = Bell()
    oc = OpenCode(OpenCodeConfig(rotate_exits=False), notifications=bell, directory="/srv/app")
    for _ in range(5):
        oc.note_limit(None, 3600)
    assert oc.limited() > 0
    assert not [e for e in bell.events if e[0] == "opencode_shape_fault"]
    assert len([e for e in bell.events if e[0] == "opencode_allowance"]) == 1
