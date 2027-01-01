import asyncio
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Coroutine, Generator, Iterator, Mapping
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    AsyncExitStack,
    ExitStack,
    asynccontextmanager,
    contextmanager,
    suppress,
)
from dataclasses import replace
from typing import Any, Generic, NamedTuple, Self, TypeAlias, cast, overload
from urllib.parse import urlsplit

import httpcore2
from httpcore2 import AsyncConnectionPool, ConnectionPool
from typing_extensions import ParamSpec, TypeVar

from ._auth import Auth, AuthFlow, AuthSetting
from ._decoding import ACCEPT_ENCODING, adecode_chunks, decode_body, decode_chunks
from ._exceptions import ErrorClasses, HTTPStatusError, TooManyRedirects, error_class, transport_errors
from ._models import DEFAULT, Default, Headers, PreparedRequest, Response, Timeout, TimeoutSetting, as_timeout, redacted_url
from ._redirects import REDIRECT_STATUS_CODES, redirect_request
from ._request import BaseRequest, PaginatedRequest, build, parse_response
from ._retry import UNSENT_EXCEPTIONS, Retrying, RetryPolicy, RetryResult, RetrySetting
from ._streaming import AsyncStreamingResponse, StreamingResponse

PoolT = TypeVar("PoolT", bound=ConnectionPool | AsyncConnectionPool, covariant=True)
"""The connection pool type a client is generic over: `class Shop(ApiClient[PoolT])` works with either pool."""

P = ParamSpec("P")
Q = ParamSpec("Q")
ResultT = TypeVar("ResultT")
T = TypeVar("T")
U = TypeVar("U")
V = TypeVar("V")

logger = logging.getLogger("httpdantic")


class _Outgoing(NamedTuple):
    """A request an exchange sends, with what sending it needs to know."""

    request: PreparedRequest
    label: str
    """The name of the request class it belongs to, for logging."""
    own: bool
    """Whether it is the caller's own request, with its method and URL, so a streamed response may stay unread."""
    resent: bool
    """
    Whether another attempt would send it again: every request but those an auth flow fetched, whatever its URL, so
    `retry_if_safe_to_resend` counts it.
    """
    credentials: frozenset[str]
    """The lowercased names of the headers the auth flow added or changed, which a cross-origin redirect drops."""


_Exchange: TypeAlias = Generator[_Outgoing, Response, Response]
"""Each request to send, answered with its response; returns the response for the caller's request."""


