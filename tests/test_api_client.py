from collections.abc import Callable
from typing import Annotated, Any, Self

import pytest
from conftest import CLIENT_CREDENTIALS, TOKEN
from pydantic import BaseModel

from httpdantic import (
    DEFAULT,
    ApiClient,
    AsyncConnectionPool,
    BaseRequest,
    ConnectionPool,
    Endpoint,
    Form,
    HTTPStatusError,
    PaginatedRequest,
    PoolT,
    PreparedRequest,
    Response,
    get,
    post,
)
from httpdantic.auth import Auth, AuthFlow, BasicAuth, BearerAuth, FunctionAuth, fetch
from httpdantic.retry import RetryPolicy, exponential, retry_if_response_status_code
from httpdantic.testing import AsyncMockPool, MockPool


class Echo(BaseModel):
    method: str
    path: str
    authorization: str | None
    headers: dict[str, str]


@get("/echo/users/{user}")
class GetUser(BaseRequest[Echo]):
    user: str


@get("/echo/public", auth=None)
class GetPublic(BaseRequest[Echo]):
    pass


@get("/echo/basic", auth=BasicAuth("user", "pass"), headers={"X-Request": "request"})
class GetWithBasic(BaseRequest[Echo]):
    pass


@get("/text")
class GetText(BaseRequest[str]):
    pass


@get("/text")
class GetBytes(BaseRequest[bytes]):
    pass


@get("/protected")
class GetProtected(BaseRequest[str]):
    pass


class Echoes(ApiClient[PoolT]):
    headers = {"X-Client": "class", "X-Shared": "class"}

    get_user = Endpoint(GetUser)
    get_public = Endpoint(GetPublic)
    get_with_basic = Endpoint(GetWithBasic)


@pytest.fixture
def pool() -> Any:
    with ConnectionPool() as pool:
        yield pool


def test_endpoint_builds_and_sends(pool: ConnectionPool, base_url: str) -> None:
    echo = Echoes(pool, base_url=base_url).get_user(user="octocat")
    assert (echo.method, echo.path) == ("GET", "/echo/users/octocat")


def test_endpoint_on_class_is_the_descriptor() -> None:
    assert isinstance(Echoes.get_user, Endpoint)


def test_base_url_precedence(pool: ConnectionPool, base_url: str) -> None:
    class Unreachable(ApiClient[ConnectionPool]):
        base_url = "http://127.0.0.1:9"

    @get("/echo/override", base_url=base_url)
    class WithBaseUrl(BaseRequest[Echo]):
        pass

    @get(f"{base_url}/echo/absolute")
    class Absolute(BaseRequest[Echo]):
        pass

    assert Unreachable(pool, base_url=base_url).send(GetUser(user="a")).path == "/echo/users/a"
    assert Unreachable(pool).send(WithBaseUrl()).path == "/echo/override"
    assert Unreachable(pool).send(Absolute()).path == "/echo/absolute"
    assert Unreachable(pool).send(GetUser(user="b"), base_url=base_url).path == "/echo/users/b"


def test_headers_merge_class_instance_request_call(pool: ConnectionPool, base_url: str) -> None:
    client = Echoes(pool, base_url=base_url, headers={"X-Instance": "instance", "X-Shared": "instance"})
    headers = client.send(GetWithBasic(), headers={"X-Call": "call"}).headers
    assert {name: headers[name] for name in ("x-client", "x-instance", "x-shared", "x-request", "x-call")} == {
        "x-client": "class",
        "x-instance": "instance",
        "x-shared": "instance",
        "x-request": "request",
        "x-call": "call",
    }


def test_auth_precedence(pool: ConnectionPool, base_url: str) -> None:
    client = Echoes(pool, base_url=base_url, auth=BearerAuth("client"))
    assert client.get_user(user="a").authorization == "Bearer client"
    assert client.get_public().authorization is None
    assert client.get_with_basic().authorization == "Basic dXNlcjpwYXNz"
    assert client.send(GetUser(user="a"), auth=BearerAuth("call")).authorization == "Bearer call"
    assert client.send(GetUser(user="a"), auth=None).authorization is None
    assert client.send(GetPublic(), auth=DEFAULT).authorization is None


