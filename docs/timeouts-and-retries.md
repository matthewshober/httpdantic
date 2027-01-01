# Timeouts and retries

## Timeouts

By default, each phase of a request (connecting, waiting for a free connection, and each read or write) may take at most 5 seconds; this is not a deadline for the whole request. Set `timeout` like any other [setting](client.md#settings), as a number of seconds or a `Timeout` with per-phase limits. `None` waits forever:

```python
from httpdantic import Timeout


@post("/products/add", timeout=Timeout(30, connect=5))
class ImportProduct(BaseRequest[Product]):
    title: str
    price: float


with ConnectionPool() as pool:
    shop = DummyJSON(pool, timeout=10)
    imported = shop.send(ImportProduct(title="Lamp", price=9.5))  # Product
```

`ImportProduct` may take 30 seconds per phase, but only 5 to connect, while the client's other requests get 10. A timeout raises a `TimeoutException`, a kind of [`RequestError`](errors.md), named for the phase: `ConnectTimeout`, `ReadTimeout`, `WriteTimeout` or `PoolTimeout`.

## Retries

A retry policy maps each condition to retry on to how long to wait before trying again. Set it as `retry`, like a timeout:

```python
from httpdantic.retry import (
    TRANSIENT_EXCEPTIONS,
    TRANSIENT_STATUS_CODES,
    RetryLimitExceededError,
    exponential,
    retry_if_exception_type,
    retry_if_response_status_code,
    retry_if_safe_to_resend,
    wait_until_rate_limit_is_reset,
)


class PatientDummyJSON(DummyJSON[PoolT]):
    retry = {
        retry_if_safe_to_resend(retry_if_response_status_code(503)): exponential(max=10).stop_after_attempt(2),
    }


with ConnectionPool() as pool:
    try:
        retried = PatientDummyJSON(pool).get_product(id=1)  # Product
    except RetryLimitExceededError as error:
        print(error)  # Gave up after 2 attempt(s): response status code is 503
```

A 503 is tried again once, after a second. If the second attempt is a 503 too, the policy gives up with `RetryLimitExceededError`, whose `result` is the last response or exception. An attempt that ends any other way is the call's outcome: a result, or the usual [error](errors.md).

`retry_if_safe_to_resend` is there because a retry sends the request again: it retries a GET, but not a POST the server may already have applied, which could create a second product. [What a retry sends again](#what-a-retry-sends-again) explains when resending is safe.

- `exponential()` backs off, 1, 2, 4... seconds by default. `wait_until_rate_limit_is_reset()` waits as long as the response says, from `Retry-After` or a rate-limit header such as DummyJSON's `X-RateLimit-Reset`, at most an hour by default.
- A wait gives up after 3 attempts unless you chain `.stop_after_attempt(n)`, or `.stop_after_duration(seconds)`, a deadline that also gives up early when the next wait would end after it.
- `TRANSIENT_STATUS_CODES` (500, 502, 503 and 504) and `TRANSIENT_EXCEPTIONS` (connection errors, timeouts and connections closed early) are the usual things to retry. `retry_if_response_text`, `retry_if_response` and `retry_if` match the body or a function of your own.

Each class's docstring gives its exact rules, such as the headers `wait_until_rate_limit_is_reset` reads.

A policy can have several conditions. The first that matches an attempt decides, and each one counts its own attempts within the call:

```python
class ResilientDummyJSON(DummyJSON[PoolT]):
    retry = {
        retry_if_response_status_code(429): wait_until_rate_limit_is_reset(ceiling_seconds=60).stop_after_attempt(5),
        retry_if_safe_to_resend(retry_if_response_status_code(*TRANSIENT_STATUS_CODES)): exponential(max=30),
        retry_if_safe_to_resend(retry_if_exception_type(*TRANSIENT_EXCEPTIONS)): exponential().stop_after_attempt(4),
    }
```

To send one request without retries, pass `retry=None` to `send`, or to its route decorator for every call.

## What a retry sends again

A POST that timed out may already have been applied, so sending it again could add a second product. `retry_if_safe_to_resend` lets its condition retry only when every request the attempt may have delivered has an idempotent method (GET, HEAD, OPTIONS, TRACE, PUT, DELETE). A request that failed to connect never reached the server, so it doesn't count, and neither do requests an auth flow `fetch`es. A redirected POST does count, even if the failure came from the GET it redirected to, because retrying sends the POST again.

The 429 condition above isn't guarded, so it retries a POST too. That relies on the API not applying a request it answers with 429, which is what a rate limit means, but not every API promises it. Guard it as well if yours doesn't.

An attempt is the whole exchange: the [auth flow](auth.md), any token it fetches, and any [redirects](redirects-and-compression.md). A retry runs it all again, so a request an auth flow fetches has no retries of its own, and its failure is retried, or not, by the policy of the call it was for. `ConnectionPool(retries=...)` also retries failed connections, inside each attempt, so the two multiply.
