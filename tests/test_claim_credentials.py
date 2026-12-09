"""Regression: the ledger row layout and newest-wins credential lookup.

Rows are `email:password[:refresh_cookie]:token` (main.credential_line). Reading
`parts[2]` unconditionally handed the 43-char refresh cookie back as the bearer
token, so chat.z.ai answered 200 "User not logged in" for every account whose
signup had stored a grant. These tests pin the reader to `parts[-1]` and pin the
newest-wins ordering.
"""
from __future__ import annotations

import base64
import json
import os
import sys
import time
from pathlib import Path

GEN = Path(__file__).resolve().parent.parent / "generator"
if str(GEN) not in sys.path:
    sys.path.insert(0, str(GEN))

import claim_start as cs  # noqa: E402
import claim100  # noqa: E402
import claim500  # noqa: E402
import invite_claim as ic  # noqa: E402

EMAIL = "user@example.test"


def _jwt(claims: dict) -> str:
    def b(o):
        return base64.urlsafe_b64encode(json.dumps(o).encode()).rstrip(b"=").decode()

    return b({"alg": "HS256"}) + "." + b(claims) + ".sig"


LEGACY = _jwt({"user_id": "u1"})
TOKEN_V2 = _jwt({"user_id": "u1", "aud": "web", "exp": 4102444800})


# --- row parsing ------------------------------------------------------------

def test_four_field_row_token_and_cookie():
    token, cookie = cs._parse_credential_line(f"{EMAIL}:pw:COOKIE:TOKEN", EMAIL)
    assert token == "TOKEN"
    assert cookie == "COOKIE"


def test_three_field_row_has_no_cookie():
    token, cookie = cs._parse_credential_line(f"{EMAIL}:pw:TOKEN", EMAIL)
    assert token == "TOKEN"
    assert cookie == ""


def test_two_field_row_is_unusable():
    assert cs._parse_credential_line(f"{EMAIL}:pw", EMAIL) == ("", "")


def test_password_containing_colon_keeps_the_token_last():
    """A ':' in a password shifts every middle field, so only parts[-1] is safe.

    parts[2] is then part of the password, not a cookie — harmless, since an
    empty field in _ledger_rows' rows means the token lookup still wins."""
    token, cookie = cs._parse_credential_line(f"{EMAIL}:pa:ss:word:TOKEN", EMAIL)
    assert token == "TOKEN"
    assert cookie == "ss"


def test_empty_token_is_rejected():
    assert cs._parse_credential_line(f"{EMAIL}:pw:COOKIE:", EMAIL) == ("", "")


def test_legacy_claim_scripts_use_the_last_field(tmp_path, monkeypatch):
    """claim100/claim500 had the same parts[2] bug."""
    ledger = tmp_path / "accountsg1.txt"
    ledger.write_text(f"{EMAIL}:pw:COOKIE:TOKEN\n", encoding="utf-8")
    monkeypatch.setenv("ZAI_OUTPUT_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert claim100._find_token(EMAIL) == "TOKEN"
    assert claim500._find_token(EMAIL) == "TOKEN"


# --- newest wins ------------------------------------------------------------

def _write(path: Path, rows, age: float = 0.0):
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    if age:
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))


def test_later_row_wins_within_one_file(tmp_path, monkeypatch):
    ledger = tmp_path / "accountsg1.txt"
    _write(ledger, [f"{EMAIL}:pw:OLD_TOKEN", f"{EMAIL}:pw:NEW_TOKEN"])
    monkeypatch.setenv("ZAI_OUTPUT_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert cs._find_credentials(EMAIL) == ("NEW_TOKEN", "")


def test_newer_file_wins_across_files(tmp_path, monkeypatch):
    old = tmp_path / "accountsg1.txt"
    new = tmp_path / "accountsg2.txt"
    _write(old, [f"{EMAIL}:pw:OLD_TOKEN"], age=600)
    _write(new, [f"{EMAIL}:pw:NEW_TOKEN"])
    monkeypatch.setenv("ZAI_OUTPUT_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert cs._find_credentials(EMAIL) == ("NEW_TOKEN", "")


def test_newest_row_keeps_its_cookie(tmp_path, monkeypatch):
    ledger = tmp_path / "accountsg1.txt"
    _write(ledger, [f"{EMAIL}:pw:OLD_COOKIE:OLD_TOKEN", f"{EMAIL}:pw:NEW_COOKIE:NEW_TOKEN"])
    monkeypatch.setenv("ZAI_OUTPUT_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert cs._find_credentials(EMAIL) == ("NEW_TOKEN", "NEW_COOKIE")


def test_unknown_email_returns_empty(tmp_path, monkeypatch):
    _write(tmp_path / "accountsg1.txt", ["other@example.test:pw:TOKEN"])
    monkeypatch.setenv("ZAI_OUTPUT_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert cs._find_credentials(EMAIL) == ("", "")


# --- device_login token_v2 upgrade -----------------------------------------

class _InitResp:
    status_code = 200
    body = json.dumps({
        "code": 0,
        "data": {
            "flow_id": "flow-1",
            "poll_token": "poll-1",
            "authorize_url": (
                "https://chat.z.ai/api/oauth/authorize?client_id=client_X"
                "&redirect_uri=https%3A%2F%2Fzcode.z.ai%2Fapi%2Fv1%2Foauth%2Fcli"
                "%2Fcallback%2Fzai&state=st1&response_type=code"),
        },
    })

    def json(self):
        return json.loads(self.body)


class _AuthResp:
    status_code = 200
    text = '{"error":"unauthorized","message":"User not logged in"}'

    def json(self):
        return {"error": "unauthorized", "message": "User not logged in"}


def _stub_flow(monkeypatch, token, cookie):
    init = _InitResp()

    def fake_request(method, url, *a, **k):
        return init if url.endswith("/init") else _AuthResp()

    monkeypatch.setattr(ic, "_oauth_request", fake_request)
    calls = []

    def fake_refresh(t, c, log=print):
        calls.append((t, c))
        return "fresh.token.here", "rotated"

    monkeypatch.setattr(ic, "refresh_chat_session", fake_refresh)
    ic.device_login(token, log=lambda m: None, refresh_cookie=cookie)
    return calls


def test_legacy_token_without_cookie_attempts_refresh(monkeypatch):
    calls = _stub_flow(monkeypatch, LEGACY, "")
    assert calls, "a legacy token must trigger the token_v2 upgrade even with no cookie"


def test_token_v2_without_cookie_skips_refresh(monkeypatch):
    calls = _stub_flow(monkeypatch, TOKEN_V2, "")
    assert not calls, "a live token_v2 session needs no upgrade"
