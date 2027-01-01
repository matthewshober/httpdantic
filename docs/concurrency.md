# Concurrency

To make many independent calls without sending them one at a time, or all at once, `iter_concurrently` runs them on at most `max_concurrency` threads and yields their results in input order. `aiter_concurrently` does the same with asyncio tasks. Pass each call as a function of no arguments, with `functools.partial`. Nothing runs until the loop starts, and a `max_concurrency` below 1 raises `ValueError` then:

```python
from functools import partial

from httpdantic.concurrent import aiter_concurrently, iter_concurrently

with ConnectionPool() as pool:
    shop = DummyJSON(pool)
    calls = [partial(shop.get_product, id=product_id) for product_id in range(1, 21)]
    for item in iter_concurrently(calls, max_concurrency=5):
        print(item.title)


async def fetch_products() -> None:
    async with AsyncConnectionPool() as pool:
        shop = DummyJSON(pool)
        calls = [partial(shop.get_product, id=product_id) for product_id in range(1, 21)]
        async for found_product in aiter_concurrently(calls, max_concurrency=5):
            print(found_product.title)
```

A slow call holds back the results after it, since they are yielded in order, and at most `max_concurrency` calls are outstanding, so results never pile up behind it. A call that raises raises from the loop when its turn comes, after the results before it. With `raise_on_exception=False`, the exception is yielded in its place instead, and the loop carries on:

```python
with ConnectionPool() as pool:
    shop = DummyJSON(pool)
    outcomes = list(
        iter_concurrently([partial(shop.get_product, id=1), partial(shop.get_product, id=0)], 2, raise_on_exception=False)
    )
    failures = [outcome for outcome in outcomes if isinstance(outcome, Exception)]
```

Make the pool's `max_connections` at least `max_concurrency`, or calls wait for a connection.

## Stopping early

Leaving the loop early starts no more calls, but the calls already running finish in the background until the generator is closed. Closing `iter_concurrently`'s generator waits for them; closing `aiter_concurrently`'s cancels them. A generator you loop over directly is closed when it is garbage collected, which for an async generator may be much later. To close it when the loop ends, use `contextlib.closing` or `contextlib.aclosing`:

```python
from contextlib import aclosing


async def find_a_bargain() -> None:
    async with AsyncConnectionPool() as pool:
        shop = DummyJSON(pool)
        calls = [partial(shop.get_product, id=product_id) for product_id in range(1, 21)]
        async with aclosing(aiter_concurrently(calls, max_concurrency=5)) as candidates:
            async for candidate in candidates:
                if candidate.price < 10:
                    break  # Leaving the `async with` cancels the calls still running.
```