class ApiClient(Generic[PoolT]):
    """
    Sends request models over a connection pool, with the settings every request to one API shares. With a
    `ConnectionPool`, `send` and endpoints return results; with an `AsyncConnectionPool`, they return coroutines.

    Subclass it per API, setting `base_url`, `headers`, `auth`, `retry`, `timeout`, `follow_redirects`, `max_redirects`
    and `errors` as class attributes, and attaching request classes with `Endpoint`. The constructor's keyword
    arguments set them for one instance. Each setting comes from the most specific level that sets it: the `send`
    call, the request class (through its route decorator), the client instance, then the client class. Two settings
    combine instead: `headers` merge across the levels, the more specific winning for a name, and the `errors` of
    every level are tried in that order. `max_redirects` is set on the client only.

    The client borrows its pool and never closes it.
    """

    base_url: str = ""
    headers: Mapping[str, str] = {}
    auth: Auth | None = None
    retry: RetryPolicy | None = None
    timeout: Timeout | float | None = Timeout(5.0)
    follow_redirects: bool = False
    max_redirects: int = 20
    errors: ErrorClasses = ()

    def __init__(
        self,
        connection_pool: PoolT,
        *,
        base_url: str | None = None,
        headers: Mapping[str, str] | None = None,
        auth: AuthSetting = DEFAULT,
        retry: RetrySetting = DEFAULT,
        timeout: TimeoutSetting = DEFAULT,
        follow_redirects: bool | Default = DEFAULT,
        max_redirects: int | None = None,
        errors: ErrorClasses | None = None,
    ) -> None:
        self._connection_pool = connection_pool
        if base_url is not None:
            self.base_url = base_url
        if headers:
            self.headers = {**self.headers, **headers}
        if auth is not DEFAULT:
            self.auth = auth
        if retry is not DEFAULT:
            self.retry = retry
        if timeout is not DEFAULT:
            self.timeout = timeout
        if follow_redirects is not DEFAULT:
            self.follow_redirects = follow_redirects
        if max_redirects is not None:
            self.max_redirects = max_redirects
        if errors:
            self.errors = (*errors, *self.errors)

    @property
    def connection_pool(self) -> PoolT:
        """The pool the client sends over. It can't be replaced: the client's type depends on whether it is async."""
        return self._connection_pool

    @overload
    def send(
        self: "ApiClient[ConnectionPool]",
        request: BaseRequest[T],
        *,
        base_url: str | Default = DEFAULT,
        headers: Mapping[str, str] | None = None,
        auth: AuthSetting = DEFAULT,
        retry: RetrySetting = DEFAULT,
        timeout: TimeoutSetting = DEFAULT,
        follow_redirects: bool | Default = DEFAULT,
        errors: ErrorClasses | None = None,
    ) -> T: ...

    @overload
    def send(
        self: "ApiClient[AsyncConnectionPool]",
        request: BaseRequest[T],
        *,
        base_url: str | Default = DEFAULT,
        headers: Mapping[str, str] | None = None,
        auth: AuthSetting = DEFAULT,
        retry: RetrySetting = DEFAULT,
        timeout: TimeoutSetting = DEFAULT,
        follow_redirects: bool | Default = DEFAULT,
        errors: ErrorClasses | None = None,
    ) -> Coroutine[Any, Any, T]: ...

    def send(
        self,
        request: BaseRequest[T],
        *,
        base_url: str | Default = DEFAULT,
        headers: Mapping[str, str] | None = None,
        auth: AuthSetting = DEFAULT,
        retry: RetrySetting = DEFAULT,
        timeout: TimeoutSetting = DEFAULT,
        follow_redirects: bool | Default = DEFAULT,
        errors: ErrorClasses | None = None,
    ) -> T | Coroutine[Any, Any, T]:
        """
        Sends a request model and returns its response validated into the request's response type.

        The keyword arguments override the client's settings for this call, and `errors` are tried before the request
        class's and the client's. An attempt is the whole exchange: the auth flow, any request it fetches, and any
        redirects. A retry policy repeats the attempt. On an async client, nothing is sent until the coroutine is
        awaited, and the exceptions below are raised from the `await`.

        Raises:
            HTTPStatusError: The final response is not 2xx: the first class in `errors` (the call's, the request
                class's, then the client's) whose `matches` accepts it, else `HTTPStatusError` itself.
            RequestError: The request didn't complete: a `TransportError` when it timed out or the connection failed,
                `TooManyRedirects`, or `DecodingError` when the body doesn't match its `Content-Encoding`.
            RetryLimitExceededError: A retry condition still held when the policy's stop gave up.
            pydantic.ValidationError: The response body doesn't validate as the response type.
            TypeError: A query, form or header field holds a structured value, such as a dict, which has no encoding
                there.
            ValueError: A path field that the URL template uses is `None`.
        """
        pool = self.connection_pool
        if isinstance(pool, ConnectionPool):
            return parse_response(
                request, self._exchange_sync(pool, request, base_url, headers, auth, retry, timeout, follow_redirects, errors)
            )

        async def send_async(pool: AsyncConnectionPool) -> T:
            return parse_response(
                request,
                await self._exchange_async(pool, request, base_url, headers, auth, retry, timeout, follow_redirects, errors),
            )

        return send_async(pool)

    @overload
    def paginate(
        self: "ApiClient[ConnectionPool]",
        request: PaginatedRequest[T],
        *,
        base_url: str | Default = DEFAULT,
        headers: Mapping[str, str] | None = None,
        auth: AuthSetting = DEFAULT,
        retry: RetrySetting = DEFAULT,
        timeout: TimeoutSetting = DEFAULT,
        follow_redirects: bool | Default = DEFAULT,
        errors: ErrorClasses | None = None,
    ) -> Iterator[T]: ...

    @overload
    def paginate(
        self: "ApiClient[AsyncConnectionPool]",
        request: PaginatedRequest[T],
        *,
        base_url: str | Default = DEFAULT,
        headers: Mapping[str, str] | None = None,
        auth: AuthSetting = DEFAULT,
        retry: RetrySetting = DEFAULT,
        timeout: TimeoutSetting = DEFAULT,
        follow_redirects: bool | Default = DEFAULT,
        errors: ErrorClasses | None = None,
    ) -> AsyncIterator[T]: ...

    def paginate(
        self,
        request: PaginatedRequest[T],
        *,
        base_url: str | Default = DEFAULT,
        headers: Mapping[str, str] | None = None,
        auth: AuthSetting = DEFAULT,
        retry: RetrySetting = DEFAULT,
        timeout: TimeoutSetting = DEFAULT,
        follow_redirects: bool | Default = DEFAULT,
        errors: ErrorClasses | None = None,
    ) -> Iterator[T] | AsyncIterator[T]:
        """
        Sends `request` and each request its `next_request` returns, yielding every page as `send` would return it.

        Returns an iterator on a sync client and an async iterator, for `async for`, on an async client. Pages are
        fetched one at a time, as the iteration reaches them, with the same settings and retries for every page, so
        stopping early fetches no more. Iteration ends when `next_request` returns `None`.

        Raises:
            HTTPError: Anything `send` raises, from the step of the iteration that fetches the failing page, after the
                pages before it were yielded. Nothing is sent, and nothing raised, until iteration starts.
        """
        pool = self.connection_pool
        if isinstance(pool, ConnectionPool):

            def pages(pool: ConnectionPool) -> Iterator[T]:
                current: PaginatedRequest[T] | None = request
                while current is not None:
                    response = self._exchange_sync(
                        pool, current, base_url, headers, auth, retry, timeout, follow_redirects, errors
                    )
                    page = parse_response(current, response)
                    yield page
                    current = current.next_request(page, response)

            return pages(pool)

        async def pages_async(pool: AsyncConnectionPool) -> AsyncIterator[T]:
            current: PaginatedRequest[T] | None = request
            while current is not None:
                response = await self._exchange_async(
                    pool, current, base_url, headers, auth, retry, timeout, follow_redirects, errors
                )
                page = parse_response(current, response)
                yield page
                current = current.next_request(page, response)

        return pages_async(pool)

    @overload
    def stream(
        self: "ApiClient[ConnectionPool]",
        request: BaseRequest[Any],
        *,
        base_url: str | Default = DEFAULT,
        headers: Mapping[str, str] | None = None,
        auth: AuthSetting = DEFAULT,
        retry: RetrySetting = DEFAULT,
        timeout: TimeoutSetting = DEFAULT,
        follow_redirects: bool | Default = DEFAULT,
        errors: ErrorClasses | None = None,
    ) -> AbstractContextManager[StreamingResponse]: ...

    @overload
    def stream(
        self: "ApiClient[AsyncConnectionPool]",
        request: BaseRequest[Any],
        *,
        base_url: str | Default = DEFAULT,
        headers: Mapping[str, str] | None = None,
        auth: AuthSetting = DEFAULT,
        retry: RetrySetting = DEFAULT,
        timeout: TimeoutSetting = DEFAULT,
        follow_redirects: bool | Default = DEFAULT,
        errors: ErrorClasses | None = None,
    ) -> AbstractAsyncContextManager[AsyncStreamingResponse]: ...

    def stream(
        self,
        request: BaseRequest[Any],
        *,
        base_url: str | Default = DEFAULT,
        headers: Mapping[str, str] | None = None,
        auth: AuthSetting = DEFAULT,
        retry: RetrySetting = DEFAULT,
        timeout: TimeoutSetting = DEFAULT,
        follow_redirects: bool | Default = DEFAULT,
        errors: ErrorClasses | None = None,
    ) -> AbstractContextManager[StreamingResponse] | AbstractAsyncContextManager[AsyncStreamingResponse]:
        """
        Sends a request model as `send` does, but leaves the body of the successful response unread: enter the result
        with `with` (`async with` on an async client) for a `StreamingResponse` to read the body from as it arrives.
        The response type is ignored. The connection is released when the block exits, whether or not the body was
        read.

        Only the request itself is streamed: requests an auth flow fetches or sends elsewhere are read in full, and
        so is an error response, whatever its size. A retry policy sees a successful response's status and headers
        with an empty body, and nothing is retried once the block is entered.

        Raises:
            HTTPError: Anything `send` raises, when the block is entered rather than when `stream` is called. Errors
                reading the body come from the `StreamingResponse` methods that read it.
        """
        pool = self.connection_pool
        if isinstance(pool, ConnectionPool):
            return self._stream_sync(pool, request, base_url, headers, auth, retry, timeout, follow_redirects, errors)
        return self._stream_async(pool, request, base_url, headers, auth, retry, timeout, follow_redirects, errors)

    @contextmanager
    def _stream_sync(
        self,
        pool: ConnectionPool,
        request: BaseRequest[Any],
        base_url: str | Default,
        headers: Mapping[str, str] | None,
        auth: AuthSetting,
        retry: RetrySetting,
        timeout: TimeoutSetting,
        follow_redirects: bool | Default,
        errors: ErrorClasses | None,
    ) -> Generator[StreamingResponse, None, None]:
        prepared, resolved_auth, retrying = self._start(request, base_url, headers, auth, retry, timeout, follow_redirects)
        attempt = 0
        while True:
            attempt += 1
            opened = _Opened()
            reached: list[str] = []
            try:
                result = self._attempt(
                    pool, self._exchange(resolved_auth.flow(prepared), prepared, request), attempt, reached, opened
                )
                wait = retrying.wait_after(result, reached)
                if wait is None:
                    response = self._finish(request, result, errors)
                    break
            except BaseException:
                with suppress(Exception):  # The exception in flight says more than a failure to clean up after it.
                    opened.close()
                raise
            opened.close()
            time.sleep(wait)
        chunks = (
            decode_chunks(opened.raw.iter_stream(), response.headers, streamed)
            if opened.raw is not None and (streamed := response.request) is not None
            else iter([response.body])
        )
        streaming = StreamingResponse(response, chunks, opened.close)
        try:
            yield streaming
        except BaseException:
            with suppress(Exception):
                streaming.close()
            raise
        streaming.close()

    @asynccontextmanager
    async def _stream_async(
        self,
        pool: AsyncConnectionPool,
        request: BaseRequest[Any],
        base_url: str | Default,
        headers: Mapping[str, str] | None,
        auth: AuthSetting,
        retry: RetrySetting,
        timeout: TimeoutSetting,
        follow_redirects: bool | Default,
        errors: ErrorClasses | None,
    ) -> AsyncGenerator[AsyncStreamingResponse, None]:
        prepared, resolved_auth, retrying = self._start(request, base_url, headers, auth, retry, timeout, follow_redirects)
        attempt = 0
        while True:
            attempt += 1
            opened = _AsyncOpened()
            reached: list[str] = []
            try:
                result = await self._attempt_async(
                    pool, self._exchange(resolved_auth.flow(prepared), prepared, request), attempt, reached, opened
                )
                wait = retrying.wait_after(result, reached)
                if wait is None:
                    response = self._finish(request, result, errors)
                    break
            except BaseException:
                with suppress(Exception):  # The exception in flight says more than a failure to clean up after it.
                    await opened.close()
                raise
            await opened.close()
            await asyncio.sleep(wait)
        chunks = (
            adecode_chunks(opened.raw.aiter_stream(), response.headers, streamed)
            if opened.raw is not None and (streamed := response.request) is not None
            else _once(response.body)
        )
        streaming = AsyncStreamingResponse(response, chunks, opened.close)
        try:
            yield streaming
        except BaseException:
            with suppress(Exception):
                await streaming.aclose()
            raise
        await streaming.aclose()

    def _start(
        self,
        request: BaseRequest[Any],
        base_url: str | Default,
        headers: Mapping[str, str] | None,
        auth: AuthSetting,
        retry: RetrySetting,
        timeout: TimeoutSetting,
        follow_redirects: bool | Default,
    ) -> tuple[PreparedRequest, Auth, Retrying]:
        """The prepared request, auth and retry state every attempt at `request` shares."""
        prepared = self.prepare(request, base_url=base_url, headers=headers, timeout=timeout, follow_redirects=follow_redirects)
        return prepared, self._resolve_auth(request, auth), Retrying(_first(retry, request.__retry__, default=self.retry))

    def _exchange_sync(
        self,
        pool: ConnectionPool,
        request: BaseRequest[Any],
        base_url: str | Default,
        headers: Mapping[str, str] | None,
        auth: AuthSetting,
        retry: RetrySetting,
        timeout: TimeoutSetting,
        follow_redirects: bool | Default,
        errors: ErrorClasses | None,
    ) -> Response:
        """The successful response to `request`, after auth and retries, raising for anything else."""
        prepared, resolved_auth, retrying = self._start(request, base_url, headers, auth, retry, timeout, follow_redirects)
        attempt = 0
        while True:
            attempt += 1
            reached: list[str] = []
            result = self._attempt(pool, self._exchange(resolved_auth.flow(prepared), prepared, request), attempt, reached)
            wait = retrying.wait_after(result, reached)
            if wait is None:
                return self._finish(request, result, errors)
            time.sleep(wait)

    async def _exchange_async(
        self,
        pool: AsyncConnectionPool,
        request: BaseRequest[Any],
        base_url: str | Default,
        headers: Mapping[str, str] | None,
        auth: AuthSetting,
        retry: RetrySetting,
        timeout: TimeoutSetting,
        follow_redirects: bool | Default,
        errors: ErrorClasses | None,
    ) -> Response:
        prepared, resolved_auth, retrying = self._start(request, base_url, headers, auth, retry, timeout, follow_redirects)
        attempt = 0
        while True:
            attempt += 1
            reached: list[str] = []
            result = await self._attempt_async(
                pool, self._exchange(resolved_auth.flow(prepared), prepared, request), attempt, reached
            )
            wait = retrying.wait_after(result, reached)
            if wait is None:
                return self._finish(request, result, errors)
            await asyncio.sleep(wait)

    def _attempt(
        self, pool: ConnectionPool, exchange: _Exchange, attempt: int, reached: list[str], opened: "_Opened | None" = None
    ) -> RetryResult:
        """
        Runs one attempt: the whole exchange, with every response read in full, except that with `opened` a 2xx
        response to the caller's own request is left unread in `opened`, and the flow sees it with an empty body. That
        stream is closed if the flow sends another request; otherwise the caller closes it. The method of each of the
        caller's own requests that may have reached the server, redirects included, is added to `reached`.
        """
        try:
            outgoing = next(exchange)
            while True:
                own = outgoing.own
                response = self._send(pool, outgoing, attempt, reached if outgoing.resent else None, opened if own else None)
                try:
                    outgoing = exchange.send(response)
                except StopIteration as done:
                    final: Response = done.value
                    return final
                if opened is not None:
                    opened.close()
        except Exception as error:
            return error
        finally:
            # A failure's traceback keeps the suspended flows alive; closing them runs their cleanup (such as releasing a
            # lock) before any retry, and on cancellation too.
            exchange.close()

    def _send(
        self,
        pool: ConnectionPool,
        outgoing: "_Outgoing",
        attempt: int,
        reached: list[str] | None,
        opened: "_Opened | None",
    ) -> Response:
        """
        Sends a request, and each redirect it is told to follow, returning the last response. With `opened`, a 2xx
        response is streamed: its body is left unread in `opened`, and the response returned has an empty body. With
        `reached`, the method of each request that may have reached the server is added to it.
        """
        request, redirects = outgoing.request, 0
        while True:
            started = time.monotonic()
            try:
                with transport_errors(request):
                    if opened is not None:
                        raw = opened.open(pool, request)
                        if _success_status(raw.status):
                            opened.raw, content = raw, b""
                        else:
                            content = raw.read()
                            opened.close()
                    else:
                        raw = pool.request(**_request_arguments(request))
                        content = raw.content
            except Exception as error:
                _log_exchange(request, outgoing.label, attempt, started, error)
                _record_reach(reached, request, error)
                raise
            _log_exchange(request, outgoing.label, attempt, started, raw.status)
            _record_reach(reached, request, None)
            response = _response(request, raw.status, raw.headers, content)
            if (redirect := self._redirect(response, redirects, outgoing.credentials)) is None:
                return response
            request = redirect
            redirects += 1

    async def _attempt_async(
        self,
        pool: AsyncConnectionPool,
        exchange: _Exchange,
        attempt: int,
        reached: list[str],
        opened: "_AsyncOpened | None" = None,
    ) -> RetryResult:
        try:
            outgoing = next(exchange)
            while True:
                own = outgoing.own
                response = await self._send_async(
                    pool, outgoing, attempt, reached if outgoing.resent else None, opened if own else None
                )
                try:
                    outgoing = exchange.send(response)
                except StopIteration as done:
                    final: Response = done.value
                    return final
                if opened is not None:
                    await opened.close()
        except Exception as error:
            return error
        finally:
            # A failure's traceback keeps the suspended flows alive; closing them runs their cleanup (such as releasing a
            # lock) before any retry, and on cancellation too.
            exchange.close()

    async def _send_async(
        self,
        pool: AsyncConnectionPool,
        outgoing: "_Outgoing",
        attempt: int,
        reached: list[str] | None,
        opened: "_AsyncOpened | None",
    ) -> Response:
        request, redirects = outgoing.request, 0
        while True:
            started = time.monotonic()
            try:
                with transport_errors(request):
                    if opened is not None:
                        raw = await opened.open(pool, request)
                        if _success_status(raw.status):
                            opened.raw, content = raw, b""
                        else:
                            content = await raw.aread()
                            await opened.close()
                    else:
                        raw = await pool.request(**_request_arguments(request))
                        content = raw.content
            except Exception as error:
                _log_exchange(request, outgoing.label, attempt, started, error)
                _record_reach(reached, request, error)
                raise
            _log_exchange(request, outgoing.label, attempt, started, raw.status)
            _record_reach(reached, request, None)
            response = _response(request, raw.status, raw.headers, content)
            if (redirect := self._redirect(response, redirects, outgoing.credentials)) is None:
                return response
            request = redirect
            redirects += 1

    def _redirect(self, response: Response, followed: int, credentials: frozenset[str]) -> PreparedRequest | None:
        """
        The request that follows `response` if it is a redirect its request says to follow, else `None`. Raises
        `TooManyRedirects` once `followed` redirects reach this client's `max_redirects`.
        """
        request = response.request
        location = response.headers.get("Location")
        if request is None or location is None or request.follow_redirects is not True:
            return None
        if response.status_code not in REDIRECT_STATUS_CODES:
            return None
        redirect = redirect_request(request, response.status_code, location, credentials)
        if redirect is not None and followed >= self.max_redirects:
            raise TooManyRedirects(f"exceeded {self.max_redirects} redirects", redirect)
        return redirect

    def _exchange(self, flow: AuthFlow, inherited: PreparedRequest, request: BaseRequest[Any], *, own: bool = True) -> _Exchange:
        """
        Runs an auth flow down to the requests to send. A request model the flow yields is prepared with this client's
        settings and sent through its own route-level auth only, never this client's default auth, which would recurse.
        A `PreparedRequest` the flow builds itself takes any setting it leaves `DEFAULT` (`timeout`, `follow_redirects`)
        from `inherited`, the prepared `request` the flow is for. It counts as that request (`own`) only with the same
        method and URL, the query aside, which auth may add to; anything else, such as a challenge the flow sends
        first, is read in full like a fetch.
        """
        try:
            outgoing = next(flow)
            while True:
                fetched: BaseRequest[Any] | None = None
                if isinstance(outgoing, BaseRequest):
                    fetched = outgoing
                    route_auth = outgoing.__auth__
                    inner_auth = route_auth if isinstance(route_auth, Auth) else Auth()
                    inner = self.prepare(outgoing)
                    response = yield from self._exchange(inner_auth.flow(inner), inner, outgoing, own=False)
                else:
                    sent = _inherit(outgoing, inherited)
                    is_own = own and _same_target(sent, inherited)
                    response = yield _Outgoing(sent, type(request).__name__, is_own, own, _added_headers(sent, inherited))
                try:
                    if fetched is not None and not _succeeded(response):
                        # Raised at the flow's `yield from fetch(...)`, so the flow can catch this client's error classes.
                        outgoing = flow.throw(self._error(fetched, response))
                    else:
                        outgoing = flow.send(response)
                except StopIteration:
                    return response
        finally:
            flow.close()

    def _error(self, request: BaseRequest[Any], response: Response, errors: ErrorClasses | None = None) -> HTTPStatusError:
        """The first matching error class from the `send` call's `errors`, then the request class's, then this client's."""
        return error_class(response, errors or (), request.__errors__, self.errors)(request, response)

    def _finish(self, request: BaseRequest[Any], result: RetryResult, errors: ErrorClasses | None) -> Response:
        if isinstance(result, Exception):
            raise result
        if not _succeeded(result):
            raise self._error(request, result, errors)
        return result

    def prepare(
        self,
        request: BaseRequest[Any],
        *,
        base_url: str | Default = DEFAULT,
        headers: Mapping[str, str] | None = None,
        timeout: TimeoutSetting = DEFAULT,
        follow_redirects: bool | Default = DEFAULT,
    ) -> PreparedRequest:
        """
        The request `send` would send, before auth is applied, with the same `base_url`, `headers`, `timeout` and
        `follow_redirects` overrides. Nothing is sent.

        Raises:
            TypeError: A query, form or header field holds a structured value, such as a dict, which has no encoding
                there.
            ValueError: A path field that the URL template uses is `None`.
        """
        built = build(request, _first(base_url, request.__base_url__, default=self.base_url))
        # Header fields and the body's Content-Type belong to this request instance, so they override the client's and
        # the request class's defaults; only headers passed to the call are more specific.
        prepared = replace(
            built,
            headers=(),
            timeout=as_timeout(_first(timeout, request.__timeout__, default=self.timeout)),
            follow_redirects=_first(follow_redirects, request.__follow_redirects__, default=self.follow_redirects),
        )
        for name, value in [
            ("Accept-Encoding", ACCEPT_ENCODING),
            *self.headers.items(),
            *request.__headers__.items(),
            *built.headers,
            *(headers or {}).items(),
        ]:
            prepared = prepared.with_header(name, value)
        return prepared

    def _resolve_auth(self, request: BaseRequest[Any], auth: AuthSetting) -> Auth:
        resolved = _first(auth, request.__auth__, default=self.auth)
        return Auth() if resolved is None else resolved