def test_class_level_auth_and_instance_override(pool: ConnectionPool, base_url: str) -> None:
    class WithAuth(ApiClient[ConnectionPool]):
        auth = FunctionAuth(lambda request: request.with_header("Authorization", "Token class"))

    assert WithAuth(pool, base_url=base_url).send(GetUser(user="a")).authorization == "Token class"
    assert WithAuth(pool, base_url=base_url, auth=None).send(GetUser(user="a")).authorization is None


class FlowAuth(Auth):
    def __init__(self, flow: Callable[[PreparedRequest], AuthFlow]) -> None:
        self.flow_function = flow

    def flow(self, request: PreparedRequest) -> AuthFlow:
        return self.flow_function(request)


class Token(BaseModel):
    access_token: str
    expires_in: int


@post("/oauth/token", auth=BasicAuth(*CLIENT_CREDENTIALS))
class GetToken(BaseRequest[Token]):
    grant_type: Annotated[str, Form()] = "client_credentials"


class OAuth(Auth):
    """Fetches a client credentials token on first use and again after a 401."""

    def __init__(self, token: str | None = None) -> None:
        self.token = token
        self.fetches = 0

    def flow(self, request: PreparedRequest) -> AuthFlow:
        if self.token is None:
            yield from self._fetch_token()
        response = yield request.with_header("Authorization", f"Bearer {self.token}")
        if response.status_code == 401:
            yield from self._fetch_token()
            yield request.with_header("Authorization", f"Bearer {self.token}")

    def _fetch_token(self) -> AuthFlow:
        token = yield from fetch(GetToken())
        self.token = token.access_token
        self.fetches += 1


def test_auth_flow_fetches_token(pool: ConnectionPool, base_url: str) -> None:
    auth = OAuth()
    client = ApiClient(pool, base_url=base_url, auth=auth)
    assert client.send(GetProtected()) == "secret"
    assert client.send(GetProtected()) == "secret"
    assert (auth.token, auth.fetches) == (TOKEN, 1)


def test_auth_flow_retries_after_401(pool: ConnectionPool, base_url: str) -> None:
    auth = OAuth(token="expired")
    assert ApiClient(pool, base_url=base_url, auth=auth).send(GetProtected()) == "secret"
    assert auth.fetches == 1


def test_fetched_request_uses_its_route_auth_and_client_headers(pool: ConnectionPool, base_url: str) -> None:
    seen: list[Echo] = []

    def flow(request: PreparedRequest) -> AuthFlow:
        seen.append((yield from fetch(GetUser(user="token-check"))))
        yield request

    client = Echoes(pool, base_url=base_url, auth=FlowAuth(flow))
    assert client.send(GetUser(user="a")).authorization is None
    assert (seen[0].path, seen[0].authorization, seen[0].headers["x-client"]) == ("/echo/users/token-check", None, "class")


def test_failed_fetch_raises_from_send(pool: ConnectionPool, base_url: str) -> None:
    @post("/oauth/token")
    class GetTokenWithoutCredentials(BaseRequest[Token]):
        grant_type: Annotated[str, Form()] = "client_credentials"

    def flow(request: PreparedRequest) -> AuthFlow:
        yield from fetch(GetTokenWithoutCredentials())
        yield request

    with pytest.raises(HTTPStatusError) as raised:
        ApiClient(pool, base_url=base_url, auth=FlowAuth(flow)).send(GetProtected())
    assert raised.value.response.url == f"{base_url}/oauth/token"


def test_auth_flow_can_yield_prepared_requests(pool: ConnectionPool, base_url: str) -> None:
    bodies: list[bytes] = []

    def flow(request: PreparedRequest) -> AuthFlow:
        bodies.append((yield PreparedRequest("GET", f"{base_url}/text")).body)
        yield request

    assert ApiClient(pool, base_url=base_url, auth=FlowAuth(flow)).send(GetText()) == "hello"
    assert bodies == [b"hello"]


def test_final_401_raises(pool: ConnectionPool, base_url: str) -> None:
    with pytest.raises(HTTPStatusError) as raised:
        ApiClient(pool, base_url=base_url, auth=BearerAuth("wrong")).send(GetProtected())
    assert raised.value.response.status_code == 401


def test_str_and_bytes_responses(pool: ConnectionPool, base_url: str) -> None:
    client = ApiClient(pool, base_url=base_url)
    assert client.send(GetText()) == "hello"
    assert client.send(GetBytes()) == b"hello"


