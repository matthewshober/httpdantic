import logging
import re
from typing import Annotated

import httpcore2
import pytest
from pydantic import BaseModel

from httpdantic import (
    ApiClient,
    BaseRequest,
    ConnectError,
    HTTPStatusError,
    PreparedRequest,
    Query,
    Response,
    get,
    post,
)
from httpdantic.auth import Auth, AuthFlow, RefreshingTokenAuth, Token, TokenFlow, fetch
from httpdantic.retry import RetryLimitExceededError, RetryPolicy, exponential, retry_if_exception_type
from httpdantic.testing import AsyncMockPool, MockPool


class Grant(BaseModel):
    token: str


@get("/token")
class GetToken(BaseRequest[Grant]):
    pass


@get("/items")
class ListItems(BaseRequest[str]):
    api_key: str = "secret"


class TokenAuth(Auth):
    def flow(self, request: PreparedRequest) -> AuthFlow:
        token = yield from fetch(GetToken())
        yield request.with_header("Authorization", f"Bearer {token.token}")


def answer(request: PreparedRequest) -> Response:
    return Response(status_code=200, body=b'{"token": "t"}' if "/token" in request.url else b'"ok"')


def messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [re.sub(r"\d+ ms", "N ms", record.getMessage()) for record in caplog.records if record.name == "httpdantic"]


@pytest.mark.anyio
async def test_each_exchange_is_logged_without_its_query(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="httpdantic")
    with MockPool(answer) as pool:
        ApiClient(pool, base_url="https://api.test", auth=TokenAuth()).send(ListItems())
    async with AsyncMockPool(answer) as async_pool:
        await ApiClient(async_pool, base_url="https://api.test", auth=TokenAuth()).send(ListItems())
    assert messages(caplog) == 2 * [
        "GetToken: GET https://api.test/token -> 200 (N ms)",
        "ListItems: GET https://api.test/items -> 200 (N ms)",
    ]
    assert all(record.levelno == logging.INFO for record in caplog.records)


def test_failures_and_retried_attempts_are_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="httpdantic")
    failures = iter([httpcore2.ConnectError("refused")])

    def flaky(request: PreparedRequest) -> Response:
        for failure in failures:
            raise failure
        return answer(request)

    with MockPool(flaky) as pool:
        retry: RetryPolicy = {retry_if_exception_type(ConnectError): exponential(multiplier=0)}
        ApiClient(pool, base_url="https://api.test", retry=retry).send(ListItems())
    assert [message for message in messages(caplog) if message.startswith("ListItems")] == [
        "ListItems: GET https://api.test/items failed: ConnectError (N ms)",
        "ListItems: GET https://api.test/items -> 200 (N ms, attempt 2)",
    ]


@post("/token")
class IssueToken(BaseRequest[str]):
    key: Annotated[str, Query()]


class QueryKeyTokens(RefreshingTokenAuth):
    def fetch_token(self, previous: Token | None) -> TokenFlow:
        return Token((yield from fetch(IssueToken(key="SECRET"))))


def test_logs_and_messages_leave_out_credentials_and_bodies(caplog: pytest.LogCaptureFixture) -> None:
    def unavailable(request: PreparedRequest) -> Response:
        return Response(status_code=503, body=b"private-content")

    retry: RetryPolicy = {retry_if_exception_type(HTTPStatusError): exponential(multiplier=0).stop_after_attempt(2)}
    client = ApiClient(MockPool(unavailable), base_url="https://user:pw@api.test", auth=QueryKeyTokens(), retry=retry)
    with caplog.at_level(logging.DEBUG, logger="httpdantic"), pytest.raises(RetryLimitExceededError) as raised:
        client.send(ListItems())
    assert caplog.messages
    assert raised.value.__cause__ is not None
    for text in [*caplog.messages, str(raised.value), str(raised.value.__cause__)]:
        assert "pw" not in text
        assert "SECRET" not in text
    assert all("private-content" not in message for message in [*caplog.messages, str(raised.value)])