class Endpoint(Generic[P, ResultT]):
    """
    Attaches a request class to an `ApiClient` subclass. On a client instance it is a method with the request model's
    fields as its parameters, which builds the request and sends it: `shop.get_product(id=1)` is
    `shop.send(GetProduct(id=1))`, and `shop.get_product.stream(id=1)` is `shop.stream(GetProduct(id=1))`. For a
    `PaginatedRequest` class it is a `PaginatedEndpoint`, whose method also has `.paginate(...)`.
    """

    @overload
    def __new__(cls, request_class: Callable[Q, PaginatedRequest[U]]) -> "PaginatedEndpoint[Q, U]": ...

    @overload
    def __new__(cls, request_class: Callable[Q, BaseRequest[U]]) -> "Endpoint[Q, U]": ...

    def __new__(cls, request_class: Callable[..., BaseRequest[Any]]) -> Any:
        # Only `__new__` is defined, not `__init__`: mypy ignores the overloads above when a class has both. The
        # parameter is a `Callable` so its `ParamSpec` captures the constructor's signature, but only a request class
        # is accepted: a factory's return type isn't reliably known at runtime, so it couldn't tell a paginated one.
        if not (isinstance(request_class, type) and issubclass(request_class, BaseRequest)):
            raise TypeError(f"Endpoint takes a request class, not {request_class!r}")
        if issubclass(request_class, PaginatedRequest):
            return PaginatedEndpoint(cast(Callable[..., PaginatedRequest[Any]], request_class))
        endpoint = object.__new__(cls)
        endpoint.request_class = cast(Callable[P, BaseRequest[ResultT]], request_class)
        return endpoint

    request_class: Callable[P, BaseRequest[ResultT]]

    @overload
    def __get__(self, instance: None, owner: type[Any]) -> Self: ...

    @overload
    def __get__(self, instance: ApiClient[ConnectionPool], owner: type[Any]) -> "BoundEndpoint[P, ResultT]": ...

    @overload
    def __get__(self, instance: ApiClient[AsyncConnectionPool], owner: type[Any]) -> "AsyncBoundEndpoint[P, ResultT]": ...

    def __get__(self, instance: ApiClient[Any] | None, owner: type[Any]) -> Any:
        if instance is None:
            return self
        if isinstance(instance.connection_pool, ConnectionPool):
            return BoundEndpoint(instance, self.request_class)
        return AsyncBoundEndpoint(instance, self.request_class)


