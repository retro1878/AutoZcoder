"""A start re-tests a stale inbox instead of refusing when that is all that is missing."""
from zcode_gateway.generator import GeneratorManager

READY = {"domains": ["a.sbs"], "routing_done": ["a.sbs"], "active": "a.sbs",
         "inbox_url": "https://w.example/inbox", "inbox_secret": "s3cret"}


def _mgr(cfg, verify_ok):
    m = GeneratorManager.__new__(GeneratorManager)
    m.mail_cfg = dict(cfg)
    m._save_mail_config = lambda: None
    calls = []
    m._verify_inbox = lambda url, secret: calls.append(url) or {"ok": verify_ok}
    return m, calls


def test_stale_inbox_is_rechecked_and_passes():
    m, calls = _mgr({**READY, "inbox_ok": False}, True)
    m._recheck_inbox_if_stale()
    assert calls and m._mail_ready(m.mail_cfg)


def test_dead_inbox_still_refuses():
    m, _ = _mgr({**READY, "inbox_ok": False}, False)
    m._recheck_inbox_if_stale()
    assert not m._mail_ready(m.mail_cfg)


def test_no_recheck_when_routing_missing_or_already_ok():
    m, calls = _mgr({**READY, "routing_done": [], "inbox_ok": False}, True)
    m._recheck_inbox_if_stale()
    m2, calls2 = _mgr({**READY, "inbox_ok": True}, True)
    m2._recheck_inbox_if_stale()
    assert calls == [] and calls2 == []
