import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Iterator

import httpcore2
import pytest
from conftest import CLIENT_CREDENTIALS, download
from pydantic import BaseModel
from typing_extensions import override

from httpdantic import (
    ApiClient,
    AsyncConnectionPool,
    BaseRequest,
    ConnectionPool,
    Endpoint,
    HTTPStatusError,
    PoolT,
    PoolTimeout,
    PreparedRequest,
    ReadError,
    Response,
    Timeout,
    get,
    post,
)
from httpdantic.auth import Auth, AuthFlow, BasicAuth, fetch
from httpdantic.retry import TRANSIENT_STATUS_CODES, RetryPolicy, exponential, retry_if_response_status_code
from httpdantic.testing import AsyncMockPool, MockPool


@get("/download")
class Download(BaseRequest[bytes]):
    size: int


@get("/missing")
class Missing(BaseRequest[bytes]):
    pass


@get("/flaky/{key}")
class Flaky(BaseRequest[str]):
    key: str
    fail: int


class Files(ApiClient[PoolT]):
    download = Endpoint(Download)


# A streamed response holds its connection until the block exits or it is closed.


def test_an_open_stream_holds_its_connection(base_url: str) -> None:
    with ConnectionPool(max_connections=1) as pool:
        client = Files(pool, base_url=base_url, timeout=Timeout(5.0, pool=0.2))
        with client.download.stream(size=100_000), pytest.raises(PoolTimeout):
            client.download(size=10)


def test_releases_the_connection_whether_or_not_the_body_is_read(base_url: str) -> None:
    with ConnectionPool(max_connections=1) as pool:
        client = Files(pool, base_url=base_url, timeout=Timeout(5.0, pool=1.0))
        for _ in range(3):
            with client.download.stream(size=100_000):
                pass
        with client.download.stream(size=100) as response:
            response.close()
            assert response.is_closed
        assert client.download(size=10) == download(10)


# Everything before the caller's own successful response is read in full: errors, retries and auth flows.


@pytest.mark.anyio
async def test_an_error_response_is_read_in_full_and_raised(base_url: str) -> None:
    with ConnectionPool() as pool:
        with pytest.raises(HTTPStatusError, match="Not Found") as raised, ApiClient(pool, base_url=base_url).stream(Missing()):
            pytest.fail("the block should not run")
        assert raised.value.response.body == b'{"message": "Not Found"}'
    async with AsyncConnectionPool() as async_pool:
        with pytest.raises(HTTPStatusError, match="Not Found"):
            async with ApiClient(async_pool, base_url=base_url).stream(Missing()):
                pytest.fail("the block should not run")


ON_503: RetryPolicy = {retry_if_response_status_code(*TRANSIENT_STATUS_CODES): exponential(multiplier=0).stop_after_attempt(5)}


@pytest.mark.anyio
async def test_retries_until_the_stream_starts(base_url: str, hits: Callable[[str], int]) -> None:
    with (
        ConnectionPool() as pool,
        ApiClient(pool, base_url=base_url, retry=ON_503).stream(Flaky(key="stream", fail=2)) as response,
    ):
        assert response.read() == b"ok"
    assert hits("stream") == 3
    async with AsyncConnectionPool(max_connections=1) as async_pool:
        client = ApiClient(async_pool, base_url=base_url, retry=ON_503, timeout=Timeout(5.0, pool=1.0))
        async with client.stream(Flaky(key="async-stream", fail=2)) as async_response:
            assert await async_response.aread() == b"ok"
    assert hits("async-stream") == 3


class Token(BaseModel):
    access_token: str


@post("/oauth/token", body="form", auth=BasicAuth(*CLIENT_CREDENTIALS))
class GetToken(BaseRequest[Token]):
    grant_type: str = "client_credentials"


@get("/protected")
class Protected(BaseRequest[str]):
    pass


class RetryWithToken(Auth):
    """Sends the request without credentials first, then with a fetched token after a 401."""

    def flow(self, request: PreparedRequest) -> AuthFlow:
        response = yield request
        if response.status_code == 401:
            token = yield from fetch(GetToken())
            yield request.with_header("Authorization", f"Bearer {token.access_token}")


@pytest.mark.anyio
async def test_auth_flows_fetch_in_full_and_retry_before_streaming(base_url: str, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="httpdantic")
    with ConnectionPool() as pool, ApiClient(pool, base_url=base_url, auth=RetryWithToken()).stream(Protected()) as response:
        assert response.read() == b"secret"
        assert response.request.headers[-1][0] == "Authorization"
    assert [record.getMessage().split(" (")[0].split("/", 3)[-1] for record in caplog.records] == [
        "protected -> 401",
        "oauth/token -> 200",
        "protected -> 200",
    ]
    async with AsyncConnectionPool() as async_pool:
        async with ApiClient(async_pool, base_url=base_url, auth=RetryWithToken()).stream(Protected()) as async_response:
            assert await async_response.aread() == b"secret"


