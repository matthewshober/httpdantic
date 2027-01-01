import asyncio
import functools
import threading
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Iterable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import Generic, Literal, overload

from typing_extensions import ParamSpec, TypeVar

P = ParamSpec("P")
T = TypeVar("T")
ResultT = TypeVar("ResultT")


@overload
def iter_concurrently(
    callables: Iterable[Callable[[], T]], max_concurrency: int, *, raise_on_exception: Literal[True] = True
) -> Generator[T]: ...
@overload
def iter_concurrently(
    callables: Iterable[Callable[[], T]], max_concurrency: int, *, raise_on_exception: bool
) -> Generator[T | Exception]: ...
def iter_concurrently(
    callables: Iterable[Callable[[], T]], max_concurrency: int, *, raise_on_exception: bool = True
) -> Generator[T | Exception]:
    """
    Calls `callables` on up to `max_concurrency` threads, yielding their results in input order.

    At most `max_concurrency` calls are outstanding, counting finished ones whose results wait for an earlier result:
    a new call starts whenever the next result in order is taken, so a slow call holds back the results after it, and
    the work too once `max_concurrency` results wait behind it. Results are never buffered without bound. Use
    `functools.partial` to pass arguments.

    An exception is raised when its turn comes, after the results before it; with `raise_on_exception=False` it is
    yielded in place of the result instead. Nothing runs until iteration starts. Leaving a loop early starts no more
    calls, and closing the generator, which `contextlib.closing` does on exit and garbage collection does eventually,
    waits for the calls already running.

    Raises:
        ValueError: `max_concurrency` is less than 1, when iteration starts.
    """
    _check_concurrency(max_concurrency)
    pending = enumerate(callables)
    with ThreadPoolExecutor(max_concurrency) as executor:
        running: dict[Future[T], int] = {}
        finished: dict[int, Future[T]] = {}

        def fill() -> None:
            while len(running) + len(finished) < max_concurrency and (item := next(pending, None)) is not None:
                running[executor.submit(item[1])] = item[0]

        fill()
        next_index = 0
        try:
            while running or finished:
                while next_index not in finished:
                    done, _ = wait(running, return_when=FIRST_COMPLETED)
                    for future in done:
                        finished[running.pop(future)] = future
                future = finished.pop(next_index)
                next_index += 1
                fill()
                yield _outcome(future.exception(), future.result, raise_on_exception)
        finally:
            executor.shutdown(cancel_futures=True)


@overload
def aiter_concurrently(
    functions: Iterable[Callable[[], Awaitable[T]]], max_concurrency: int, *, raise_on_exception: Literal[True] = True
) -> AsyncGenerator[T]: ...
@overload
def aiter_concurrently(
    functions: Iterable[Callable[[], Awaitable[T]]], max_concurrency: int, *, raise_on_exception: bool
) -> AsyncGenerator[T | Exception]: ...
async def aiter_concurrently(
    functions: Iterable[Callable[[], Awaitable[T]]], max_concurrency: int, *, raise_on_exception: bool = True
) -> AsyncGenerator[T | Exception]:
    """
    Awaits `functions` as up to `max_concurrency` asyncio tasks, yielding their results in input order.

    The async counterpart of `iter_concurrently`, with the same ordering, exception and `ValueError` rules. Leaving an
    `async for` loop early starts no more calls, but the tasks already running keep running until the generator is
    closed: `await` its `aclose()`, or use `contextlib.aclosing`, to cancel them at once.
    """
    _check_concurrency(max_concurrency)
    pending = enumerate(functions)
    running: dict[asyncio.Task[T], int] = {}
    finished: dict[int, asyncio.Task[T]] = {}

    async def run(function: Callable[[], Awaitable[T]]) -> T:
        return await function()

    def fill() -> None:
        while len(running) + len(finished) < max_concurrency and (item := next(pending, None)) is not None:
            running[asyncio.create_task(run(item[1]))] = item[0]

    next_index = 0
    try:
        fill()
        while running or finished:
            while next_index not in finished:
                done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    finished[running.pop(task)] = task
            task = finished.pop(next_index)
            next_index += 1
            fill()
            yield _outcome(task.exception(), task.result, raise_on_exception)
    finally:
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        # Completed tasks never yielded still hold their exceptions; retrieving them keeps asyncio from logging them.
        for task in finished.values():
            if not task.cancelled():
                task.exception()


def _check_concurrency(max_concurrency: int) -> None:
    if max_concurrency < 1:
        raise ValueError(f"max_concurrency must be at least 1, got {max_concurrency}")


def _outcome(error: BaseException | None, result: Callable[[], T], raise_on_exception: bool) -> T | Exception:
    if error is None:
        return result()
    if raise_on_exception or not isinstance(error, Exception):
        raise error
    return error


class CachedFunction(Generic[P, ResultT]):
    """A function wrapped by `thread_safe_cache`."""

    def __init__(self, function: Callable[P, ResultT]) -> None:
        cached = functools.cache(function)
        # `functools.cache` types its arguments as `Hashable`, which `P` can't promise; a call with unhashable
        # arguments raises `TypeError` at runtime instead.
        self._cached: Callable[..., ResultT] = cached
        self._cache_clear = cached.cache_clear
        self._lock = threading.RLock()
        functools.update_wrapper(self, function)

    def __call__(self, /, *args: P.args, **kwargs: P.kwargs) -> ResultT:
        """The cached result for these arguments, calling the function on the first call with them."""
        with self._lock:
            return self._cached(*args, **kwargs)

    def cache_clear(self) -> None:
        """Forgets every cached result."""
        with self._lock:
            self._cache_clear()


def thread_safe_cache(function: Callable[P, T]) -> CachedFunction[P, T]:
    """
    `functools.cache` that calls `function` once per set of arguments even when threads ask at the same time.

    Calls are serialized by one lock, so a slow first call makes the others wait for its result instead of repeating
    it. For functions, not methods: the wrapper doesn't bind `self`.
    """
    return CachedFunction(function)
