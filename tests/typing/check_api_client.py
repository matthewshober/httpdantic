from collections.abc import Coroutine
from contextlib import AbstractContextManager
from typing import Annotated, Any, assert_type

from pydantic import BaseModel
from typing_extensions import override

from httpdantic import (
    DEFAULT,
    ApiClient,
    AsyncConnectionPool,
    BaseRequest,
    ConnectionPool,
    Endpoint,
    Form,
    HTTPStatusError,
    PoolT,
    PreparedRequest,
    Response,
    StreamingResponse,
    Timeout,
    get,
    post,
)
from httpdantic.auth import Auth, AuthFlow, BearerAuth, FunctionAuth, fetch


class Repo(BaseModel):
    name: str


@get("/users/{user}/repos")
class ListRepos(BaseRequest[list[Repo]]):
    user: str
    per_page: int | None = None


@post("/user/repos", base_url="https://uploads.example.com", auth=None, headers={"X-Upload": "1"})
class CreateRepo(BaseRequest[Repo]):
    name: str


@get("/zen")
class GetZen(BaseRequest):
    pass


class GitHub(ApiClient[PoolT]):
    base_url = "https://api.github.com"
    headers = {"Accept": "application/vnd.github+json"}

    list_repos = Endpoint(ListRepos)
    create_repo = Endpoint(CreateRepo)
    zen = Endpoint(GetZen)


def endpoints_keep_request_signature(github: GitHub[ConnectionPool]) -> None:
    assert_type(github.list_repos(user="octocat"), list[Repo])
    assert_type(github.list_repos(user="octocat", per_page=5), list[Repo])
    assert_type(github.create_repo(name="hello"), Repo)
    assert_type(github.zen(), Response)
    github.list_repos(user=1)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    github.list_repos()  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]  # ty: ignore[missing-argument]
    github.list_repos(user="octocat", page=2)  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]  # ty: ignore[unknown-argument]
    github.list_repos(user="octocat", auth=None)  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]  # ty: ignore[unknown-argument]


async def async_endpoints_return_coroutines(github: GitHub[AsyncConnectionPool]) -> None:
    assert_type(github.list_repos(user="octocat"), Coroutine[Any, Any, list[Repo]]).close()
    assert_type(await github.list_repos(user="octocat"), list[Repo])
    assert_type(await github.zen(), Response)


async def sync_endpoints_are_not_awaitable(github: GitHub[ConnectionPool]) -> None:
    await github.zen()  # type: ignore[misc]  # pyright: ignore[reportGeneralTypeIssues]  # ty: ignore[invalid-await]


def endpoint_on_class_is_descriptor() -> None:
    _endpoint: Endpoint[..., list[Repo]] = GitHub.list_repos


def constructing_clients(pool: ConnectionPool, async_pool: AsyncConnectionPool) -> None:
    assert_type(GitHub(pool), GitHub[ConnectionPool])
    assert_type(GitHub(async_pool, base_url="https://github.example.com/api/v3"), GitHub[AsyncConnectionPool])
    GitHub(pool, auth=BearerAuth("token"), headers={"X-Trace": "1"})
    GitHub(pool, auth=None)
    GitHub(object())  # type: ignore[type-var]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    GitHub(pool, base_url=1)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    GitHub(pool, auth="token")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def send_overrides(github: GitHub[ConnectionPool]) -> None:
    assert_type(github.send(ListRepos(user="octocat"), base_url="https://staging.example.com"), list[Repo])
    assert_type(github.send(ListRepos(user="octocat"), auth=None, headers={"X-Trace": "1"}), list[Repo])
    assert_type(github.send(ListRepos(user="octocat"), auth=DEFAULT), list[Repo])
    assert_type(github.prepare(ListRepos(user="octocat")), PreparedRequest)
    github.send(ListRepos(user="octocat"), auth="token")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[no-matching-overload]


class GitHubError(HTTPStatusError): ...


class RepoNotFound(GitHubError):
    status_codes = {404}


class RateLimited(GitHubError):
    @classmethod
    @override
    def matches(cls, response: Response) -> bool:
        return response.headers.get("x-ratelimit-remaining") == "0"