class PaginatedEndpoint(Endpoint[P, ResultT]):
    """An `Endpoint` for a `PaginatedRequest` class: `shop.list_products.paginate(limit=50)` iterates over the pages."""

    def __new__(cls, request_class: Callable[P, PaginatedRequest[ResultT]]) -> Self:
        endpoint = object.__new__(cls)
        endpoint.request_class = request_class
        endpoint.paginated_class = request_class
        return endpoint

    paginated_class: Callable[P, PaginatedRequest[ResultT]]

    @overload
    def __get__(self, instance: None, owner: type[Any]) -> Self: ...

    @overload
    def __get__(self, instance: ApiClient[ConnectionPool], owner: type[Any]) -> "BoundPaginatedEndpoint[P, ResultT]": ...

    @overload
    def __get__(
        self, instance: ApiClient[AsyncConnectionPool], owner: type[Any]
    ) -> "AsyncBoundPaginatedEndpoint[P, ResultT]": ...

    def __get__(self, instance: ApiClient[Any] | None, owner: type[Any]) -> Any:
        if instance is None:
            return self
        if isinstance(instance.connection_pool, ConnectionPool):
            return BoundPaginatedEndpoint(instance, self.paginated_class)
        return AsyncBoundPaginatedEndpoint(instance, self.paginated_class)


