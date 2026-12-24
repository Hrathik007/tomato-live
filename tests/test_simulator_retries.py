import asyncio

import httpx

from scripts.simulator import Runner


def test_connect_failure_is_retried_before_request():
    attempts = 0

    async def transport(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(200, request=request)

    async def run():
        async with httpx.AsyncClient(
            base_url="https://example.test", transport=httpx.MockTransport(transport)
        ) as client:
            runner = Runner(client, 1)
            response = await runner.request("GET", "/live")
            assert response.status_code == 200
            assert runner.connect_retries == 1
            assert runner.exceptions == 0

    asyncio.run(run())
    assert attempts == 2


def test_certificate_failure_is_not_retried():
    attempts = 0

    async def transport(request):
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError("certificate verify failed", request=request)

    async def run():
        async with httpx.AsyncClient(
            base_url="https://example.test", transport=httpx.MockTransport(transport)
        ) as client:
            runner = Runner(client, 1)
            assert await runner.request("GET", "/live") is None
            assert runner.connect_retries == 0
            assert runner.exceptions == 1

    asyncio.run(run())
    assert attempts == 1
