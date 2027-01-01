import json
from typing import Any

import pytest
from pydantic import BaseModel
from typing_extensions import override

from httpdantic import ApiClient, BaseRequest, PreparedRequest, Response, get, post
from httpdantic.auth import RefreshingTokenAuth, Token, TokenFlow, fetch
from httpdantic.testing import AsyncMockPool, MockPool


class Tokens(BaseModel):
    access_token: str
    refresh_token: str
    expires_in: float


@post("/login", auth=None)
class LogIn(BaseRequest[Tokens]):
    username: str


@post("/refresh", auth=None)
class Refresh(BaseRequest[Tokens]):
    refresh_token: str


@get("/me")
class GetMe(BaseRequest[str]):
    pass


class Server:
    """Issues numbered tokens, accepts only the latest, and can be told to reject it as if it expired."""

    def __init__(self, expires_in: float = 3600) -> None:
        self.expires_in = expires_in
        self.issued = 0
        self.calls: list[str] = []

    def __call__(self, request: PreparedRequest) -> Response:
        path = request.url.removeprefix("https://api.test")
        self.calls.append(path)
        if path in ("/login", "/refresh"):
            self.issued += 1
            body = {"access_token": f"a{self.issued}", "refresh_token": f"r{self.issued}", "expires_in": self.expires_in}
            return Response(status_code=200, body=json.dumps(body).encode())
        if dict(request.headers).get("Authorization") != f"Bearer a{self.issued}":
            return Response(status_code=401)
        return Response(status_code=200, body=f"me with a{self.issued}".encode())


class ServerAuth(RefreshingTokenAuth):
    @override
    def fetch_token(self, previous: Token | None) -> TokenFlow:
        if previous is None or previous.refresh_token is None:
            tokens = yield from fetch(LogIn(username="emily"))
        else:
            tokens = yield from fetch(Refresh(refresh_token=previous.refresh_token))
        return Token(tokens.access_token, expires_in=tokens.expires_in, refresh_token=tokens.refresh_token)


def client(server: Server, **kwargs: Any) -> ApiClient[MockPool]:
    return ApiClient(MockPool(server), base_url="https://api.test", auth=ServerAuth(), **kwargs)


def test_logs_in_once_and_reuses_the_token() -> None:
    server = Server()
    shop = client(server)
    assert [shop.send(GetMe()), shop.send(GetMe())] == ["me with a1", "me with a1"]
    assert server.calls == ["/login", "/me", "/me"]


def test_refreshes_after_a_401_and_retries_once() -> None:
    server = Server()
    shop = client(server)
    shop.send(GetMe())
    server.issued += 1  # The server moves on, so a1 is now rejected.
    assert shop.send(GetMe()) == "me with a3"
    assert server.calls == ["/login", "/me", "/me", "/refresh", "/me"]


def test_refreshes_before_the_token_expires() -> None:
    server = Server(expires_in=10)  # Inside the default 30 second leeway.
    shop = client(server)
    shop.send(GetMe())
    shop.send(GetMe())
    assert server.calls == ["/login", "/me", "/refresh", "/me"]


def test_a_token_another_request_renewed_is_used_without_fetching_again() -> None:
    auth = ServerAuth()
    flow = auth.flow(PreparedRequest("GET", "https://api.test/me"))
    assert isinstance(next(flow), LogIn)
    login = b'{"access_token": "a1", "refresh_token": "r1", "expires_in": 3600}'
    sent = flow.send(Response(status_code=200, body=login))
    assert isinstance(sent, PreparedRequest) and dict(sent.headers)["Authorization"] == "Bearer a1"
    auth.token = Token("a9")  # Meanwhile another request renewed the token.
    retried = flow.send(Response(status_code=401))
    assert isinstance(retried, PreparedRequest) and dict(retried.headers)["Authorization"] == "Bearer a9"


def test_the_class_is_abstract() -> None:
    with pytest.raises(TypeError):
        RefreshingTokenAuth()  # type: ignore[abstract]  # pyright: ignore[reportAbstractUsage]  # ty: ignore[abstract-class-instantiation]


@pytest.mark.anyio
async def test_works_with_async_clients() -> None:
    server = Server()
    shop = ApiClient(AsyncMockPool(server), base_url="https://api.test", auth=ServerAuth())
    assert await shop.send(GetMe()) == "me with a1"
    server.issued += 1
    assert await shop.send(GetMe()) == "me with a3"
