"""Read the device identity stored by the installed ZCode client."""
import json
import uuid
from pathlib import Path


def read_device_mid(path=None):
    path = Path(path) if path else Path.home() / '.zcode/v2/telemetry-state.json'
    try:
        value = json.loads(path.read_text(encoding='utf-8-sig')).get('deviceMid')
        if isinstance(value, str) and value.strip() and all(32 <= ord(c) < 127 for c in value):
            return value
    except (OSError, ValueError, AttributeError):
        pass
    return None


def default_device_mid():
    return read_device_mid() or str(uuid.uuid4())


def token_device_mid(token: str) -> str:
    """Device id for an account minted from `token`: the same uuid5 the
    generator (plan_check.per_account_device_mid) sends during signup, so the
    account keeps one device from signup to chat."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'zcode-device:' + (token or '')))


def account_device_mid(account) -> str:
    """The account's saved device id, else a stable one derived from its id.
    Never the gateway-wide fingerprint id: one device shared by every account
    ties them all together upstream."""
    saved = (getattr(account, 'notes', None) or {}).get('device_mid')
    return saved or str(uuid.uuid5(uuid.NAMESPACE_URL, 'zcode-account:' + str(account.id)))
