import asyncio
import gc
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from functools import partial
from typing import Any

import pytest

from httpdantic import ApiClient, AsyncConnectionPool, BaseRequest, ConnectionPool, get
from httpdantic.concurrent import aiter_concurrently, iter_concurrently, thread_safe_cache


class Tracker:
    """Counts how many calls run at once."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.started: list[int] = []

    def call(self, value: int, delay: float) -> int:
        with self.lock:
            self.started.append(value)
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(delay)
        with self.lock:
            self.active -= 1
        return value

    async def acall(self, value: int, delay: float) -> int:
        self.started.append(value)
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(delay)
        self.active -= 1
        return value


def fail(message: str) -> int:
    raise ValueError(message)


async def afail(message: str) -> int:
    raise ValueError(message)


DELAYS = [0.05, 0.01, 0.03, 0.0, 0.02, 0.04]


def test_results_keep_input_order_with_bounded_concurrency() -> None:
    tracker = Tracker()
    results = list(iter_concurrently([partial(tracker.call, i, d) for i, d in enumerate(DELAYS)], 3))
    assert results == list(range(len(DELAYS)))
    assert tracker.peak == 3


def test_calls_run_concurrently() -> None:
    started = time.perf_counter()
    list(iter_concurrently([partial(time.sleep, 0.1)] * 5, 5))
    assert time.perf_counter() - started < 0.3


def test_exception_is_raised_in_turn() -> None:
    tracker = Tracker()
    callables: list[Callable[[], int]] = [partial(tracker.call, 0, 0.05), lambda: 1, partial(fail, "third"), lambda: 3]
    results = iter_concurrently(callables, 4)
    assert next(results) == 0
    assert next(results) == 1
    with pytest.raises(ValueError, match="third"):
        next(results)


def test_exceptions_as_results() -> None:
    callables: list[Callable[[], int]] = [lambda: 0, partial(fail, "one"), lambda: 2]
    results = list(iter_concurrently(callables, 2, raise_on_exception=False))
    assert results[0] == 0 and results[2] == 2
    assert isinstance(results[1], ValueError) and str(results[1]) == "one"


def test_closing_early_starts_no_more_work() -> None:
    tracker = Tracker()
    results = iter_concurrently((partial(tracker.call, i, 0.01) for i in range(100)), 2)
    assert next(results) == 0
    results.close()
    assert len(tracker.started) < 10


def test_a_slow_first_call_holds_back_new_work() -> None:
    tracker = Tracker()
    calls = [partial(tracker.call, 0, 0.3), *(partial(tracker.call, value, 0) for value in range(1, 100))]
    results = iter_concurrently(calls, max_concurrency=4)
    assert next(results) == 0
    assert len(tracker.started) <= 5
    assert list(results) == list(range(1, 100))


def test_rejects_concurrency_below_one() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        list(iter_concurrently([lambda: 0], 0))


@pytest.mark.anyio
async def test_async_results_keep_input_order_with_bounded_concurrency() -> None:
    tracker = Tracker()
    functions: list[Callable[[], Awaitable[int]]] = [partial(tracker.acall, i, d) for i, d in enumerate(DELAYS)]
    assert [result async for result in aiter_concurrently(functions, 3)] == list(range(len(DELAYS)))
    assert tracker.peak == 3


@pytest.mark.anyio
async def test_async_slow_first_call_holds_back_new_work() -> None:
    started: list[int] = []

    def call(value: int) -> Callable[[], Awaitable[int]]:
        async def run() -> int:
            started.append(value)
            await asyncio.sleep(0.2 if value == 0 else 0)
            return value

        return run

    results = aiter_concurrently([call(value) for value in range(100)], max_concurrency=4)
    assert await anext(results) == 0
    assert len(started) <= 5
    assert [result async for result in results] == list(range(1, 100))


@pytest.mark.anyio
async def test_async_exceptions() -> None:
    functions: list[Callable[[], Awaitable[int]]] = [partial(Tracker().acall, 0, 0), partial(afail, "one")]
    with pytest.raises(ValueError, match="one"):
        async for _ in aiter_concurrently(functions, 2):
            pass
    results = [result async for result in aiter_concurrently(functions, 2, raise_on_exception=False)]
    assert results[0] == 0 and isinstance(results[1], ValueError)


@pytest.mark.anyio
async def test_async_closing_early_cancels_running_tasks() -> None:
    tracker = Tracker()
    started = time.perf_counter()
    results = aiter_concurrently([partial(tracker.acall, 0, 0), partial(tracker.acall, 1, 10)], 2)
    assert await anext(results) == 0
    await results.aclose()
    assert tracker.started == [0, 1]
    assert time.perf_counter() - started < 1


def test_thread_safe_cache_calls_once_under_contention() -> None:
    calls: list[str] = []

    @thread_safe_cache
    def token(scope: str) -> str:
        calls.append(scope)
        time.sleep(0.05)
        return f"token:{scope}"

    assert set(iter_concurrently([partial(token, "read")] * 8, 8)) == {"token:read"}
    assert token("write") == "token:write"
    assert calls == ["read", "write"]
    token.cache_clear()
    token("read")
    assert calls == ["read", "write", "read"]


def test_a_cached_function_can_take_self_by_keyword() -> None:
    @thread_safe_cache
    def double(self: int) -> int:
        return self * 2

    assert double(self=3) == 6


@get("/text")
class GetText(BaseRequest[str]):
    pass


def test_sends_requests_concurrently(base_url: str) -> None:
    with ConnectionPool() as pool:
        client = ApiClient(pool, base_url=base_url)
        assert list(iter_concurrently([partial(client.send, GetText())] * 5, 5)) == ["hello"] * 5


@pytest.mark.anyio
async def test_sends_requests_concurrently_async(base_url: str) -> None:
    async with AsyncConnectionPool() as pool:
        client = ApiClient(pool, base_url=base_url)
        sends = [partial(client.send, GetText())] * 5
        assert [text async for text in aiter_concurrently(sends, 5)] == ["hello"] * 5


@pytest.mark.anyio
async def test_async_failing_input_cancels_tasks_already_started() -> None:
    tracker = Tracker()

    def functions() -> Iterator[Callable[[], Awaitable[int]]]:
        yield partial(tracker.acall, 0, 10)
        raise RuntimeError("broken input")

    with pytest.raises(RuntimeError, match="broken input"):
        await anext(aiter_concurrently(functions(), 2))
    started_by_it = [
        task for task in asyncio.all_tasks() if "aiter_concurrently" in getattr(task.get_coro(), "__qualname__", "")
    ]
    assert started_by_it == []


@pytest.mark.anyio
async def test_async_closing_retrieves_exceptions_of_finished_tasks() -> None:
    loop = asyncio.get_running_loop()
    unretrieved: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _, context: unretrieved.append(context))
    results = aiter_concurrently([partial(Tracker().acall, 0, 0.2), partial(afail, "later")], 2)
    assert await anext(results) == 0  # By now the second task has failed, before its turn to be yielded.
    await results.aclose()
    del results
    gc.collect()
    assert unretrieved == []
