"""
Whether a request that may have reached the server is sent again, by a retry guarded with `retry_if_safe_to_resend` or
by `RefreshingTokenAuth` after a 401, including through redirects and requests an auth flow changes or fetches.
"""

from collections.abc import Callable
from dataclasses import replace
from urllib.parse import urlsplit

import httpcore2
import pytest
from conftest import Site

from httpdantic import (
    ApiClient,
    BaseRequest,
    ConnectError,
    HTTPStatusError,
    PreparedRequest,
    ReadTimeout,
    Response,
    get,
    post,
)
from httpdantic.auth import Auth, FunctionAuth, RefreshingTokenAuth, Token, TokenFlow, fetch
from httpdantic.retry import (
    TRANSIENT_EXCEPTIONS,
    RetryPolicy,
    exponential,
    retry_if_exception_type,
    retry_if_response_status_code,
    retry_if_safe_to_resend,
)
from httpdantic.testing import AsyncMockPool, MockPool


@post("/jump", follow_redirects=True)
class Jump(BaseRequest[str]):
    name: str = "widget"


@get("/jump", follow_redirects=True)
class GetJump(BaseRequest[str]):
    pass


SAFE: RetryPolicy = {
    retry_if_safe_to_resend(retry_if_response_status_code(503)): exponential(multiplier=0),
    retry_if_safe_to_resend(retry_if_exception_type(*TRANSIENT_EXCEPTIONS, OSError)): exponential(multiplier=0),
}
"""Retries a 503 or a failed connection, but only for a request that's safe to send again."""


def client(handler: Callable[[PreparedRequest], Response], auth: Auth | None = None) -> ApiClient[MockPool]:
    return ApiClient(MockPool(handler), base_url="https://api.test", auth=auth, retry=SAFE)


# A guarded retry resends a request only if it is safe to, or never reached the server.


@pytest.mark.parametrize(
    ("failure", "raised"),
    [(httpcore2.ReadTimeout("slow"), ReadTimeout), (OSError("connection reset while reading"), OSError)],
    ids=["timeout", "unexpected error"],
)
@pytest.mark.anyio
async def test_a_post_that_may_have_reached_the_server_is_not_resent(failure: Exception, raised: type[Exception]) -> None:
    def failing(request: PreparedRequest) -> Response:
        sent.append(request.method)
        raise failure

    sent: list[str] = []
    with pytest.raises(raised):
        client(failing).send(Jump())
    with pytest.raises(raised):
        await ApiClient(AsyncMockPool(failing), base_url="https://api.test", retry=SAFE).send(Jump())
    assert sent == ["POST", "POST"]


def test_a_post_that_never_reached_the_server_is_retried() -> None:
    def handler(request: PreparedRequest) -> Response:
        sent.append(request.method)
        if len(sent) == 1:
            raise ConnectError("refused", request)
        return Response(status_code=200, body=b"created")

    sent: list[str] = []
    assert client(handler).send(Jump()) == "created"
    assert sent == ["POST", "POST"]


def tenant_path(request: PreparedRequest) -> PreparedRequest:
    return replace(request, url=request.url.replace("api.test/", "api.test/tenant/"))


def query_key(request: PreparedRequest) -> PreparedRequest:
    return replace(request, url=request.url + "?key=secret")


@pytest.mark.parametrize("rewrite", [tenant_path, query_key])
def test_a_post_whose_auth_changes_its_url_is_not_resent(rewrite: Callable[[PreparedRequest], PreparedRequest]) -> None:
    def unavailable(request: PreparedRequest) -> Response:
        sent.append(request.method)
        return Response(status_code=503)

    sent: list[str] = []
    with pytest.raises(HTTPStatusError):
        client(unavailable, auth=FunctionAuth(rewrite)).send(Jump())
    assert sent == ["POST"]