class BoundEndpoint(Generic[P, ResultT]):
    """
    An endpoint on a sync client: call it for the parsed result, or enter `.stream(...)` in a `with` block to read the
    response body as it arrives.
    """

    def __init__(self, client: ApiClient[ConnectionPool], request_class: Callable[P, BaseRequest[ResultT]]) -> None:
        self._client = client
        self._request_class = request_class

    def __call__(self, /, *args: P.args, **kwargs: P.kwargs) -> ResultT:
        """
        Builds the request model from the arguments and sends it with `ApiClient.send`.

        Raises:
            pydantic.ValidationError: The arguments don't validate as the request model, raised before anything is
                sent. Otherwise, anything `ApiClient.send` raises.
        """
        return self._client.send(self._request_class(*args, **kwargs))

    def stream(self, /, *args: P.args, **kwargs: P.kwargs) -> AbstractContextManager[StreamingResponse]:
        """
        Builds the request model from the arguments and streams it with `ApiClient.stream`, for a `with` block.

        Raises:
            pydantic.ValidationError: The arguments don't validate as the request model, raised by the call itself.
                Otherwise, anything `ApiClient.stream` raises, when the block is entered.
        """
        return self._client.stream(self._request_class(*args, **kwargs))


class AsyncBoundEndpoint(Generic[P, ResultT]):
    """
    An endpoint on an async client: await a call for the parsed result, or enter `.stream(...)` in an `async with`
    block to read the response body as it arrives.
    """

    def __init__(self, client: ApiClient[AsyncConnectionPool], request_class: Callable[P, BaseRequest[ResultT]]) -> None:
        self._client = client
        self._request_class = request_class

    def __call__(self, /, *args: P.args, **kwargs: P.kwargs) -> Coroutine[Any, Any, ResultT]:
        """
        Builds the request model from the arguments and sends it with `ApiClient.send`.

        Raises:
            pydantic.ValidationError: The arguments don't validate as the request model, raised by the call itself,
                before there is a coroutine to await. Otherwise, anything `ApiClient.send` raises, from the `await`.
        """
        return self._client.send(self._request_class(*args, **kwargs))

    def stream(self, /, *args: P.args, **kwargs: P.kwargs) -> AbstractAsyncContextManager[AsyncStreamingResponse]:
        """
        Builds the request model from the arguments and streams it with `ApiClient.stream`, for an `async with` block.

        Raises:
            pydantic.ValidationError: The arguments don't validate as the request model, raised by the call itself.
                Otherwise, anything `ApiClient.stream` raises, when the block is entered.
        """
        return self._client.stream(self._request_class(*args, **kwargs))


