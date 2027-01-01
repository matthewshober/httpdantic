import logging
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

import pytest
from conftest import Site, download
from pydantic import BaseModel

from httpdantic import (
    ApiClient,
    AsyncConnectionPool,
    BaseRequest,
    ConnectionPool,
    HTTPStatusError,
    PreparedRequest,
    RemoteProtocolError,
    Response,
    TooManyRedirects,
    get,
    post,
    put,
)
from httpdantic.auth import Auth, AuthFlow, BearerAuth, FunctionAuth
from httpdantic.testing import AsyncMockPool, MockPool


class Echo(BaseModel):
    path: str


@get("/redirect")
class Redirect(BaseRequest[Echo]):
    to: str
    status: int | None = None


@get("/redirect", follow_redirects=True)
class AlwaysFollow(Redirect):
    pass


@get("/loop")
class Loop(BaseRequest[str]):
    pass


@post("/jump", follow_redirects=True)
class Jump(BaseRequest[str]):
    name: str = "widget"


@put("/jump", follow_redirects=True)
class PutJump(BaseRequest[str]):
    name: str = "widget"


@get("/jump", follow_redirects=True)
class GetJump(BaseRequest[str]):
    pass


@pytest.fixture
def pool() -> Iterator[ConnectionPool]:
    with ConnectionPool() as pool:
        yield pool


# Following redirects.


def test_redirects_are_not_followed_by_default(pool: ConnectionPool, base_url: str) -> None:
    with pytest.raises(HTTPStatusError) as raised:
        ApiClient(pool, base_url=base_url).send(Redirect(to="/echo/target"))
    assert raised.value.response.status_code == 302
    assert raised.value.response.headers["Location"] == "/echo/target"


def test_settings_resolve_from_call_then_class_then_client(pool: ConnectionPool, base_url: str) -> None:
    client = ApiClient(pool, base_url=base_url)
    assert client.send(AlwaysFollow(to="/echo/class")).path == "/echo/class"
    assert client.send(Redirect(to="/echo/call"), follow_redirects=True).path == "/echo/call"
    with pytest.raises(HTTPStatusError):
        client.send(AlwaysFollow(to="/echo/class"), follow_redirects=False)

    class Following(ApiClient[Any]):
        follow_redirects = True

    assert Following(pool, base_url=base_url).send(Redirect(to="/echo/client")).path == "/echo/client"


def test_follows_relative_and_absolute_locations(pool: ConnectionPool, base_url: str, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="httpdantic")
    client = ApiClient(pool, base_url=base_url, follow_redirects=True)
    assert client.send(Redirect(to="/echo/relative")).path == "/echo/relative"
    assert client.send(Redirect(to=f"{base_url}/echo/absolute")).path == "/echo/absolute"
    assert [record.getMessage().split(" (")[0].rsplit(" ", 2)[-2:] for record in caplog.records[:2]] == [
        ["->", "302"],
        ["->", "200"],
    ]


def test_the_response_is_for_the_last_request(pool: ConnectionPool, base_url: str) -> None:
    @get("/redirect", follow_redirects=True)
    class RawRedirect(BaseRequest[Response]):
        to: str

    response = ApiClient(pool, base_url=base_url).send(RawRedirect(to="/echo/last"))
    assert response.url == f"{base_url}/echo/last"
    assert response.request is not None
    assert response.request.url == response.url


@pytest.mark.parametrize(
    ("request_class", "status", "method"),
    [
        (Jump, 301, "GET"),
        (Jump, 302, "GET"),
        (Jump, 303, "GET"),
        (Jump, 307, "POST"),
        (Jump, 308, "POST"),
        (PutJump, 301, "PUT"),
        (PutJump, 302, "GET"),
        (PutJump, 303, "GET"),
        (PutJump, 307, "PUT"),
    ],
)
def test_which_redirects_keep_the_method_and_body(request_class: type[BaseRequest[str]], status: int, method: str) -> None:
    site = Site("/landing", status=status)
    assert ApiClient(MockPool(site), base_url="https://api.test").send(request_class()) == "arrived"
    followed = site.sent[1]
    kept = method != "GET"
    assert (followed.method, followed.body) == (method, site.sent[0].body if kept else None)
    assert any(name.lower() == "content-type" for name, _ in followed.headers) is kept


class Recorder:
    """A `MockPool` handler that redirects `/hop/N` to `/hop/N-1` and records requests."""

    def __init__(self) -> None:
        self.sent: list[PreparedRequest] = []

    def __call__(self, request: PreparedRequest) -> Response:
        self.sent.append(request)
        hops = int(urlsplit(request.url).path.rsplit("/", 1)[-1])
        if hops:
            return Response(status_code=302, headers={"Location": f"/hop/{hops - 1}"})
        return Response(status_code=200, body=b"arrived")


@get("/hop/{hops}")
class Hop(BaseRequest[str]):
    hops: int


