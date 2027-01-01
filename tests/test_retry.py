import asyncio
import threading
import time
from collections.abc import Callable
from typing import Any

import httpcore2
import pytest

from httpdantic import (
    ApiClient,
    AsyncConnectionPool,
    BaseRequest,
    ConnectError,
    ConnectionPool,
    HTTPStatusError,
    PreparedRequest,
    ReadError,
    Response,
    get,
    post,
)
from httpdantic.auth import Auth, AuthFlow
from httpdantic.retry import (
    TRANSIENT_EXCEPTIONS,
    TRANSIENT_STATUS_CODES,
    RetryLimitExceededError,
    RetryPolicy,
    exponential,
    retry_if_exception_type,
    retry_if_response_status_code,
    wait_until_rate_limit_is_reset,
)
from httpdantic.testing import MockPool

SENT = PreparedRequest("GET", "http://127.0.0.1:9/")
"""A request that transport errors built by hand say they were sending."""


@get("/flaky/{key}")
class GetFlaky(BaseRequest[str]):
    key: str
    fail: int
    status: int = 503


@post("/flaky/{key}")
class PostFlaky(BaseRequest[str]):
    key: str


@get("/flaky/{key}", retry=None)
class GetFlakyNoRetry(GetFlaky):
    pass


ON_503: RetryPolicy = {retry_if_response_status_code(*TRANSIENT_STATUS_CODES): exponential(multiplier=0).stop_after_attempt(5)}


@pytest.fixture
def pool() -> Any:
    with ConnectionPool() as pool:
        yield pool


@pytest.mark.anyio
async def test_retries_until_success(pool: ConnectionPool, base_url: str, hits: Callable[[str], int]) -> None:
    assert ApiClient(pool, base_url=base_url, retry=ON_503).send(GetFlaky(key="until-success", fail=2)) == "ok"
    assert hits("until-success") == 3
    async with AsyncConnectionPool() as async_pool:
        assert await ApiClient(async_pool, base_url=base_url, retry=ON_503).send(GetFlaky(key="async", fail=2)) == "ok"
    assert hits("async") == 3


@pytest.mark.anyio
async def test_gives_up_after_the_stop(pool: ConnectionPool, base_url: str, hits: Callable[[str], int]) -> None:
    retry: RetryPolicy = {retry_if_response_status_code(*TRANSIENT_STATUS_CODES): exponential(multiplier=0)}
    with pytest.raises(RetryLimitExceededError, match="Gave up after 3 attempt") as raised:
        ApiClient(pool, base_url=base_url, retry=retry).send(GetFlaky(key="gives-up", fail=10))
    assert isinstance(raised.value.result, Response) and raised.value.result.status_code == 503
    assert hits("gives-up") == 3
    async with AsyncConnectionPool() as async_pool:
        with pytest.raises(RetryLimitExceededError):
            await ApiClient(async_pool, base_url=base_url, retry=ON_503).send(GetFlaky(key="async-gives-up", fail=10))
    assert hits("async-gives-up") == 5


def test_an_unmatched_result_is_not_retried(pool: ConnectionPool, base_url: str, hits: Callable[[str], int]) -> None:
    with pytest.raises(HTTPStatusError):
        ApiClient(pool, base_url=base_url, retry=ON_503).send(GetFlaky(key="unmatched", fail=1, status=501))
    assert hits("unmatched") == 1
    with pytest.raises(ConnectError):
        ApiClient(pool, base_url="http://127.0.0.1:9", retry=ON_503).send(GetFlaky(key="unreachable", fail=0))


def test_retry_precedence(pool: ConnectionPool, base_url: str) -> None:
    class Retrying(ApiClient[ConnectionPool]):
        retry = ON_503

    with pytest.raises(HTTPStatusError):
        Retrying(pool, base_url=base_url).send(GetFlakyNoRetry(key="route-off", fail=1))
    assert Retrying(pool, base_url=base_url).send(GetFlakyNoRetry(key="call-on", fail=1), retry=ON_503) == "ok"
    with pytest.raises(HTTPStatusError):
        Retrying(pool, base_url=base_url, retry=None).send(GetFlaky(key="instance-off", fail=1))
    assert Retrying(pool, base_url=base_url).send(GetFlaky(key="class-on", fail=1)) == "ok"


