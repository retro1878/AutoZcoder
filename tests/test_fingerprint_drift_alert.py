"""'client not supported' on two accounts = fingerprint drift, alert once."""
import pytest

from test_inference_audit import MODEL, service_for
from zcode_gateway.notify import NotificationCenter
from zcode_gateway.pool import Account

MSG = "This client is not supported. Please use the official ZCode client."


@pytest.mark.asyncio
async def test_two_accounts_raise_fingerprint_drift():
    service, _ = service_for([], accounts=[Account(id='a', access_token='t-a'),
                                           Account(id='b', access_token='t-b')])
    center = NotificationCenter()
    service.pool.attach_notifications(center)
    a, b = await service.pool.find('a'), await service.pool.find('b')
    await service._apply_error(a, MODEL, 405, '3012', MSG)
    assert not [e for e in center.list() if e['category'] == 'fingerprint_drift']
    await service._apply_error(a, MODEL, 405, '3012', MSG)       # same account again: still one
    assert not [e for e in center.list() if e['category'] == 'fingerprint_drift']
    await service._apply_error(b, MODEL, 405, '3012', MSG)
    drift = [e for e in center.list() if e['category'] == 'fingerprint_drift']
    assert len(drift) == 1 and drift[0]['level'] == 'error'
    await service.pool.aclose()


@pytest.mark.asyncio
async def test_suspension_is_not_drift():
    service, _ = service_for([], accounts=[Account(id='a', access_token='t-a'),
                                           Account(id='b', access_token='t-b')])
    center = NotificationCenter()
    service.pool.attach_notifications(center)
    for acct in ('a', 'b'):
        await service._apply_error(await service.pool.find(acct), MODEL, 405, '3012',
                                   "account has been suspended for misusing the Start Plan")
    assert not [e for e in center.list() if e['category'] == 'fingerprint_drift']
    await service.pool.aclose()
