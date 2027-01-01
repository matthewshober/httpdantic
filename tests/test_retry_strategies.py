import re
import time
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

from httpdantic import BaseRequest, ConnectError, HTTPStatusError, PreparedRequest, ReadTimeout, Response, get
from httpdantic.retry import (
    TRANSIENT_EXCEPTIONS,
    TRANSIENT_STATUS_CODES,
    RetryState,
    exponential,
    retry_if,
    retry_if_exception_type,
    retry_if_response,
    retry_if_response_status_code,
    retry_if_response_text,
    retry_if_safe_to_resend,
    stop_after_attempt,
    stop_after_duration,
    wait_until_rate_limit_is_reset,
)

SENT = PreparedRequest("GET", "http://127.0.0.1:9/")
"""A request that transport errors built by hand say they were sending."""


@get("/items")
class ListItems(BaseRequest[str]):
    pass


def response(status: int = 200, body: bytes = b"", headers: dict[str, str] | None = None) -> Response:
    return Response(url="http://test", status_code=status, headers=headers or {}, body=body)


# Conditions: whether to retry, and the reason logged for it.


def test_conditions() -> None:
    assert retry_if_response_status_code(*TRANSIENT_STATUS_CODES).should_retry(response(503)) == "response status code is 503"
    assert retry_if_response_status_code(429).should_retry(response(503)) is None
    assert retry_if_response_status_code(429).should_retry(ConnectError("refused", SENT)) is None
    error = HTTPStatusError(ListItems(), response(429))
    assert retry_if_response_status_code(429).should_retry(error) == "response status code is 429"

    assert retry_if_response_text("Busy", case=False).should_retry(response(body=b"busy")) == "response text is 'Busy'"
    assert retry_if_response_text("Busy").should_retry(response(body=b"busy")) is None
    assert retry_if_response_text(r"try \w+", regex=True).should_retry(response(body=b"please try later")) is not None

    assert retry_if_response(lambda r: r.status_code == 409).should_retry(response(409)) == "response condition held"
    assert retry_if_response(lambda r: "conflict" if r.status_code == 409 else False).should_retry(response(409)) == "conflict"
    assert retry_if(lambda r: isinstance(r, ValueError)).should_retry(ValueError()) == "condition held"
    assert retry_if(lambda r: "").should_retry(ValueError()) is None

    assert retry_if_exception_type(*TRANSIENT_EXCEPTIONS).should_retry(ReadTimeout("slow", SENT)) == "ReadTimeout"
    assert retry_if_exception_type(*TRANSIENT_EXCEPTIONS).should_retry(ValueError()) is None
    assert retry_if_exception_type(ValueError).should_retry(ValueError("bad")) == "ValueError"


def test_reasons_never_quote_a_body() -> None:
    status_error = HTTPStatusError(ListItems(), response(503, b"secret details"))
    assert retry_if_exception_type(HTTPStatusError).should_retry(status_error) == "HTTPStatusError (503)"
    reason = retry_if_response_text("busy", regex=True).should_retry(response(body=b"secret token 123, server busy"))
    assert reason == "response text matches 'busy'"


def test_only_requests_safe_to_resend_are_retried() -> None:
    transient = retry_if_safe_to_resend(retry_if_exception_type(*TRANSIENT_EXCEPTIONS))
    get_request, post_request = PreparedRequest("GET", "https://x.test/a"), PreparedRequest("POST", "https://x.test/a")
    assert transient.should_retry(ReadTimeout("slow", get_request)) == "ReadTimeout"
    assert transient.should_retry(ReadTimeout("slow", post_request)) is None
    assert transient.should_retry(ConnectError("refused", post_request)) == "ConnectError"

    on_503 = retry_if_safe_to_resend(retry_if_response_status_code(503), methods=["get", "post"])
    assert on_503.should_retry(Response(status_code=503, request=post_request)) == "response status code is 503"
    assert on_503.should_retry(Response(status_code=503, request=PreparedRequest("PATCH", "https://x.test/a"))) is None
    assert on_503.should_retry(Response(status_code=503)) is None  # A response that doesn't say what it answers.
    assert on_503.should_retry(Response(status_code=200, request=get_request)) is None


