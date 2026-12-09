"""Removing a pending signup hides it without touching its ledger row."""
import base64
import json
from unittest.mock import Mock

import pytest

from zcode_gateway.generator import GeneratorManager


def _jwt(email):
    part = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJIUzI1NiJ9.{part({'email': email})}.sig"


def _mgr(tmp_path, emails):
    m = GeneratorManager.__new__(GeneratorManager)
    m.data_dir = tmp_path
    m.claims = {}
    m.blocked_domains = lambda: []
    (tmp_path / "results").mkdir()
    rows = "".join(f"{e}:pw-{e[0]}:{_jwt(e)}\n" for e in emails)
    (tmp_path / "results" / "accountsauto-x.txt").write_text(rows)
    return m


def test_dismissed_account_leaves_the_pending_list_but_not_the_disk(tmp_path):
    m = _mgr(tmp_path, ["a@x.sbs", "b@x.sbs"])
    assert {a["email"] for a in m.unclaimed_accounts()} == {"a@x.sbs", "b@x.sbs"}
    assert m.dismiss_claim("A@x.sbs ") is True
    assert m.dismiss_claim("a@x.sbs") is False          # already hidden
    assert {a["email"] for a in m.unclaimed_accounts()} == {"b@x.sbs"}
    assert "a@x.sbs" in (tmp_path / "results" / "accountsauto-x.txt").read_text()


def test_removing_the_line_brings_it_back(tmp_path):
    m = _mgr(tmp_path, ["a@x.sbs"])
    m.dismiss_claim("a@x.sbs")
    (tmp_path / "claims_dismissed.txt").write_text("")
    assert [a["email"] for a in m.unclaimed_accounts()] == ["a@x.sbs"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from zcode_gateway.app import create_app
    from zcode_gateway.config import Config
    cfg = Config(server={'host': '127.0.0.1', 'admin_key': 'test-admin'},
                 accounts={'source': 'accounts_dir', 'dir': str(tmp_path / 'accounts')},
                 store={'sqlite_path': str(tmp_path / 'gateway.db')}, update={'enabled': False})
    mgr = Mock()
    mgr.unclaimed_accounts.return_value = [{"email": "a@x.sbs", "password": "pw"}]
    with TestClient(create_app(cfg)) as c:
        monkeypatch.setattr('zcode_gateway.api_dash._generator', lambda _: mgr)
        c.headers.update({'Authorization': 'Bearer test-admin'})
        yield c, mgr


def test_dismiss_endpoint_only_for_pending_emails(client):
    c, mgr = client
    assert c.post('/admin/claims/pending/dismiss', json={"email": "A@x.sbs"}).json() == {"dismissed": "a@x.sbs"}
    mgr.dismiss_claim.assert_called_once_with("a@x.sbs")
    assert c.post('/admin/claims/pending/dismiss', json={"email": "nope@x.sbs"}).status_code == 404
    assert c.post('/admin/claims/pending/dismiss', json={"email": "a@x.sbs"}, headers={'Authorization': 'Bearer wrong'}).status_code in (401, 403)


def test_autofilled_dashboard_key_is_not_saved_as_cloudflare_token():
    m = GeneratorManager.__new__(GeneratorManager)
    m.mail_cfg = {"cf_api_token": "keep-me"}
    assert "not a Cloudflare API token" in m._set_cf_credentials_locked(token="0123456789abcdef" * 2)
    assert m.mail_cfg["cf_api_token"] == "keep-me"
