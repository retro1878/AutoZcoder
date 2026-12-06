"""Watch for a newer ZCode desktop release.

z.ai's landing page links every released build on a public CDN
(.../zcode/electron/releases/<version>/...). The newest version there is the
real client's version. When it passes the one this gateway presents, say so on
the dashboard bell. It never changes the fingerprint: a bump also changes the
request body, which only a capture of the new client can give.
"""
from __future__ import annotations

import logging
import re

import httpx

log = logging.getLogger("zcode_gateway.zcode_watch")

PAGE_URL = "https://zcode.z.ai/en"
_RELEASE_RE = re.compile(r"/zcode/electron/releases/(\d+\.\d+\.\d+)/")


def _key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in version.split("."))


def newest_version(html: str) -> str | None:
    versions = set(_RELEASE_RE.findall(html or ""))
    return max(versions, key=_key) if versions else None


async def check(client: httpx.AsyncClient, tracked: str, notify) -> str | None:
    """Fetch the landing page; alert when a newer release exists. Returns the
    newest version seen, or None when the page could not be read."""
    try:
        resp = await client.get(PAGE_URL, timeout=20, follow_redirects=True)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        log.warning("zcode release check failed: %s", exc)
        return None
    latest = newest_version(resp.text)
    if latest is None:
        log.warning("zcode release check: no release links found on %s", PAGE_URL)
        return None
    if _key(latest) > _key(tracked):
        msg = (f"ZCode {latest} is out; this gateway presents {tracked}. Capture the "
               f"new client's request and update the fingerprint before z.ai "
               f"starts refusing the old one.")
        log.warning(msg)
        notify("zcode_release", msg, level="warning")
    return latest
