import json
import pickle
from typing import Any

import httpcore2
import pytest
from typing_extensions import override

from httpdantic import (
    ApiClient,
    AsyncConnectionPool,
    BaseRequest,
    ConnectError,
    ConnectionPool,
    HTTPError,
    HTTPStatusError,
    NetworkError,
    PoolT,
    PreparedRequest,
    ProtocolError,
    ReadTimeout,
    RemoteProtocolError,
    RequestError,
    Response,
    TimeoutException,
    TransportError,
    get,
)
from httpdantic.auth import Auth, AuthFlow, fetch
from httpdantic.retry import RetryLimitExceededError


class ServiceError(HTTPStatusError):
    """Anything that went wrong talking to the service."""


class NotFoundError(ServiceError):
    status_codes = {404}


class ForbiddenError(ServiceError):
    status_codes = {403}


class RateLimitedError(ServiceError):
    @classmethod
    @override
    def matches(cls, response: Response) -> bool:
        return response.status_code in {403, 429} and response.headers.get("x-ratelimit-remaining") == "0"


class InvalidGrantError(ServiceError):
    """An OAuth error, told apart from other 400s only by the body."""

    @classmethod
    @override
    def matches(cls, response: Response) -> bool:
        return response.status_code == 400 and json.loads(response.body).get("error") == "invalid_grant"


class RepoNotFoundError(NotFoundError):
    pass


@get("/flaky/{key}")
class GetStatus(BaseRequest[str]):
    key: str
    status: int
    fail: int = 1
    body: str | None = None
    header: str | None = None


@get("/flaky/{key}", errors=[RepoNotFoundError])
class GetRepo(GetStatus):
    pass


class Service(ApiClient[PoolT]):
    errors = [RateLimitedError, ForbiddenError, NotFoundError, InvalidGrantError, ServiceError]


@pytest.fixture
def pool() -> Any:
    with ConnectionPool() as pool:
        yield pool


def raised_by(client: ApiClient[ConnectionPool], request: BaseRequest[Any], **kwargs: Any) -> HTTPStatusError:
    with pytest.raises(HTTPStatusError) as raised:
        client.send(request, **kwargs)
    return raised.value


def test_error_message_previews_long_bodies() -> None:
    request = GetStatus(key="k", status=500)
    long_body = Response(url="http://test/x", status_code=500, headers={}, body=b"line one\n  " + b"x" * 400)
    message = str(HTTPStatusError(request, long_body))
    assert message.startswith("GET http://test/x returned 500: line one xxx")
    assert message.endswith("...") and len(message) < 400
    empty_body = Response(url="http://test/x", status_code=500, headers={}, body=b"")
    assert str(HTTPStatusError(request, empty_body)) == "GET http://test/x returned 500"


def test_first_matching_error_class_is_raised(pool: ConnectionPool, base_url: str) -> None:
    service = Service(pool, base_url=base_url)
    not_found = raised_by(service, GetStatus(key="first-404", status=404))
    assert type(not_found) is NotFoundError
    assert not_found.response.status_code == 404
    assert str(not_found) == f"GET {base_url}/flaky/first-404 returned 404: try again"
    assert type(raised_by(service, GetStatus(key="first-503", status=503))) is ServiceError
    assert type(raised_by(ApiClient(pool, base_url=base_url), GetStatus(key="plain-404", status=404))) is HTTPStatusError


def test_same_status_different_errors(pool: ConnectionPool, base_url: str) -> None:
    service = Service(pool, base_url=base_url)
    limited = GetStatus(key="same-403-limited", status=403, header="X-RateLimit-Remaining:0")
    assert type(raised_by(service, limited)) is RateLimitedError
    assert type(raised_by(service, GetStatus(key="same-403-forbidden", status=403))) is ForbiddenError
    grant = GetStatus(key="same-400-grant", status=400, body='{"error": "invalid_grant"}')
    assert type(raised_by(service, grant)) is InvalidGrantError
    client = GetStatus(key="same-400-client", status=400, body='{"error": "invalid_client"}')
    assert type(raised_by(service, client)) is ServiceError


