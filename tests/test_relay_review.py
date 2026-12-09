"""Relay review fixes (3.0.0.15): worker header hygiene, deploy session,
VPN bulk delete / health, legacy model filter, 405 attribution, failover."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from zcode_gateway import relay_deploy as rd
from zcode_gateway.relay_manager import RelayManager
from zcode_gateway.upstream import UpstreamClient, UpstreamConfig

SUSPENDED = {"error": {"code": "3012", "message":
             "Your account has been suspended for misusing the Start Plan"}}
FLAGGED = {"error": {"code": "3012", "message": "Unusual activity detected"}}


@pytest.mark.parametrize("name", ["CLOUDFLARE_WORKER_CODE", "VERCEL_RELAY_CODE",
                                  "DENO_RELAY_CODE", "NETLIFY_RELAY_CODE"])
def test_workers_drop_caller_ip_headers(name):
    code = rd.bake_relay_code(getattr(rd, name), "s", "zcode.z.ai")
    assert "__DROP_RE__" not in code
    for marker in ("x-forwarded-", "x-real-ip", "cf-", "x-vercel-", "x-nf-", "forwarded$"):
        assert marker in code


def test_vercel_worker_guards_fetch_and_netlify_always_no_store():
    vercel = rd.VERCEL_RELAY_CODE
    assert "catch (error)" in vercel and "x-relay-reject" in vercel
    assert vercel.count('duplex = "half"') == 1          # only with a body
    assert 'responseHeaders["cache-control"] = "no-store";' in rd.NETLIFY_RELAY_CODE


def _vpn_mgr(tmp_path):
    mgr = RelayManager(data_dir=tmp_path)
    exits = [{"key": "psiphon:DE", "label": "DE", "url": "socks5://127.0.0.1:47190"},
             {"key": "psiphon:NL", "label": "NL", "url": "socks5://127.0.0.1:47191"}]
    mgr.set_vpn_resolver(lambda: list(exits))
    mgr.update_options(enabled=True, vpn_ids=["psiphon:DE", "psiphon:NL"])
    return mgr


def test_bulk_delete_removes_vpn_rows_for_good(tmp_path: Path):
    mgr = _vpn_mgr(tmp_path)
    assert mgr.delete_relays(["vpn:psiphon:DE"]) == 1
    assert [r["id"] for r in mgr.get_settings()["relays"]] == ["vpn:psiphon:NL"]
    assert mgr.delete_relays(all_relays=True) == 1
    st = mgr.get_settings()
    assert st["relays"] == [] and st["vpn_ids"] == []


def test_vpn_health_survives_save_and_a_passing_test_ends_the_cooldown(tmp_path: Path, monkeypatch):
    mgr = _vpn_mgr(tmp_path)
    url = "socks5://127.0.0.1:47190"
    mgr.mark_relay_failed(url)
    monkeypatch.setattr(mgr, "_probe_socks", lambda u: {"ok": True, "status": 200, "elapsed_ms": 7})
    mgr.test_relay_by_id("vpn:psiphon:DE")
    row = next(r for r in mgr.get_settings()["relays"] if r["url"] == url)
    assert row["last_status"] == 200 and row["last_latency_ms"] == 7
    assert url not in mgr._failed_keys()
    assert "last_status" not in json.dumps(json.loads(mgr.path.read_text(encoding="utf-8")))


def test_failed_socks_probe_has_a_status(tmp_path: Path):
    res = RelayManager(data_dir=tmp_path)._probe_socks("socks5://127.0.0.1:1")
    assert res["ok"] is False and res["status"] == 502


def test_legacy_active_url_honours_the_model_list(tmp_path: Path):
    mgr = RelayManager(data_dir=tmp_path)
    st = mgr.get_settings()
    st.update(enabled=True, active_url="https://legacy.workers.dev", relays=[])
    mgr.save_settings(st)
    assert mgr.pick_relay_for_model("GLM-5.4")["url"] == "https://legacy.workers.dev"
    assert mgr.pick_relay_for_model("some-other-model") is None


def _two_relays(tmp_path, strategy="round_robin"):
    mgr = RelayManager(data_dir=tmp_path)
    st = mgr.get_settings()
    st.update(enabled=True, strategy=strategy, relays=[
        {"id": "a", "type": "cloudflare", "url": "https://a.workers.dev"},
        {"id": "b", "type": "cloudflare", "url": "https://b.workers.dev"}])
    mgr.save_settings(st)
    return mgr


async def _send(mgr, handler):
    client = UpstreamClient(UpstreamConfig(), relay_manager=mgr)
    await client._client.aclose()
    await client._edge_client.aclose()
    client._client = client._edge_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        return await client.send({}, {"model": "GLM-5.4", "messages": []}, stream=False)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_suspended_account_405_is_handed_up_not_blamed_on_the_relay(tmp_path: Path):
    mgr = _two_relays(tmp_path)
    hits = []

    def handler(request):
        hits.append(request.url.host)
        return httpx.Response(405, json=SUSPENDED, headers={"x-relay-hop": "zcode-relay"})

    resp = await _send(mgr, handler)
    assert resp.status_code == 405 and len(hits) == 1
    assert mgr._failed_keys() == set()


@pytest.mark.asyncio
async def test_flagged_405_still_rotates_and_a_read_error_rotates_too(tmp_path: Path):
    mgr = _two_relays(tmp_path)
    seen = []

    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            raise httpx.ReadError("cut")
            yield b""

    def handler(request):
        seen.append(request.url.host)
        if len(seen) == 1:
            return httpx.Response(405, stream=Broken())
        return httpx.Response(200, json={"ok": True}, headers={"x-relay-hop": "zcode-relay"})

    resp = await _send(mgr, handler)
    assert resp.status_code == 200 and len(set(seen)) == 2
    assert seen[0] in {h.split("//")[1] for h in mgr._failed_keys()}

    mgr2 = _two_relays(tmp_path / "2")
    seen.clear()

    def flagged(request):
        seen.append(request.url.host)
        if len(seen) == 1:
            return httpx.Response(405, json=FLAGGED, headers={"x-relay-hop": "zcode-relay"})
        return httpx.Response(200, json={"ok": True}, headers={"x-relay-hop": "zcode-relay"})

    assert (await _send(mgr2, flagged)).status_code == 200 and len(set(seen)) == 2


@pytest.mark.asyncio
async def test_random_strategy_never_repicks_a_tried_relay(tmp_path: Path):
    mgr = _two_relays(tmp_path, strategy="random")
    for _ in range(20):
        assert mgr.pick_relay_for_model("GLM-5.4", exclude=("https://a.workers.dev",))["url"] \
            == "https://b.workers.dev"
    assert mgr.pick_relay_for_model(
        "GLM-5.4", exclude=("https://a.workers.dev", "https://b.workers.dev")) is None
    # a retry does not fall back onto a cooling relay
    mgr.mark_relay_failed("https://b.workers.dev")
    assert mgr.pick_relay_for_model("GLM-5.4", exclude=("https://a.workers.dev",)) is None


@pytest.mark.asyncio
async def test_an_evicted_vpn_client_is_not_closed_under_a_live_stream():
    client = UpstreamClient(UpstreamConfig(), relay_manager=None)
    first = await client._relay_client("socks5://127.0.0.1:40000")
    client._client_busy = staticmethod(lambda c: c is first)     # first is streaming
    for port in range(40001, 40018):
        await client._relay_client(f"socks5://127.0.0.1:{port}")
    assert first not in client._relay_clients.values()
    assert first in client._retired_clients and not first.is_closed
    await client.aclose()
    assert first.is_closed and client._retired_clients == []


# --------------------------------------------------------------- re-deploy --
def _cf_row(mgr, **extra):
    st = mgr.get_settings()
    st.update(enabled=True, relays=[{"id": "r1", "name": "vigo", "type": "cloudflare",
                                     "url": "https://vigo.vigozel.workers.dev",
                                     "secret": "zr_keep", **extra}])
    mgr.save_settings(st)


def test_redeploy_asks_for_a_token_when_none_is_stored(tmp_path: Path):
    mgr = RelayManager(data_dir=tmp_path)
    _cf_row(mgr)
    res = mgr.redeploy("r1", {})
    assert res == {"ok": False, "needs_token": True, "needs_account": True, "project_name": "vigo"}


def test_redeploy_keeps_row_and_secret_and_stores_the_token_privately(tmp_path: Path, monkeypatch):
    mgr = RelayManager(data_dir=tmp_path)
    _cf_row(mgr)
    calls = []

    def fake_deploy(relay_type, params, secret):
        calls.append((relay_type, params["projectName"], params["api_token"], params["account_id"], secret))
        return {"ok": True, "url": "https://vigo.vigozel.workers.dev"}

    monkeypatch.setattr(mgr, "_deploy", fake_deploy)
    mgr.mark_relay_failed("https://vigo.vigozel.workers.dev")
    res = mgr.redeploy("r1", {"api_token": "tok-1", "account_id": "acc-1"})
    assert res["ok"] and calls == [("cloudflare", "vigo", "tok-1", "acc-1", "zr_keep")]
    st = mgr.get_settings()
    assert [r["id"] for r in st["relays"]] == ["r1"]
    assert st["relays"][0]["has_token"] is True and st["relays"][0]["account_id"] == "acc-1"
    assert "tok-1" not in mgr.path.read_text(encoding="utf-8")
    assert "tok-1" not in json.dumps(st)
    assert "https://vigo.vigozel.workers.dev" not in mgr._failed_keys()
    # second time: no prompt, the stored token and account are reused
    assert mgr.redeploy("r1", {})["ok"] and calls[-1][2:4] == ("tok-1", "acc-1")
    # deleting the relay forgets its token
    mgr.delete_relay("r1")
    assert json.loads(mgr._token_path.read_text(encoding="utf-8")) == {}


def test_redeploy_uses_the_mail_token_only_for_its_own_account(tmp_path: Path, monkeypatch):
    mgr = RelayManager(data_dir=tmp_path)
    mgr.set_cf_fallback(lambda: ("mail-tok", "acc-mail"))
    monkeypatch.setattr(mgr, "_deploy", lambda t, p, s: {"ok": True, "url": "https://vigo.vigozel.workers.dev"})
    _cf_row(mgr, account_id="acc-other")
    assert mgr.redeploy("r1", {})["needs_token"] is True
    _cf_row(mgr, account_id="ACC-MAIL")
    assert mgr.redeploy("r1", {})["ok"] is True
    assert mgr._token_map() == {}            # a borrowed token is not copied
    # no stored account id: the account's workers.dev subdomain must match the URL
    _cf_row(mgr)
    sub = MagicMock(ok=True)
    sub.json.return_value = {"result": {"subdomain": "someoneelse"}}
    monkeypatch.setattr(rd, "_call", lambda *a, **k: sub)
    assert mgr.redeploy("r1", {})["needs_token"] is True
    sub.json.return_value = {"result": {"subdomain": "vigozel"}}
    assert mgr.redeploy("r1", {})["ok"] is True


def test_deploy_and_add_stores_token_and_account(tmp_path: Path, monkeypatch):
    mgr = RelayManager(data_dir=tmp_path)
    monkeypatch.setattr(mgr, "_deploy", lambda t, p, s: {"ok": True, "name": "z",
                                                         "url": "https://z.sub.workers.dev"})
    entry = mgr.deploy_and_add("cloudflare", {"api_token": "tok-9", "account_id": "acc-9"})["relay"]
    assert entry["account_id"] == "acc-9" and mgr._token_map() == {entry["id"]: "tok-9"}
    assert "tok-9" not in mgr.path.read_text(encoding="utf-8")


def test_redeploy_refuses_custom_and_vpn_rows(tmp_path: Path):
    mgr = RelayManager(data_dir=tmp_path)
    mgr.add_relay("mine", "https://relay.example.com", "custom")
    rid = mgr.get_settings()["relays"][0]["id"]
    with pytest.raises(ValueError):
        mgr.redeploy(rid, {"token": "x"})


# ------------------------------------------------------------------ http/2 --
def _http2_of(client: httpx.AsyncClient) -> bool:
    return bool(getattr(client._transport._pool, "_http2", False))


@pytest.mark.asyncio
async def test_edge_relays_use_http2_and_the_direct_path_stays_http11():
    client = UpstreamClient(UpstreamConfig(), relay_manager=None)
    try:
        assert _http2_of(client._edge_client) is True
        assert _http2_of(client._client) is False
    finally:
        await client.aclose()
    assert client._edge_client.is_closed


@pytest.mark.asyncio
async def test_relay_http2_can_be_switched_off():
    client = UpstreamClient(UpstreamConfig(relay_http2=False), relay_manager=None)
    try:
        assert _http2_of(client._edge_client) is False
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_relay_requests_go_through_the_edge_client(tmp_path: Path):
    mgr = _two_relays(tmp_path)
    client = UpstreamClient(UpstreamConfig(), relay_manager=mgr)
    seen = {"edge": 0, "direct": 0}

    def edge(request):
        seen["edge"] += 1
        return httpx.Response(200, json={}, headers={"x-relay-hop": "zcode-relay"})

    def direct(request):
        seen["direct"] += 1
        return httpx.Response(200, json={})

    await client._client.aclose()
    await client._edge_client.aclose()
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(direct))
    client._edge_client = httpx.AsyncClient(transport=httpx.MockTransport(edge))
    try:
        await client.send({}, {"model": "GLM-5.4", "messages": []}, stream=False)
        mgr.update_options(enabled=False)
        await client.send({}, {"model": "GLM-5.4", "messages": []}, stream=False)
    finally:
        await client.aclose()
    assert seen == {"edge": 1, "direct": 1}


def test_redeploy_is_cloudflare_only(tmp_path: Path, monkeypatch):
    mgr = RelayManager(data_dir=tmp_path)
    monkeypatch.setattr(mgr, "_deploy", lambda *a: pytest.fail("must not deploy"))
    for kind, url in (("vercel", "https://my-relay-a1b2c3-team.vercel.app"),
                      ("deno", "https://relay.deno.dev"), ("netlify", "https://relay.netlify.app")):
        st = mgr.get_settings()
        st["relays"] = [{"id": "r", "type": kind, "url": url, "secret": "s"}]
        mgr.save_settings(st)
        with pytest.raises(ValueError, match="Cloudflare relays only"):
            mgr.redeploy("r", {"token": "t"})


@pytest.mark.asyncio
async def test_a_retired_vpn_client_closes_on_a_later_cache_hit():
    client = UpstreamClient(UpstreamConfig(), relay_manager=None)
    first = await client._relay_client("socks5://127.0.0.1:40000")
    busy = {first}
    client._client_busy = staticmethod(lambda c: c in busy)
    for port in range(40001, 40018):
        await client._relay_client(f"socks5://127.0.0.1:{port}")
    assert first in client._retired_clients
    busy.clear()                                   # its stream finished
    await client._relay_client("socks5://127.0.0.1:40017")   # cache hit
    assert first.is_closed and client._retired_clients == []
    await client.aclose()


@pytest.mark.asyncio
async def test_3012_on_two_relays_is_the_account_not_the_ips(tmp_path: Path):
    mgr = _two_relays(tmp_path)
    hits = []

    def handler(request):
        hits.append(request.url.host)
        return httpx.Response(405, json=FLAGGED, headers={"x-relay-hop": "zcode-relay"})

    resp = await _send(mgr, handler)
    # handed to the account layer (which parks the account), relays stay usable
    assert resp.status_code == 405 and len(set(hits)) == 2
    assert mgr._failed_keys() == set()