def test_retries_exceptions_and_chains_the_last(pool: ConnectionPool) -> None:
    client = ApiClient(
        pool, base_url="http://127.0.0.1:9", retry={retry_if_exception_type(*TRANSIENT_EXCEPTIONS): exponential(multiplier=0)}
    )
    with pytest.raises(RetryLimitExceededError) as raised:
        client.send(GetFlaky(key="unreachable", fail=0))
    assert isinstance(raised.value.__cause__, ConnectError)
    assert raised.value.result is raised.value.__cause__


def test_each_attempt_runs_the_auth_flow(pool: ConnectionPool, base_url: str) -> None:
    class CountingAuth(Auth):
        flows = 0

        def flow(self, request: PreparedRequest) -> AuthFlow:
            self.flows += 1
            yield request

    auth = CountingAuth()
    ApiClient(pool, base_url=base_url, auth=auth, retry=ON_503).send(GetFlaky(key="auth-per-attempt", fail=2))
    assert auth.flows == 3


def test_waits_between_attempts(pool: ConnectionPool, base_url: str) -> None:
    client = ApiClient(
        pool, base_url=base_url, retry={retry_if_response_status_code(*TRANSIENT_STATUS_CODES): exponential(multiplier=0.05)}
    )
    started = time.perf_counter()
    client.send(GetFlaky(key="waits", fail=2))
    assert time.perf_counter() - started >= 0.15


def test_a_wait_that_would_pass_the_deadline_gives_up_at_once() -> None:
    def handler(request: PreparedRequest) -> Response:
        sent.append(time.monotonic())
        return Response(status_code=429, headers={"Retry-After": "3600"})

    sent: list[float] = []
    retry: RetryPolicy = {
        retry_if_response_status_code(429): wait_until_rate_limit_is_reset(floor_seconds=0).stop_after_duration(1)
    }
    with pytest.raises(RetryLimitExceededError, match="after 1 attempt"):
        ApiClient(MockPool(handler), base_url="https://api.test", retry=retry).send(GetFlaky(key="k", fail=0))
    assert len(sent) == 1


def test_failed_attempt_closes_its_auth_flow_before_retrying(base_url: str) -> None:
    class FailingOnce(ConnectionPool):
        failed = False

        def request(self, *args: Any, **kwargs: Any) -> Any:
            if not self.failed:
                self.failed = True
                raise httpcore2.ReadError("dropped")
            return super().request(*args, **kwargs)

    class LockingAuth(Auth):
        def __init__(self) -> None:
            self.lock = threading.Lock()

        def flow(self, request: PreparedRequest) -> AuthFlow:
            # A non-blocking acquire fails the test instead of deadlocking it if the last flow still holds the lock.
            assert self.lock.acquire(blocking=False), "the previous attempt's flow still holds the lock"
            try:
                yield request
            finally:
                self.lock.release()

    retry: RetryPolicy = {retry_if_exception_type(ReadError): exponential(multiplier=0).stop_after_attempt(2)}
    with FailingOnce() as pool:
        client = ApiClient(pool, base_url=base_url, auth=LockingAuth(), retry=retry)
        assert client.send(GetFlaky(key="locking-auth", fail=0)) is not None


@pytest.mark.anyio
async def test_cancelled_attempt_closes_its_auth_flow(base_url: str) -> None:
    class Cancelling(AsyncConnectionPool):
        async def request(self, *args: Any, **kwargs: Any) -> Any:
            raise asyncio.CancelledError

    class LockingAuth(Auth):
        def __init__(self) -> None:
            self.lock = threading.Lock()

        def flow(self, request: PreparedRequest) -> AuthFlow:
            assert self.lock.acquire(blocking=False), "a cancelled attempt's flow still holds the lock"
            try:
                yield request
            finally:
                self.lock.release()

    auth = LockingAuth()
    async with Cancelling() as cancelling:
        with pytest.raises(asyncio.CancelledError):
            await ApiClient(cancelling, base_url=base_url, auth=auth).send(GetFlaky(key="cancelled", fail=0))
    async with AsyncConnectionPool() as pool:
        assert await ApiClient(pool, base_url=base_url, auth=auth).send(GetFlaky(key="cancelled", fail=0)) is not None