class BoundPaginatedEndpoint(BoundEndpoint[P, ResultT]):
    """A paginated endpoint on a sync client: call it for one page, or `.paginate(...)` for all of them."""

    def __init__(self, client: ApiClient[ConnectionPool], request_class: Callable[P, PaginatedRequest[ResultT]]) -> None:
        super().__init__(client, request_class)
        self._paginated_class = request_class

    def paginate(self, /, *args: P.args, **kwargs: P.kwargs) -> Iterator[ResultT]:
        """
        Builds the first request from the arguments and iterates over its pages with `ApiClient.paginate`.

        Raises:
            pydantic.ValidationError: The arguments don't validate as the request model, raised by the call itself.
                Otherwise, anything `ApiClient.paginate` raises, during iteration.
        """
        return self._client.paginate(self._paginated_class(*args, **kwargs))


class AsyncBoundPaginatedEndpoint(AsyncBoundEndpoint[P, ResultT]):
    """A paginated endpoint on an async client: await a call for one page, or `async for` over `.paginate(...)`."""

    def __init__(self, client: ApiClient[AsyncConnectionPool], request_class: Callable[P, PaginatedRequest[ResultT]]) -> None:
        super().__init__(client, request_class)
        self._paginated_class = request_class

    def paginate(self, /, *args: P.args, **kwargs: P.kwargs) -> AsyncIterator[ResultT]:
        """
        Builds the first request from the arguments and iterates over its pages, with `async for`, using
        `ApiClient.paginate`.

        Raises:
            pydantic.ValidationError: The arguments don't validate as the request model, raised by the call itself.
                Otherwise, anything `ApiClient.paginate` raises, during iteration.
        """
        return self._client.paginate(self._paginated_class(*args, **kwargs))


