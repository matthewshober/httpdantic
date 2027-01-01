from collections.abc import AsyncGenerator, Callable, Generator
from functools import partial
from typing import assert_type

from httpdantic import ApiClient, AsyncConnectionPool, BaseRequest, ConnectionPool, get
from httpdantic.concurrent import CachedFunction, aiter_concurrently, iter_concurrently, thread_safe_cache


@get("/zen")
class GetZen(BaseRequest[str]):
    pass


def number() -> int:
    return 1


async def anumber() -> int:
    return 1


def iter_concurrently_yields_results(flag: bool) -> None:
    assert_type(iter_concurrently([number], 2), Generator[int])
    assert_type(iter_concurrently([number], 2, raise_on_exception=True), Generator[int])
    assert_type(iter_concurrently([number], 2, raise_on_exception=False), Generator[int | Exception])
    assert_type(iter_concurrently([number], 2, raise_on_exception=flag), Generator[int | Exception])


def iter_concurrently_sends_requests(client: ApiClient[ConnectionPool]) -> None:
    assert_type(iter_concurrently([partial(client.send, GetZen())], 2), Generator[str])


def iter_concurrently_rejects_bad_arguments() -> None:
    iter_concurrently([number], "2")  # type: ignore[call-overload]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    iter_concurrently([number], 2, False)  # type: ignore[call-overload]  # pyright: ignore[reportCallIssue]  # ty: ignore[no-matching-overload]


def aiter_concurrently_yields_results(flag: bool) -> None:
    assert_type(aiter_concurrently([anumber], 2), AsyncGenerator[int])
    assert_type(aiter_concurrently([anumber], 2, raise_on_exception=False), AsyncGenerator[int | Exception])
    assert_type(aiter_concurrently([anumber], 2, raise_on_exception=flag), AsyncGenerator[int | Exception])


def aiter_concurrently_sends_requests(client: ApiClient[AsyncConnectionPool]) -> None:
    assert_type(aiter_concurrently([partial(client.send, GetZen())], 2), AsyncGenerator[str])


def aiter_concurrently_rejects_sync_functions() -> None:
    aiter_concurrently([number], 2)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


@thread_safe_cache
def token(scope: str) -> str:
    return scope


def thread_safe_cache_keeps_the_signature() -> None:
    _cached: Callable[[str], str] = token
    _wrapper: CachedFunction[..., str] = token
    assert_type(token("read"), str)
    token.cache_clear()
    token(1)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    token()  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]  # ty: ignore[missing-argument]
