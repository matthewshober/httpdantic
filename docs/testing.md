# Testing

`MockPool` is a connection pool whose responses come from a function, so tests run a client without a server. The function gets each request as sent, auth headers included, and its response goes through the client like a real one. `AsyncMockPool` does the same for async clients and also takes a coroutine function. These tests use the `DummyJSON` client from the [README](../README.md):

```python
from httpdantic import PreparedRequest, Response
from httpdantic.testing import MockPool


def fake_dummyjson(request: PreparedRequest) -> Response:
    assert request.url == "https://dummyjson.com/products/1"
    return Response(status_code=200, body=b'{"id": 1, "title": "Lamp", "price": 9.5}')


def test_get_product() -> None:
    with MockPool(fake_dummyjson) as pool:
        assert DummyJSON(pool).get_product(id=1).title == "Lamp"
```

A handler can record what it was sent and answer differently each time, to test auth, retries and failures. This one fails once with a 503, then succeeds. It uses `BearerAuth`, from the [auth guide](auth.md), and a [retry policy](timeouts-and-retries.md#retries), which later guides explain:

```python
from httpdantic.auth import BearerAuth
from httpdantic.retry import RetryPolicy, exponential, retry_if_response_status_code
from httpdantic.testing import AsyncMockPool


def test_a_transient_failure_is_retried() -> None:
    sent: list[PreparedRequest] = []

    def flaky(request: PreparedRequest) -> Response:
        sent.append(request)
        if len(sent) == 1:
            return Response(status_code=503)
        return Response(status_code=200, body=b'{"id": 1, "title": "Lamp", "price": 9.5}')

    no_wait: RetryPolicy = {retry_if_response_status_code(503): exponential(multiplier=0)}
    with MockPool(flaky) as pool:
        shop = DummyJSON(pool, auth=BearerAuth("token"), retry=no_wait)
        assert shop.get_product(id=1).title == "Lamp"
    assert len(sent) == 2
    assert dict(sent[0].headers)["Authorization"] == "Bearer token"
```

`exponential(multiplier=0)` retries without waiting, so the test stays fast. To simulate a request that gets no response, raise one of httpdantic's `TransportError`s from the handler, such as `ConnectError("refused", request)`: retry conditions and `except RequestError` treat it as a real failure.

An async test needs an async test plugin. anyio's pytest plugin is installed with httpdantic, whose async pools run on anyio, so `pytest.mark.anyio` works without installing anything else. An `AsyncMockPool` handler can be a plain function or a coroutine function:

```python
import pytest


@pytest.mark.anyio
async def test_get_product_async() -> None:
    async def fake(request: PreparedRequest) -> Response:
        return Response(status_code=200, body=b'{"id": 1, "title": "Lamp", "price": 9.5}')

    async with AsyncMockPool(fake) as pool:
        assert (await DummyJSON(pool).get_product(id=1)).title == "Lamp"
```
