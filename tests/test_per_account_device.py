"""Each account reports its own device upstream, never the gateway-wide id."""
from types import SimpleNamespace

from zcode_gateway.config import Fingerprint
from zcode_gateway.zcode_device import account_device_mid, token_device_mid


def test_token_device_matches_generator_signup_device():
    import uuid
    # generator/plan_check.per_account_device_mid: the device used at signup
    expected = str(uuid.uuid5(uuid.NAMESPACE_URL, 'zcode-device:tok-a'))
    assert token_device_mid('tok-a') == expected
    assert token_device_mid('tok-a') != token_device_mid('tok-b')


def test_accounts_without_a_saved_device_get_distinct_stable_ids():
    shared = Fingerprint().device_mid
    a = SimpleNamespace(id='acc-1', notes={})
    b = SimpleNamespace(id='acc-2', notes={'device_mid': ''})
    ids = {account_device_mid(a), account_device_mid(b)}
    assert len(ids) == 2 and shared not in ids
    assert account_device_mid(a) == account_device_mid(SimpleNamespace(id='acc-1', notes=None))
    assert account_device_mid(SimpleNamespace(id='x', notes={'device_mid': 'kept'})) == 'kept'
