import time
from collections.abc import Iterator

import pytest

from httpdantic import (
    DEFAULT,
    ApiClient,
    AsyncConnectionPool,
    BaseRequest,
    ConnectionPool,
    PreparedRequest,
    ReadTimeout,
    Timeout,
    TimeoutException,
    get,
)
from httpdantic.auth import Auth, AuthFlow, fetch
from httpdantic.retry import RetryLimitExceededError, RetryPolicy, exponential, retry_if_exception_type


@get("/slow")
class GetSlow(BaseRequest[str]):
    seconds: float


@get("/slow", timeout=0.1)
class GetSlowImpatiently(BaseRequest[str]):
    seconds: float


@pytest.fixture
def pool() -> Iterator[ConnectionPool]:
    with ConnectionPool() as pool:
        yield pool


def test_timeout_phases() -> None:
    assert Timeout(5) == Timeout(5, connect=5, read=5, write=5, pool=5)
    phases = Timeout(10, connect=3, pool=None)
    assert (phases.connect, phases.read, phases.write, phases.pool) == (3, 10, 10, None)
    assert Timeout(None).extension() == {"connect": None, "read": None, "write": None, "pool": None}


def test_clients_time_out_after_five_seconds_by_default() -> None:
    assert ApiClient.timeout == Timeout(5.0)


def test_client_timeout_ends_a_slow_request(pool: ConnectionPool, base_url: str) -> None:
    started = time.perf_counter()
    with pytest.raises(ReadTimeout):
        ApiClient(pool, base_url=base_url, timeout=0.1).send(GetSlow(seconds=1))
    assert time.perf_counter() - started < 0.9


def test_timeout_resolves_from_call_then_request_class_then_client(pool: ConnectionPool, base_url: str) -> None:
    patient = ApiClient(pool, base_url=base_url, timeout=Timeout(2))
    assert patient.send(GetSlow(seconds=0.2)) == "done"
    with pytest.raises(ReadTimeout):
        patient.send(GetSlowImpatiently(seconds=0.5))
    assert patient.send(GetSlowImpatiently(seconds=0.2), timeout=2) == "done"
    with pytest.raises(ReadTimeout):
        patient.send(GetSlow(seconds=0.5), timeout=Timeout(2, read=0.1))


def test_none_waits_forever(pool: ConnectionPool, base_url: str) -> None:
    assert ApiClient(pool, base_url=base_url, timeout=0.1).send(GetSlow(seconds=0.3), timeout=None) == "done"
    assert ApiClient(pool, base_url=base_url).prepare(GetSlow(seconds=0), timeout=None).timeout is None


def test_timeouts_are_retried_as_transient_errors(pool: ConnectionPool, base_url: str) -> None:
    retry: RetryPolicy = {retry_if_exception_type(TimeoutException): exponential(multiplier=0).stop_after_attempt(2)}
    with pytest.raises(RetryLimitExceededError) as raised:
        ApiClient(pool, base_url=base_url, timeout=0.1, retry=retry).send(GetSlow(seconds=0.5))
    assert isinstance(raised.value.__cause__, ReadTimeout)


def test_requests_an_auth_flow_sends_get_their_own_timeout(pool: ConnectionPool, base_url: str) -> None:
    class SlowTokenAuth(Auth):
        def flow(self, request: PreparedRequest) -> AuthFlow:
            yield from fetch(GetSlowImpatiently(seconds=0.5))  # The request class's 0.1 seconds, not the call's.
            yield request

    with pytest.raises(ReadTimeout):
        ApiClient(pool, base_url=base_url, auth=SlowTokenAuth()).send(GetSlow(seconds=0), timeout=2)


def test_requests_an_auth_flow_builds_take_the_calls_timeout(pool: ConnectionPool, base_url: str) -> None:
    class RawRequestAuth(Auth):
        def flow(self, request: PreparedRequest) -> AuthFlow:
            assert PreparedRequest("GET", "/").timeout is DEFAULT
            yield PreparedRequest("GET", f"{base_url}/slow?seconds=0.5")
            yield request

    with pytest.raises(ReadTimeout):
        ApiClient(pool, base_url=base_url, auth=RawRequestAuth()).send(GetSlow(seconds=0), timeout=0.1)


@pytest.mark.anyio
async def test_async_timeout(base_url: str) -> None:
    async with AsyncConnectionPool() as pool:
        client = ApiClient(pool, base_url=base_url, timeout=0.1)
        with pytest.raises(ReadTimeout):
            await client.send(GetSlow(seconds=1))
        assert await client.send(GetSlow(seconds=0.2), timeout=2) == "done"


def test_requests_a_nested_auth_flow_builds_take_the_fetched_requests_timeout(pool: ConnectionPool, base_url: str) -> None:
    class RawTokenAuth(Auth):
        def flow(self, request: PreparedRequest) -> AuthFlow:
            yield PreparedRequest(
                "GET", f"{base_url}/slow?seconds=0.5"
            )  # Built here, so it takes GetTokenWithAuth's 0.1 seconds.
            yield request

    @get("/slow", auth=RawTokenAuth(), timeout=0.1)
    class GetTokenWithAuth(BaseRequest[str]):
        seconds: float

    class FetchingAuth(Auth):
        def flow(self, request: PreparedRequest) -> AuthFlow:
            yield from fetch(GetTokenWithAuth(seconds=0))
            yield request

    with pytest.raises(ReadTimeout):
        ApiClient(pool, base_url=base_url, auth=FetchingAuth()).send(GetSlow(seconds=0), timeout=None)
