import inspect
from collections.abc import AsyncIterable, Awaitable, Callable, Iterable, Mapping
from typing import Any, TypeAlias, cast

import httpcore2
from httpcore2 import AsyncConnectionPool, ConnectionPool
from typing_extensions import override

from ._models import PreparedRequest, Response, Timeout

MockHandler: TypeAlias = Callable[[PreparedRequest], Response]
"""
Answers each request a `MockPool` is sent. It may raise an httpdantic `TransportError`, such as `ConnectError`, to
simulate a failure that retry conditions and `except RequestError` see as a real one.
"""

AsyncMockHandler: TypeAlias = Callable[[PreparedRequest], Response | Awaitable[Response]]
"""A `MockHandler` for an `AsyncMockPool`, which may also be a coroutine function."""


class MockPool(ConnectionPool):
    """
    A `ConnectionPool` that never opens a connection: `handler` answers every request. Use it to test an `ApiClient`
    without a server: `shop = Shop(MockPool(lambda request: Response(status_code=200, body=b'{"id": 1}')))`.

    The handler is called with each request as sent, once per request: auth headers, fetched tokens, retries and
    redirects included, with the `Host` and `Content-Length` headers httpcore2 adds and the resolved `timeout`. The
    response it returns goes through the client as a real one would, so its body is decoded by any
    `Content-Encoding` header, a redirect is followed if the request says to, and a stream gets the body in one
    chunk. To simulate a failure, raise an httpdantic `TransportError`; any other exception comes out of the call
    unchanged.
    """

    def __init__(self, handler: MockHandler) -> None:
        super().__init__()
        self.handler = handler

    @override
    def handle_request(self, request: httpcore2.Request) -> httpcore2.Response:
        """Answers `request` with `handler` instead of sending it."""
        body = b"".join(cast(Iterable[bytes], request.stream))
        return _wire_response(self.handler(_prepared(request, body)))


class AsyncMockPool(AsyncConnectionPool):
    """
    `MockPool` for async clients: `handler` may be a plain function or a coroutine function, and is called as
    `MockPool`'s is.
    """

    def __init__(self, handler: AsyncMockHandler) -> None:
        super().__init__()
        self.handler = handler

    @override
    async def handle_async_request(self, request: httpcore2.Request) -> httpcore2.Response:
        """Answers `request` with `handler` instead of sending it."""
        body = b"".join([chunk async for chunk in cast(AsyncIterable[bytes], request.stream)])
        response = self.handler(_prepared(request, body))
        return _wire_response(await response if inspect.isawaitable(response) else response)


def _prepared(request: httpcore2.Request, body: bytes) -> PreparedRequest:
    # httpcore2 leaves its `extensions` mapping partly untyped.
    extensions = cast(Mapping[str, Any], request.extensions)  # pyright: ignore[reportUnknownMemberType]
    phases: Mapping[str, float | None] = extensions.get("timeout", {})
    return PreparedRequest(
        method=request.method.decode("ascii"),
        url=bytes(request.url).decode("ascii"),
        headers=tuple((name.decode("latin-1"), value.decode("latin-1")) for name, value in request.headers),
        body=body or None,
        timeout=Timeout(
            None,
            connect=phases.get("connect"),
            read=phases.get("read"),
            write=phases.get("write"),
            pool=phases.get("pool"),
        ),
    )


def _wire_response(response: Response) -> httpcore2.Response:
    return httpcore2.Response(response.status_code, headers=list(response.headers.items()), content=response.body)
