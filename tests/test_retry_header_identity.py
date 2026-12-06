"""Each attempt on a retried turn is one coherent client identity: its own
account, device and session. The session id in the headers must equal the one
inside the body's metadata.user_id, and the query/request/trace ids must be
new every attempt. Model calls carry no x-device-mid (the device rides in the
body metadata). Reusing one session id across accounts would pair it with two
different devices."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from test_inference_audit import MODEL, START, STOP, response, service_for
from zcode_gateway.pool import Account

BUSY = dict(status=529, error={'code': '1305', 'message': 'busy'})


@pytest.mark.asyncio
async def test_each_retry_attempt_is_a_coherent_identity(monkeypatch):
    accounts = [Account(id=n, access_token=f'dummy-{n}', notes={'device_mid': f'dev-{n}'})
                for n in ('a', 'b', 'c')]
    service, _ = service_for([response(**BUSY), response(**BUSY), response(START, STOP)], accounts)
    service.cfg.upstream.max_attempts = service.cfg.upstream.overload_max_attempts = 3
    monkeypatch.setattr('zcode_gateway.service.wait_for_retry', AsyncMock())
    handle = await asyncio.wait_for(
        service.open_stream({'messages': [{'role': 'user', 'content': 'hi'}]}, model=MODEL), 5)
    try:
        calls = service.client.calls
        assert len(calls) == 3                                   # the retries really happened
        for headers, body in calls:
            identity = json.loads(body['metadata']['user_id'])
            assert identity['session_id'] == headers['x-session-id']   # header matches body
            assert identity['device_id'] == 'dev-' + headers['authorization'].split('-')[-1]
            assert 'x-device-mid' not in headers                 # model calls omit it
        sent = [h for h, _ in calls]
        for name in ('x-session-id', 'x-query-id', 'x-request-id', 'x-zcode-trace-id'):
            assert len({h[name] for h in sent}) == 3, name       # new ids every attempt
    finally:
        await service._close(handle)
        await service.pool.aclose()