class _Opened:
    """
    The unread body of a streamed response, and what releases its connection. It is reused when an auth flow sends the
    caller's request again, so closing leaves it ready for the next one.
    """

    def __init__(self) -> None:
        self.stack = ExitStack()
        self.raw: httpcore2.Response | None = None
        self.request: PreparedRequest | None = None

    def open(self, pool: ConnectionPool, request: PreparedRequest) -> httpcore2.Response:
        self.request = request
        return self.stack.enter_context(pool.stream(**_request_arguments(request)))

    def close(self) -> None:
        self.raw, request, self.request = None, self.request, None
        if request is None:
            self.stack.close()
            return
        with transport_errors(request):
            self.stack.close()


class _AsyncOpened:
    """
    `_Opened` for an async pool. Releasing runs in a task of its own, shielded, so cancelling `close` can't leave the
    connection half released, and closing again waits for the same release.
    """

    def __init__(self) -> None:
        self.stack = AsyncExitStack()
        self.raw: httpcore2.Response | None = None
        self.request: PreparedRequest | None = None
        self._closing: asyncio.Future[None] | None = None

    async def open(self, pool: AsyncConnectionPool, request: PreparedRequest) -> httpcore2.Response:
        self.request = request
        return await self.stack.enter_async_context(pool.stream(**_request_arguments(request)))

    async def close(self) -> None:
        if self._closing is None:
            self.raw, request, self.request = None, self.request, None
            self._closing = asyncio.ensure_future(self._release(request))
            # Retrieves the outcome even if every `close` awaiting it was cancelled, so asyncio doesn't report it.
            self._closing.add_done_callback(lambda task: task.cancelled() or task.exception())
        closing = self._closing
        try:
            await asyncio.shield(closing)
        finally:
            if closing.done() and self._closing is closing:
                self._closing = None

    async def _release(self, request: PreparedRequest | None) -> None:
        if request is None:
            await self.stack.aclose()
            return
        with transport_errors(request):
            await self.stack.aclose()


