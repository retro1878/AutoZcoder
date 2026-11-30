"""zc-xray's subscription list, kept by the gateway and read by zc-xray-refresh.

Adding a subscription fetches and decodes it the way the refresh does, and saves
it only if it lists at least one link the refresh can use. URLs carry secret
tokens: the API and the page only ever see them masked.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

SUBS_FILE = "zc_xray_subs.json"
USABLE = ("vless", "vmess", "trojan", "ss")          # what zc-xray's refresh can build
MAX_BYTES = 5 << 20


def _decode(body: str) -> str:
    """A subscription body is either plain share links or base64 of them."""
    if "://" in body:
        return body
    s = body.strip().replace("-", "+").replace("_", "/")
    try:
        return base64.b64decode(s + "=" * (-len(s) % 4)).decode("utf-8", "replace")
    except (binascii.Error, ValueError):
        return ""


def count_links(body: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for line in _decode(body).splitlines():
        line = line.strip()
        if "://" in line:
            scheme = line.split("://", 1)[0].lower()
            counts[scheme] = counts.get(scheme, 0) + 1
    return counts


def _fetch(url: str, timeout: float = 30.0) -> str:
    import httpx
    with httpx.Client(timeout=timeout, follow_redirects=True,
                      headers={"User-Agent": "v2rayN/7"}) as client:
        with client.stream("GET", url) as r:
            r.raise_for_status()
            data = b""
            for chunk in r.iter_bytes():
                data += chunk
                if len(data) > MAX_BYTES:
                    raise ValueError("the subscription is larger than 5 MB")
    return data.decode("utf-8", "replace").strip()


def mask(url: str) -> str:
    """https://host/…a1b2: enough to tell subscriptions apart, never the token."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.hostname or '?'}/…{url[-4:]}"


def validate(url: str, fetch=_fetch) -> dict:
    """{'ok': True, 'links': {...}} or {'ok': False, 'error': '...'}."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return {"ok": False, "error": "A subscription must be an http(s) URL."}
    try:
        counts = count_links(fetch(url))
    except Exception as e:                                  # noqa: BLE001
        reason = getattr(getattr(e, "response", None), "status_code", None)
        return {"ok": False, "error": f"Could not fetch it: HTTP {reason}" if reason
                else f"Could not fetch it: {type(e).__name__}: {str(e)[:120]}"}
    usable = sum(counts.get(s, 0) for s in USABLE)
    if not usable:
        found = ", ".join(f"{n} {s}" for s, n in sorted(counts.items())) or "no share links"
        return {"ok": False, "error": f"No usable links (vless/vmess/trojan/ss); found {found}."}
    return {"ok": True, "links": counts, "usable": usable}


class Subscriptions:
    def __init__(self, data_dir: Path, fetch=_fetch) -> None:
        self.path = Path(data_dir) / SUBS_FILE
        self._fetch = fetch
        self._lock = threading.Lock()

    def _load(self) -> list[dict]:
        try:
            rows = json.loads(self.path.read_text(encoding="utf-8"))
            return rows if isinstance(rows, list) else []
        except (OSError, ValueError):
            return []

    def _save(self, rows: list[dict]) -> None:
        fd, tmp = tempfile.mkstemp(prefix=SUBS_FILE + ".", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(rows, f, indent=1)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        finally:
            Path(tmp).unlink(missing_ok=True)

    @staticmethod
    def _public(row: dict) -> dict:
        # the id tells apart subscriptions whose URLs end alike (…/list.txt)
        return {k: v for k, v in row.items() if k != "url"} | {
            "url": f"{mask(row['url'])} #{row['id'][:4]}"}

    def list(self) -> list[dict]:
        return [self._public(r) for r in self._load()]

    def add(self, url: str) -> dict:
        url = (url or "").strip()
        with self._lock:
            rows = self._load()
            if any(r["url"] == url for r in rows):
                return {"ok": False, "error": "That subscription is already in the list."}
            result = validate(url, self._fetch)
            if not result["ok"]:
                return result
            row = {"id": hashlib.sha256(url.encode()).hexdigest()[:12], "url": url,
                   "added_at": time.time(), "checked_at": time.time(),
                   "links": result["links"], "usable": result["usable"], "error": ""}
            self._save(rows + [row])
        return {"ok": True, "subscription": self._public(row)}

    def remove(self, sub_id: str) -> bool:
        with self._lock:
            rows = self._load()
            keep = [r for r in rows if r.get("id") != sub_id]
            if len(keep) == len(rows):
                return False
            self._save(keep)
        return True

    def recheck(self) -> list[dict]:
        """Fetch every subscription again and record what it lists now (kept even if it fails)."""
        with self._lock:
            rows = self._load()
            for row in rows:
                result = validate(row["url"], self._fetch)
                row["checked_at"] = time.time()
                row["error"] = "" if result["ok"] else result["error"]
                if result["ok"]:
                    row["links"], row["usable"] = result["links"], result["usable"]
            self._save(rows)
        return [self._public(r) for r in rows]
