"""ZCode release watcher: parses the landing page, alerts only on a newer build."""
import httpx
import pytest

from zcode_gateway.zcode_watch import check, newest_version

PAGE = ('<a href="https://cdn-zcode.z.ai/zcode/electron/releases/3.19.1/windows-x64/ZCode-3.19.1-win-x64.exe">'
        '<a href="https://cdn-zcode.z.ai/zcode/electron/releases/4.1.2/windows-x64/ZCode-4.1.2-win-x64.exe">'
        '<a href="https://cdn-zcode.z.ai/zcode/electron/releases/4.10.0/linux-x64/latest.yml">')


def test_newest_is_numeric_not_textual():
    assert newest_version(PAGE) == "4.10.0"          # 4.10.0 > 4.1.2
    assert newest_version("<html></html>") is None


async def _run(tracked, html, status=200):
    seen = []
    transport = httpx.MockTransport(lambda r: httpx.Response(status, text=html))
    async with httpx.AsyncClient(transport=transport) as c:
        latest = await check(c, tracked, lambda *a, **k: seen.append((a, k)))
    return latest, seen


@pytest.mark.asyncio
async def test_alerts_only_when_newer():
    latest, seen = await _run("4.1.2", PAGE)
    assert latest == "4.10.0" and len(seen) == 1 and seen[0][0][0] == "zcode_release"
    latest, seen = await _run("4.10.0", PAGE)
    assert latest == "4.10.0" and seen == []


@pytest.mark.asyncio
async def test_unreadable_page_is_quiet():
    assert (await _run("4.1.2", "nope"))[1] == []
    latest, seen = await _run("4.1.2", PAGE, status=503)
    assert latest is None and seen == []