def test_request_and_call_errors_are_tried_first(pool: ConnectionPool, base_url: str) -> None:
    service = Service(pool, base_url=base_url)
    assert type(raised_by(service, GetRepo(key="request-404", status=404))) is RepoNotFoundError
    assert type(raised_by(service, GetRepo(key="request-403", status=403))) is ForbiddenError
    assert type(raised_by(service, GetRepo(key="call-404", status=404), errors=[ForbiddenError, ServiceError])) is ServiceError
    instance = Service(pool, base_url=base_url, errors=[RepoNotFoundError])
    assert type(raised_by(instance, GetStatus(key="instance-404", status=404))) is RepoNotFoundError


def test_fetch_raises_matching_errors_inside_the_flow(pool: ConnectionPool, base_url: str) -> None:
    caught: list[HTTPStatusError] = []

    class TokenAuth(Auth):
        def flow(self, request: PreparedRequest) -> AuthFlow:
            try:
                yield from fetch(GetStatus(key="fetch-404", status=404))
            except NotFoundError as error:
                caught.append(error)
            yield request

    class Uncaught(Auth):
        def flow(self, request: PreparedRequest) -> AuthFlow:
            yield from fetch(GetStatus(key="fetch-400", status=400, body='{"error": "invalid_grant"}'))
            yield request

    @get("/text")
    class GetText(BaseRequest[str]):
        pass

    assert Service(pool, base_url=base_url, auth=TokenAuth()).send(GetText()) == "hello"
    assert [type(error) for error in caught] == [NotFoundError]
    assert type(raised_by(Service(pool, base_url=base_url, auth=Uncaught()), GetText())) is InvalidGrantError


@pytest.mark.anyio
async def test_async_errors(base_url: str) -> None:
    async with AsyncConnectionPool() as pool:
        with pytest.raises(NotFoundError):
            await Service(pool, base_url=base_url).send(GetStatus(key="async-404", status=404))


def test_headers_are_case_insensitive() -> None:
    response = Response(
        url="http://test", status_code=200, headers=[("X-Rate", "1"), ("set-cookie", "a=1"), ("Set-Cookie", "b=2")], body=b""
    )
    assert response.headers["x-rate"] == response.headers["X-RATE"] == "1"
    assert "X-RATE" in response.headers and response.headers.get("missing") is None
    assert list(response.headers) == ["X-Rate", "set-cookie"]
    assert response.headers["Set-Cookie"] == "a=1, b=2"
    assert dict(Response(url="", status_code=200, headers={"A": "1"}, body=b"").headers) == {"A": "1"}


def test_errors_survive_pickling() -> None:
    response = Response(status_code=404, headers=(("Content-Type", "text/plain"),), body=b"gone", url="https://x.test/a")
    error = RepoNotFoundError(GetStatus(key="a", status=404), response)
    error.add_note("while syncing")
    copy = pickle.loads(pickle.dumps(error))
    assert (type(copy), str(copy), copy.request, copy.response, copy.__notes__) == (
        RepoNotFoundError,
        str(error),
        error.request,
        response,
        ["while syncing"],
    )
    limit = pickle.loads(pickle.dumps(RetryLimitExceededError("Gave up", response)))
    assert (str(limit), limit.result) == ("Gave up", response)


def test_transport_failures_raise_httpdantic_errors(pool: ConnectionPool) -> None:
    with pytest.raises(ConnectError) as raised:
        ApiClient(pool, base_url="http://127.0.0.1:9").send(GetStatus(key="unreachable", status=200))
    error = raised.value
    assert isinstance(error, NetworkError | TransportError | RequestError | HTTPError)
    assert isinstance(error.__cause__, httpcore2.ConnectError)
    assert error.request.url.startswith("http://127.0.0.1:9/flaky/unreachable")
    copy = pickle.loads(pickle.dumps(error))
    assert (type(copy), str(copy), copy.request) == (ConnectError, str(error), error.request)


def test_every_error_is_an_http_error() -> None:
    assert issubclass(HTTPStatusError, HTTPError)
    assert issubclass(RetryLimitExceededError, HTTPError)
    assert issubclass(ReadTimeout, TimeoutException)
    assert issubclass(RemoteProtocolError, ProtocolError)