def _request_arguments(request: PreparedRequest) -> dict[str, Any]:
    """httpcore2's `request` arguments for `request`, whose timeout `_exchange` has resolved."""
    phases = request.timeout if isinstance(request.timeout, Timeout) else Timeout(None)
    return {
        "method": request.method,
        "url": _httpcore_url(request.url),
        "headers": list(request.headers),
        "content": request.body,
        "extensions": {"timeout": phases.extension()},
    }


def _httpcore_url(url: str) -> httpcore2.URL:
    """
    `url` as httpcore2's parts. httpcore2 parses a string with `urlparse`, which drops the last path segment's
    `;parameters`, so the target is taken from `urlsplit`, without the fragment, which is never sent.
    """
    parts = urlsplit(url)
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return httpcore2.URL(scheme=parts.scheme, host=parts.hostname or "", port=parts.port, target=target)


def _same_target(request: PreparedRequest, other: PreparedRequest) -> bool:
    """Whether both requests have the same method and URL, the query and fragment aside."""
    return request.method.upper() == other.method.upper() and redacted_url(request.url) == redacted_url(other.url)


def _first(*settings: V | Default, default: V) -> V:
    for setting in settings:
        if not isinstance(setting, Default):
            return setting
    return default


def _succeeded(response: Response) -> bool:
    return _success_status(response.status_code)


def _success_status(status: int) -> bool:
    return 200 <= status < 300


async def _once(content: bytes) -> AsyncIterator[bytes]:
    yield content


def _log_exchange(request: PreparedRequest, label: str, attempt: int, started: float, outcome: int | Exception) -> None:
    """
    Logs one request and its status or failure at INFO, with its URL redacted (`redacted_url`). Bodies are never
    logged.
    """
    url = redacted_url(request.url)
    result = f"-> {outcome}" if isinstance(outcome, int) else f"failed: {type(outcome).__name__}"
    retry = f", attempt {attempt}" if attempt > 1 else ""
    elapsed = (time.monotonic() - started) * 1000
    logger.info("%s: %s %s %s (%.0f ms%s)", label, request.method, url, result, elapsed, retry)


def _response(request: PreparedRequest, status: int, headers: list[tuple[bytes, bytes]], content: bytes) -> Response:
    """The response as httpdantic presents it, with its body decoded by its `Content-Encoding`."""
    decoded_headers = Headers([(name.decode("latin-1"), value.decode("latin-1")) for name, value in headers])
    return Response(
        request=request,
        url=request.url,
        status_code=status,
        headers=decoded_headers,
        body=decode_body(content, decoded_headers, request) if content else b"",
    )


def _added_headers(request: PreparedRequest, before: PreparedRequest) -> frozenset[str]:
    """The lowercased names of the headers `request` has that `before`, the request before auth, doesn't have as is."""
    kept = set(before.headers)
    return frozenset(name.lower() for name, value in request.headers if (name, value) not in kept)


def _record_reach(reached: list[str] | None, request: PreparedRequest, error: Exception | None) -> None:
    """
    Adds `request`'s method to `reached` unless `error` shows it never reached the server. Any other failure, including
    one a custom pool raises, may have come after the server got the request.
    """
    if reached is not None and not isinstance(error, UNSENT_EXCEPTIONS):
        reached.append(request.method.upper())


def _inherit(request: PreparedRequest, inherited: PreparedRequest) -> PreparedRequest:
    """`request` with each setting it leaves `DEFAULT` taken from `inherited`."""
    if isinstance(request.timeout, Default):
        request = replace(request, timeout=inherited.timeout)
    if isinstance(request.follow_redirects, Default):
        request = replace(request, follow_redirects=inherited.follow_redirects)
    return request