class ChallengeAuth(Auth):
    """Reads a token from a challenge request of its own before sending the caller's."""

    def flow(self, request: PreparedRequest) -> AuthFlow:
        challenge = yield PreparedRequest("GET", "https://api.test/challenge")
        self.token = challenge.body
        yield request.with_header("Authorization", challenge.body.decode())


def answer_challenge(request: PreparedRequest) -> Response:
    if request.url.endswith("/challenge"):
        return Response(status_code=200, body=b"token-1")
    return Response(status_code=200, body=dict(request.headers)["Authorization"].encode() + b" accepted")


@pytest.mark.anyio
async def test_a_challenge_the_flow_sends_is_read_in_full() -> None:
    auth = ChallengeAuth()
    with Files(MockPool(answer_challenge), base_url="https://api.test", auth=auth).download.stream(size=1) as response:
        assert response.read() == b"token-1 accepted"
    assert auth.token == b"token-1"
    async_auth = ChallengeAuth()
    async_client = Files(AsyncMockPool(answer_challenge), base_url="https://api.test", auth=async_auth)
    async with async_client.download.stream(size=1) as async_response:
        assert await async_response.aread() == b"token-1 accepted"
    assert async_auth.token == b"token-1"


class SendTwice(Auth):
    def flow(self, request: PreparedRequest) -> AuthFlow:
        yield request
        yield request


def test_a_stream_the_flow_moves_past_is_released(base_url: str) -> None:
    with ConnectionPool(max_connections=1) as pool:
        client = Files(pool, base_url=base_url, auth=SendTwice(), timeout=Timeout(5.0, pool=0.5))
        with client.download.stream(size=100_000) as response:
            assert response.read() == download(100_000)


# Releasing the connection.


class FailingClose:
    """A response body whose connection breaks as it is released."""

    def __iter__(self) -> Iterator[bytes]:
        yield b"body"

    def close(self) -> None:
        raise httpcore2.ReadError("connection reset while closing")

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"body"

    async def aclose(self) -> None:
        raise httpcore2.ReadError("connection reset while closing")


class FailingClosePool(httpcore2.ConnectionPool):
    @override
    def handle_request(self, request: httpcore2.Request) -> httpcore2.Response:
        return httpcore2.Response(200, content=FailingClose())


class AsyncFailingClosePool(httpcore2.AsyncConnectionPool):
    @override
    async def handle_async_request(self, request: httpcore2.Request) -> httpcore2.Response:
        return httpcore2.Response(200, content=FailingClose())


@pytest.mark.anyio
async def test_a_failure_while_closing_is_a_transport_error_unless_another_is_raised() -> None:
    client = Files(FailingClosePool(), base_url="https://api.test")
    with pytest.raises(ReadError, match="while closing"), client.download.stream(size=1) as response:
        assert response.read() == b"body"
    with pytest.raises(ValueError, match="the caller's"), client.download.stream(size=1):
        raise ValueError("the caller's error wins")
    async_client = Files(AsyncFailingClosePool(), base_url="https://api.test")
    with pytest.raises(ReadError, match="while closing"):
        async with async_client.download.stream(size=1) as async_response:
            assert await async_response.aread() == b"body"
    with pytest.raises(ValueError, match="the caller's"):
        async with async_client.download.stream(size=1):
            raise ValueError("the caller's error wins")


class SlowClose:
    """A response body whose release waits for `finish`."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.finish = asyncio.Event()
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"body"

    async def aclose(self) -> None:
        self.started.set()
        await self.finish.wait()
        self.closed = True


class SlowClosePool(httpcore2.AsyncConnectionPool):
    def __init__(self, body: SlowClose) -> None:
        super().__init__()
        self.body = body

    @override
    async def handle_async_request(self, request: httpcore2.Request) -> httpcore2.Response:
        return httpcore2.Response(200, content=self.body)


@pytest.mark.anyio
async def test_cancelling_aclose_still_releases_the_connection() -> None:
    body = SlowClose()
    async with Files(SlowClosePool(body), base_url="https://api.test").download.stream(size=1) as response:
        closing = asyncio.create_task(response.aclose())
        await body.started.wait()
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert response.is_closed
        assert not body.closed
        body.finish.set()
        await response.aclose()
        assert body.closed