class GitHubWithErrors(ApiClient[ConnectionPool]):
    errors = [RateLimited, RepoNotFound, GitHubError]


def errors_are_http_status_error_classes(pool: ConnectionPool) -> None:
    @get("/repos/{name}", errors=[RepoNotFound])
    class GetRepo(BaseRequest[str]):
        name: str

    client = ApiClient(pool, errors=(GitHubError,))
    assert_type(client.send(GetRepo(name="x"), errors=[RateLimited]), str)
    ApiClient(pool, errors=[ValueError])  # type: ignore[list-item]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    ApiClient(pool, errors={404: GitHubError})  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


class BadMatches(GitHubError):
    @classmethod
    @override
    def matches(cls, response: str) -> bool:  # type: ignore[override]  # pyright: ignore[reportIncompatibleMethodOverride]  # ty: ignore[incompatible-method-override]
        return False


def route_overrides_are_checked() -> None:
    @get("/x", auth="token")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    class BadAuth(BaseRequest): ...

    @post("/x", body="xml")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    class BadBody(BaseRequest): ...

    @get("/x", base_url=1)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    class BadBaseUrl(BaseRequest): ...


class HeaderAuth(Auth):
    def flow(self, request: PreparedRequest) -> AuthFlow:
        response = yield request.with_header("X-Key", "secret")
        assert_type(response, Response)


class Token(BaseModel):
    access_token: str


@post("/oauth/token", auth=BearerAuth("client"))
class GetToken(BaseRequest[Token]):
    grant_type: Annotated[str, Form()] = "client_credentials"


def markers_keep_field_types() -> None:
    GetToken(grant_type="refresh_token")
    GetToken(grant_type=1)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


class OAuth(Auth):
    def flow(self, request: PreparedRequest) -> AuthFlow:
        token = yield from fetch(GetToken())
        assert_type(token, Token)
        raw = yield from fetch(BaseRequest())
        assert_type(raw, Response)
        yield request.with_header("Authorization", f"Bearer {token.access_token}")


class BadYield(Auth):
    def flow(self, request: PreparedRequest) -> AuthFlow:
        yield "https://example.com"  # type: ignore[misc]  # pyright: ignore[reportReturnType]  # ty: ignore[invalid-yield]


def function_auth_takes_prepared_requests() -> None:
    FunctionAuth(lambda request: request.with_header("X-Key", "secret"))
    FunctionAuth(lambda request: None)  # type: ignore[arg-type, return-value]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def timeouts_are_seconds_or_phases(pool: ConnectionPool, github: GitHub[ConnectionPool]) -> None:
    @get("/zen", timeout=Timeout(10, connect=3))
    class GetSlowZen(BaseRequest[str]):
        pass

    class Patient(ApiClient[ConnectionPool]):
        timeout = None

    ApiClient(pool, timeout=2.5)
    github.send(GetSlowZen(), timeout=None)
    assert_type(Timeout(1).extension(), dict[str, float | None])
    ApiClient(pool, timeout="5")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    Timeout(connect=3)  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]  # ty: ignore[missing-argument]
    del Patient


def redirect_settings_are_typed(pool: ConnectionPool) -> None:
    client = ApiClient(pool, follow_redirects=True, max_redirects=5)
    client.send(GetZen(), follow_redirects=False)
    ApiClient(pool, follow_redirects="yes")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    ApiClient(pool, max_redirects="5")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    get("/zen", follow_redirects=1.5)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def connection_pool_is_read_only(github: GitHub[ConnectionPool], pool: ConnectionPool) -> None:
    assert_type(github.connection_pool, ConnectionPool)
    github.connection_pool = pool  # type: ignore[misc]  # pyright: ignore[reportAttributeAccessIssue]  # ty: ignore[invalid-assignment]


@get("/echo")
class Echo(BaseRequest[str]):
    self: str


class EchoClient(ApiClient[PoolT]):
    echo = Endpoint(Echo)


def a_field_can_be_named_self(client: EchoClient[ConnectionPool]) -> None:
    assert_type(client.echo(self="value"), str)
    assert_type(client.echo.stream(self="value"), AbstractContextManager[StreamingResponse])