@pytest.mark.anyio
async def test_a_redirected_post_is_never_resent() -> None:
    site = Site("/receipt", status=303, then=[503])
    with pytest.raises(HTTPStatusError, match=r"^GET https://api.test/receipt returned 503"):
        client(site).send(Jump())
    async_site = Site("/receipt", status=303, then=[503])
    with pytest.raises(HTTPStatusError):
        await ApiClient(AsyncMockPool(async_site), base_url="https://api.test", retry=SAFE).send(Jump())
    for sent in (site.sent, async_site.sent):
        assert [request.method for request in sent] == ["POST", "GET"]


def test_a_connect_error_after_a_redirected_post_does_not_resend_it() -> None:
    def handler(request: PreparedRequest) -> Response:
        sent.append(request.method)
        if request.method == "POST":
            return Response(status_code=303, headers={"Location": "/receipt"})
        raise ConnectError("refused", request)

    sent: list[str] = []
    with pytest.raises(ConnectError):
        client(handler).send(Jump())
    assert sent == ["POST", "GET"]


def test_a_redirected_get_is_still_retried() -> None:
    site = Site("/landing", then=[503])
    assert client(site).send(GetJump()) == "arrived"
    assert [request.method for request in site.sent] == ["GET", "GET", "GET", "GET"]


@post("/token")
class IssueToken(BaseRequest[str]):
    pass


class FetchedTokens(RefreshingTokenAuth):
    def fetch_token(self, previous: Token | None) -> TokenFlow:
        return Token((yield from fetch(IssueToken())))


def test_a_token_fetch_does_not_stop_a_guarded_retry() -> None:
    site = Site("/landing", then=[200, 503])
    assert client(site, auth=FetchedTokens()).send(GetJump()) == "arrived"
    assert [(request.method, urlsplit(request.url).path) for request in site.sent] == [
        ("POST", "/token"),
        ("GET", "/jump"),
        ("GET", "/landing"),
        ("GET", "/jump"),
        ("GET", "/landing"),
    ]


# After a 401, `RefreshingTokenAuth` fetches a token and resends only what resending can help.


class Tokens(RefreshingTokenAuth):
    def __init__(self) -> None:
        self.fetched = 0

    def fetch_token(self, previous: Token | None) -> TokenFlow:
        self.fetched += 1
        return Token(f"t{self.fetched}")
        yield  # pragma: no cover


@pytest.mark.parametrize(
    ("request_class", "to", "status", "fetched", "methods"),
    [
        (GetJump, "https://other.test/landing", 302, 1, ["GET", "GET"]),
        (Jump, "/receipt", 303, 1, ["POST", "GET"]),
        (GetJump, "/landing", 302, 2, ["GET", "GET", "GET", "GET"]),
    ],
)
def test_a_redirected_401_refreshes_only_when_resending_can_help(
    request_class: type[BaseRequest[str]], to: str, status: int, fetched: int, methods: list[str]
) -> None:
    site = Site(to, status=status, then=[401])
    auth = Tokens()
    client = ApiClient(MockPool(site), base_url="https://api.test", auth=auth)
    if fetched == 1:
        with pytest.raises(HTTPStatusError):
            client.send(request_class())
    else:
        assert client.send(request_class()) == "arrived"
    assert auth.fetched == fetched
    assert [request.method for request in site.sent] == methods


def test_a_post_redirected_back_to_its_url_is_not_resent_after_a_401() -> None:
    sent: list[str] = []

    def loop(request: PreparedRequest) -> Response:
        path = urlsplit(request.url).path
        sent.append(f"{request.method} {path}")
        if len(sent) == 1:
            return Response(status_code=307, headers={"Location": "/elsewhere"})
        if path == "/elsewhere":
            return Response(status_code=307, headers={"Location": "/jump"})
        return Response(status_code=401)

    auth = Tokens()
    with pytest.raises(HTTPStatusError):
        ApiClient(MockPool(loop), base_url="https://api.test", auth=auth).send(Jump())
    assert sent == ["POST /jump", "POST /elsewhere", "POST /jump"]
    assert auth.fetched == 1