def test_max_redirects_is_the_most_followed() -> None:
    client = ApiClient(MockPool(Recorder()), base_url="https://api.test", follow_redirects=True, max_redirects=3)
    assert client.send(Hop(hops=3)) == "arrived"
    with pytest.raises(TooManyRedirects, match="exceeded 3 redirects") as raised:
        client.send(Hop(hops=4))
    assert raised.value.request.url == "https://api.test/hop/0"  # The request it would have sent next, as in httpx.


class Rebuild(Auth):
    """Sends a request it builds itself, leaving its settings to the request the flow is for."""

    def flow(self, request: PreparedRequest) -> AuthFlow:
        yield PreparedRequest(request.method, request.url, request.headers)


def test_requests_an_auth_flow_builds_follow_as_the_request_does() -> None:
    client = ApiClient(MockPool(Recorder()), base_url="https://api.test", auth=Rebuild())
    assert client.send(Hop(hops=2), follow_redirects=True) == "arrived"
    with pytest.raises(HTTPStatusError):
        client.send(Hop(hops=2))


def test_streams_follow_redirects(pool: ConnectionPool, base_url: str) -> None:
    client = ApiClient(pool, base_url=base_url, follow_redirects=True)
    with client.stream(Redirect(to="/download?size=100000", status=307)) as response:
        assert response.url == f"{base_url}/download?size=100000"
        assert response.read() == download(100_000)


@pytest.mark.anyio
async def test_async_redirects(base_url: str) -> None:
    async with AsyncConnectionPool() as pool:
        client = ApiClient(pool, base_url=base_url, follow_redirects=True, max_redirects=2)
        assert (await client.send(Redirect(to="/echo/async"))).path == "/echo/async"
        async with client.stream(Redirect(to="/download?size=10")) as response:
            assert await response.aread() == download(10)
        with pytest.raises(TooManyRedirects):
            await client.send(Loop())


def test_a_redirect_without_a_location_is_the_response() -> None:
    def no_location(request: PreparedRequest) -> Response:
        return Response(status_code=302)

    with pytest.raises(HTTPStatusError) as raised:
        ApiClient(MockPool(no_location), base_url="https://api.test").send(GetJump())
    assert raised.value.response.status_code == 302


@pytest.mark.parametrize(
    "location",
    ["http://api.test:99999/x", "http://[::1/x", "http://api.test:port/x", "https://", "https:///other", "https:", "//"],
)
def test_an_invalid_location_is_a_protocol_error(location: str) -> None:
    site = Site(location, status=307)
    with pytest.raises(RemoteProtocolError, match="not a valid URL") as raised:
        ApiClient(MockPool(site), base_url="https://api.test").send(Jump())
    assert raised.value.request.url == "https://api.test/jump"
    assert [request.method for request in site.sent] == ["POST"]


# What a redirect to another origin leaves behind.


@pytest.mark.parametrize(
    ("origin", "target", "keeps"),
    [
        ("https://api.test", "/landing", True),
        ("https://api.test", "https://api.test:443/landing", True),
        ("https://api.test", "https://api.test:8443/landing", False),
        ("http://api.test", "https://api.test/landing", True),
        ("http://api.test", "https://api.test:8443/landing", False),
        ("https://api.test", "http://api.test/landing", False),
        ("https://api.test", "https://other.test/landing", False),
    ],
)
def test_which_redirects_keep_credentials(origin: str, target: str, keeps: bool) -> None:
    site = Site(target)
    ApiClient(MockPool(site), base_url=origin, auth=BearerAuth("secret")).send(GetJump())
    assert [dict(request.headers).get("Authorization") for request in site.sent] == [
        "Bearer secret",
        "Bearer secret" if keeps else None,
    ]


@pytest.mark.anyio
async def test_a_redirect_to_another_origin_drops_every_credential() -> None:
    site, async_site = Site("https://other.test/landing"), Site("https://other.test/landing")
    add_key = FunctionAuth(lambda request: request.with_header("X-Api-Key", "secret"))
    headers = {"Cookie": "session=1", "Proxy-Authorization": "Basic x", "Host": "api.test", "X-Trace": "kept"}
    ApiClient(MockPool(site), base_url="https://api.test", auth=add_key).send(GetJump(), headers=headers)
    await ApiClient(AsyncMockPool(async_site), base_url="https://api.test", auth=add_key).send(GetJump(), headers=headers)
    for sent in (site.sent, async_site.sent):
        first, second = (dict(request.headers) for request in sent)
        assert first["X-Api-Key"] == "secret"
        assert first["Host"] == "api.test"
        assert second == {"Host": "other.test", "X-Trace": "kept", "Accept-Encoding": second["Accept-Encoding"]}


def test_a_body_is_never_resent_to_another_origin() -> None:
    site = Site("https://other.test/landing", status=307)
    with pytest.raises(HTTPStatusError) as raised:
        ApiClient(MockPool(site), base_url="https://api.test").send(Jump())
    assert raised.value.response.status_code == 307
    assert [request.url for request in site.sent] == ["https://api.test/jump"]
