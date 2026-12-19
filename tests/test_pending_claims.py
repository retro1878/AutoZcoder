"""Pending claims list: one-account claim, password copy, and the exits route."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from zcode_gateway.api_admin import _claim_mode
from zcode_gateway.generator import GeneratorManager, VpnUnavailable

PENDING = [{"email": "a@x.sbs", "password": "pw-a"}, {"email": "b@x.sbs", "password": "pw-b"}]


@pytest.fixture
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from zcode_gateway.app import create_app
    from zcode_gateway.config import Config
    cfg = Config(server={'host': '127.0.0.1', 'admin_key': 'test-admin'},
                 accounts={'source': 'accounts_dir', 'dir': str(tmp_path / 'accounts')},
                 store={'sqlite_path': str(tmp_path / 'gateway.db')}, update={'enabled': False})
    mgr = Mock()
    mgr.unclaimed_accounts.return_value = PENDING
    mgr.start_claim_start.return_value = {"started": True}
    with TestClient(create_app(cfg)) as c:
        monkeypatch.setattr('zcode_gateway.api_dash._generator', lambda _: mgr)
        c.headers.update({'Authorization': 'Bearer test-admin'})
        yield c, mgr


def test_list_shows_emails_only(client):
    c, _ = client
    body = c.get('/admin/claims/pending').json()
    assert body == {"accounts": [{"email": "a@x.sbs"}, {"email": "b@x.sbs"}]}


def test_password_is_uncached_and_only_for_pending(client):
    c, _ = client
    r = c.post('/admin/claims/pending/password', json={"email": "B@x.sbs "})
    assert r.json() == {"password": "pw-b"} and r.headers["cache-control"] == "no-store"
    assert c.post('/admin/claims/pending/password', json={"email": "gone@x.sbs"}).status_code == 404


def test_single_claim_passes_the_route(client):
    c, mgr = client
    c.post('/admin/claims/pending/claim', json={"email": "a@x.sbs", "mode": "exits"})
    mgr.start_claim_start.assert_called_once_with("a@x.sbs", "exits")
    assert c.post('/admin/claims/pending/claim', json={"email": "nope@x.sbs"}).status_code == 404


def test_account_claim_never_goes_direct_when_the_config_forbids_it(client, monkeypatch):
    """The ⚡ button asked for a proxy and left from the server's own IP when
    the pool had nothing. claims.allow_direct_fallback: false ends that."""
    c, mgr = client
    state = c.app.state.app_state
    account = SimpleNamespace(email='pool@x.sbs')
    monkeypatch.setattr(state.pool, 'find', AsyncMock(return_value=account))
    state.cfg.claims.allow_direct_fallback = False
    assert c.post('/admin/accounts/acc-1/claim_start', json={"mode": "proxy"}).status_code == 200
    assert mgr.start_claim_start.call_args.kwargs['allow_direct_fallback'] is False
    state.cfg.claims.allow_direct_fallback = True
    c.post('/admin/accounts/acc-1/claim_start', json={"mode": "proxy"})
    assert mgr.start_claim_start.call_args.kwargs['allow_direct_fallback'] is True


def test_offer_check_runs_a_dry_claim(client, monkeypatch):
    c, mgr = client
    state = c.app.state.app_state
    monkeypatch.setattr(state.pool, 'find', AsyncMock(
        side_effect=lambda aid: SimpleNamespace(email='pool@x.sbs') if aid == 'acc-1' else None))
    assert c.post('/admin/accounts/acc-1/claim_check').status_code == 200
    mgr.start_claim_start.assert_called_once_with('pool@x.sbs', 'direct',
                                                  allow_direct_fallback=True, dry_run=True)
    assert c.post('/admin/accounts/missing/claim_check').status_code == 404


def test_claim_mode():
    assert _claim_mode({"mode": "EXITS"}, "direct") == "exits"
    assert _claim_mode({"mode": "bogus"}, "direct") == "direct"
    assert _claim_mode({}, "proxy") == "proxy"


def _mgr(pick, **kw):
    m = GeneratorManager.__new__(GeneratorManager)
    m._pick_ip_exit = lambda: pick
    m.reputation_check = False
    m.__dict__.update(kw)
    return m


def test_route_from_sources():
    job = SimpleNamespace(lines=[])
    assert _mgr({"source": "pool"})._claim_route_from_sources(job) == ("proxy", "")
    assert _mgr({"source": "direct"})._claim_route_from_sources(job) == ("direct", "")
    exits = Mock()
    exits.take.return_value = {"exit_ip": "9.9.9.9", "port": 20001}
    m = _mgr({"source": "local", "region": ""}, local_exits=exits)
    m._local_accept = lambda rep: None
    assert m._claim_route_from_sources(job) == ("proxy", "socks5://127.0.0.1:20001")
    vpn = {"source": "psiphon", "port": 1080, "label": "psiphon"}
    assert _mgr(vpn)._claim_route_from_sources(job) == ("proxy", "socks5://127.0.0.1:1080")


def test_route_with_no_source_fails_cleanly():
    m = _mgr(None)
    m.ip_unavailable = lambda: "no IP source ticked"
    with pytest.raises(VpnUnavailable, match="no IP source"):
        m._claim_route_from_sources(SimpleNamespace(lines=[]))