# Waits: how long to sleep before the next attempt.


def test_exponential() -> None:
    assert [exponential()(n, response()) for n in (1, 2, 3, 4)] == [1, 2, 4, 8]
    assert [exponential(multiplier=3, min=4, max=10)(n, response()) for n in (1, 2, 3)] == [4, 6, 10]
    assert exponential(max=60)(10_000, response()) == 60


def test_rate_limit_wait_reads_headers() -> None:
    wait = wait_until_rate_limit_is_reset(floor_seconds=1, ceiling_seconds=100)
    soon = datetime.now(UTC) + timedelta(seconds=30)
    assert wait(1, response(429, headers={"Retry-After": "7"})) == 7
    assert 25 <= wait(1, response(429, headers={"retry-after": format_datetime(soon, usegmt=True)})) <= 30
    assert wait(1, response(429, headers={"RateLimit-Reset": "12"})) == 12
    assert 25 <= wait(1, response(429, headers={"RateLimit-Reset": str(soon.timestamp())})) <= 30
    assert 25 <= wait(1, response(429, headers={"X-RateLimit-Reset": str(soon.timestamp())})) <= 30
    assert 25 <= wait(1, response(429, headers={"X-Rate-Limit-Reset": str(soon.timestamp())})) <= 30
    assert 25 <= wait(1, response(429, headers={"X-RateLimit-Reset-At": soon.isoformat()})) <= 30
    naive = soon.replace(tzinfo=None).isoformat()  # A timestamp without a time zone is UTC.
    assert 25 <= wait(1, response(429, headers={"X-RateLimit-Reset-At": naive})) <= 30
    assert wait(1, response(429, headers={"Retry-After": "1000"})) == 100
    assert wait(1, response(429, headers={"Retry-After": "0"})) == 1
    assert wait(1, response(429)) == 1
    assert wait(1, ConnectError("refused", SENT)) == 1


def test_rate_limit_wait_skips_a_malformed_header() -> None:
    wait = wait_until_rate_limit_is_reset(floor_seconds=1)
    assert wait(1, response(429, headers={"Retry-After": "not a date"})) == 1
    for date in ("not a date", "Mon, 01 Jan 99999999999 00:00:00 GMT", "Mon, 01 Jan 10000 00:00:00 GMT"):
        assert wait(1, response(429, headers={"Retry-After": date, "RateLimit-Reset": "70"})) == 70


def test_rate_limit_wait_reads_429_body() -> None:
    wait = wait_until_rate_limit_is_reset(regex_search_pattern=r"available in (\d+) seconds")
    assert wait(1, response(429, b"Expected available in 42 seconds")) == 42
    assert wait(1, response(503, b"Expected available in 42 seconds")) == 1
    assert wait(1, response(429, b"Try again later")) == 1
    assert wait(1, HTTPStatusError(ListItems(), response(429, b"available in 9 seconds"))) == 9
    compiled = wait_until_rate_limit_is_reset(regex_search_pattern=re.compile(r"available in (\d+) seconds", re.IGNORECASE))
    assert compiled(1, response(429, b"Available in 42 seconds")) == 42


# Stops: when to give up.


def test_stops() -> None:
    assert not stop_after_attempt(2)(RetryState(attempt_number=1))
    assert stop_after_attempt(2)(RetryState(attempt_number=2))
    assert not stop_after_duration(60)(RetryState())
    assert stop_after_duration(timedelta(seconds=1))(RetryState(started=time.monotonic() - 2))
    assert isinstance(exponential().stop, stop_after_attempt)
    assert isinstance(exponential().stop_after_duration(5).stop, stop_after_duration)


def test_a_duration_stops_before_a_wait_that_would_pass_it() -> None:
    stop = stop_after_duration(10)
    assert stop.stops_before_waiting(RetryState(started=time.monotonic() - 5), 6)
    assert not stop.stops_before_waiting(RetryState(started=time.monotonic() - 5), 4)
    assert not stop_after_attempt(2).stops_before_waiting(RetryState(), 10**9)