def test_prepare_shows_the_request_without_auth(base_url: str) -> None:
    client = Echoes(ConnectionPool(), base_url=base_url, auth=BearerAuth("client"))
    prepared = client.prepare(GetUser(user="a"))
    assert prepared.url == f"{base_url}/echo/users/a"
    assert ("Authorization", "Bearer client") not in prepared.headers
    assert ("X-Client", "class") in prepared.headers


@pytest.mark.anyio
async def test_async_endpoints_and_auth_flow(base_url: str) -> None:
    async with AsyncConnectionPool() as pool:
        echoes = Echoes(pool, base_url=base_url, auth=BearerAuth("client"))
        echo = await echoes.get_user(user="octocat")
        assert (echo.path, echo.authorization) == ("/echo/users/octocat", "Bearer client")
        assert await ApiClient(pool, base_url=base_url, auth=OAuth()).send(GetProtected()) == "secret"
        with pytest.raises(HTTPStatusError):
            await ApiClient(pool, base_url=base_url).send(GetProtected())


def test_raw_response_type() -> None:
    assert GetUser.__response_model__ is Echo
    assert BaseRequest.__response_model__ is Response


@get("/echo")
class EchoSelf(BaseRequest[str]):
    self: str


class SelfClient(ApiClient[PoolT]):
    base_url = "https://api.test"
    echo = Endpoint(EchoSelf)


def echo_query(request: PreparedRequest) -> Response:
    return Response(status_code=200, body=request.url.partition("?")[2].encode())


def test_a_field_can_be_named_self() -> None:
    client = SelfClient(MockPool(echo_query))
    assert client.echo(self="me") == "self=me"
    with client.echo.stream(self="me") as response:
        assert response.read() == b"self=me"


@pytest.mark.anyio
async def test_a_field_can_be_named_self_async() -> None:
    assert await SelfClient(AsyncMockPool(echo_query)).echo(self="me") == "self=me"


@get("/pages")
class Pages(PaginatedRequest[list[int]]):
    page: int = 1

    def next_request(self, page: list[int], response: Response) -> Self | None:
        return self.model_copy(update={"page": self.page + 1}) if self.page < 2 else None


class Gone(HTTPStatusError):
    status_codes = {410}


class OncePerUrl:
    """A `MockPool` handler that answers 503 to the first request for each URL, then the page number, or 410 for `/gone`."""

    def __init__(self) -> None:
        self.sent: list[PreparedRequest] = []

    def __call__(self, request: PreparedRequest) -> Response:
        first = all(sent.url != request.url for sent in self.sent)
        self.sent.append(request)
        if first:
            return Response(status_code=503)
        if "/gone" in request.url:
            return Response(status_code=410)
        return Response(status_code=200, body=f"[{request.url.rsplit('=', 1)[-1]}]".encode())


@get("/gone")
class GetGone(BaseRequest[str]):
    pass


@pytest.mark.anyio
async def test_call_settings_reach_every_request() -> None:
    retry: RetryPolicy = {retry_if_response_status_code(503): exponential(multiplier=0)}
    settings: dict[str, Any] = {"headers": {"X-Call": "1"}, "auth": BearerAuth("call"), "retry": retry, "errors": [Gone]}
    sync, asynchronous = OncePerUrl(), OncePerUrl()
    client = ApiClient(MockPool(sync), base_url="https://api.test")
    async_client = ApiClient(AsyncMockPool(asynchronous), base_url="https://api.test")

    assert list(client.paginate(Pages(), **settings)) == [[1], [2]]
    with client.stream(Pages(), **settings) as response:
        assert response.read() == b"[1]"
    with pytest.raises(Gone):
        client.send(GetGone(), **settings)
    assert [page async for page in async_client.paginate(Pages(), **settings)] == [[1], [2]]
    async with async_client.stream(Pages(), **settings) as async_response:
        assert await async_response.aread() == b"[1]"
    with pytest.raises(Gone):
        await async_client.send(GetGone(), **settings)
    for handler in (sync, asynchronous):
        assert {
            (dict(request.headers).get("X-Call"), dict(request.headers).get("Authorization")) for request in handler.sent
        } == {("1", "Bearer call")}
