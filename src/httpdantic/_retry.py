import logging
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Collection, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Self, TypeAlias

from typing_extensions import override

from ._exceptions import (
    ConnectError,
    ConnectTimeout,
    HTTPStatusError,
    NetworkError,
    PoolTimeout,
    ProxyError,
    RemoteProtocolError,
    RequestError,
    RetryLimitExceededError,
    TimeoutException,
    UnsupportedProtocol,
)
from ._models import Default, PreparedRequest, Response

logger = logging.getLogger("httpdantic")

RetryResult: TypeAlias = Response | Exception
"""What an attempt ended with: the final response, or the exception it raised."""


@dataclass
class RetryState:
    """
    Progress of one retry condition within one call: `attempt_number` counts the attempts that met the condition,
    starting at 1, and `started` is when it first held, on the `time.monotonic()` clock.
    """

    attempt_number: int = 1
    started: float = field(default_factory=time.monotonic)

    @property
    def elapsed(self) -> timedelta:
        """Time since the condition first held."""
        return timedelta(seconds=time.monotonic() - self.started)


class RetryStop(ABC):
    """Decides when to give up."""

    @abstractmethod
    def __call__(self, state: RetryState) -> bool:
        """Whether to give up after the attempt `state` counts, rather than retry."""

    def stops_before_waiting(self, state: RetryState, seconds: float) -> bool:
        """Whether to give up rather than wait `seconds` for the next attempt. Never, unless a subclass says so."""
        return False


class stop_after_attempt(RetryStop):
    """Gives up once `max_attempt_number` attempts have met the condition."""

    def __init__(self, max_attempt_number: int) -> None:
        self.max_attempt_number = max_attempt_number

    @override
    def __call__(self, state: RetryState) -> bool:
        return state.attempt_number >= self.max_attempt_number


class stop_after_duration(RetryStop):
    """
    Gives up once `max_duration` (a `timedelta` or seconds) has passed since the condition first held, or straight away
    when the wait before the next attempt would end after that.
    """

    def __init__(self, max_duration: timedelta | float) -> None:
        self.max_duration: timedelta = max_duration if isinstance(max_duration, timedelta) else timedelta(seconds=max_duration)

    @override
    def __call__(self, state: RetryState) -> bool:
        return state.elapsed >= self.max_duration

    @override
    def stops_before_waiting(self, state: RetryState, seconds: float) -> bool:
        return state.elapsed.total_seconds() + seconds >= self.max_duration.total_seconds()


class RetryWait(ABC):
    """
    How long to wait before the next attempt, with `stop` deciding when to give up. By default it gives up once three
    attempts have met its condition, so the request is retried twice; `stop_after_attempt` and `stop_after_duration`
    replace that.
    """

    stop: RetryStop = stop_after_attempt(3)

    @abstractmethod
    def __call__(self, attempt_number: int, result: RetryResult) -> float:
        """Seconds to wait after attempt `attempt_number`, which ended in `result`."""

    def stop_after_attempt(self, max_attempt_number: int) -> Self:
        """
        Gives up once `max_attempt_number` attempts have met the condition, the first included, and returns this wait.
        """
        self.stop = stop_after_attempt(max_attempt_number)
        return self

    def stop_after_duration(self, max_duration: timedelta | float) -> Self:
        """
        Gives up once `max_duration` (seconds, or a `timedelta`) has passed since the condition first held, or when
        the next wait would end after that, and returns this wait.
        """
        self.stop = stop_after_duration(max_duration)
        return self


class exponential(RetryWait):
    """
    Waits `multiplier * exp_base ** (attempt_number - 1)` seconds, kept between `min` and `max`: 1, 2, 4... seconds by
    default. `multiplier=0` retries without waiting, as tests do.
    """

    def __init__(self, *, multiplier: float = 1, max: float = float("inf"), exp_base: float = 2, min: float = 0) -> None:
        self.multiplier = multiplier
        self.max = max
        self.exp_base = exp_base
        self.min = min

    @override
    def __call__(self, attempt_number: int, result: RetryResult) -> float:
        try:
            seconds = self.multiplier * self.exp_base ** (attempt_number - 1)
        except OverflowError:
            return self.max
        return max(self.min, 0, min(seconds, self.max))


class wait_until_rate_limit_is_reset(RetryWait):
    """
    Waits as long as the response says to, kept between `floor_seconds` and `ceiling_seconds`. Reads, in order:

    - `Retry-After`: seconds or an HTTP date
    - `RateLimit-Reset`: seconds, or an epoch timestamp if longer than a week
    - `X-RateLimit-Reset` or `X-Rate-Limit-Reset`: an epoch timestamp
    - `X-RateLimit-Reset-At`: an HTTP date or ISO 8601 timestamp
    - for a 429, the first group of `regex_search_pattern` in the body, as seconds

    Waits `floor_seconds` when none of them gives an answer.
    """

    def __init__(
        self,
        *,
        floor_seconds: float = 1,
        ceiling_seconds: float = 3600,
        regex_search_pattern: str | re.Pattern[str] | None = None,
    ) -> None:
        self.floor = floor_seconds
        self.ceiling = ceiling_seconds
        self.regex_search_pattern = regex_search_pattern

    @override
    def __call__(self, attempt_number: int, result: RetryResult) -> float:
        response = _response_of(result)
        if response is None:
            return self.floor
        seconds = self._from_headers(response)
        if seconds is None and response.status_code == 429:
            seconds = self._from_body(response)
        return self.floor if seconds is None else max(self.floor, min(self.ceiling, seconds))

    def _from_headers(self, response: Response) -> float | None:
        headers = {name.lower(): value.strip() for name, value in response.headers.items()}
        if retry_after := headers.get("retry-after"):
            seconds = _float(retry_after) if retry_after.isdigit() else _seconds_until(_parse_date(retry_after))
            if seconds is not None:
                return seconds
        if (reset := _float(headers.get("ratelimit-reset"))) is not None:
            return reset if reset <= timedelta(weeks=1).total_seconds() else reset - time.time()
        for name in ("x-ratelimit-reset", "x-rate-limit-reset"):
            if (epoch := _float(headers.get(name))) is not None:
                return epoch - time.time()
        if reset_at := headers.get("x-ratelimit-reset-at"):
            return _seconds_until(_parse_date(reset_at))
        return None

    def _from_body(self, response: Response) -> float | None:
        if self.regex_search_pattern is None:
            return None
        text = response.body.decode(errors="replace")
        pattern = self.regex_search_pattern
        # A compiled pattern carries its own flags; `re.search` rejects flags alongside one.
        match = pattern.search(text) if isinstance(pattern, re.Pattern) else re.search(pattern, text, flags=re.IGNORECASE)
        return _float(match.group(1)) if match else None


class RetryCondition(ABC):
    """Decides whether an attempt's result calls for another attempt."""

    @abstractmethod
    def should_retry(self, result: RetryResult) -> str | None:
        """The reason to retry after `result`, or `None` not to."""


class retry_if(RetryCondition):
    """Retries when `condition` returns `True` or a non-empty reason."""

    def __init__(self, condition: Callable[[RetryResult], bool | str]) -> None:
        self.condition = condition

    @override
    def should_retry(self, result: RetryResult) -> str | None:
        return _reason(self.condition(result), "condition held")


class RetryResponseCondition(RetryCondition):
    """A condition on the response, including one carried by an `HTTPStatusError` from a fetch in an auth flow."""

    @override
    def should_retry(self, result: RetryResult) -> str | None:
        response = _response_of(result)
        return None if response is None else self.should_retry_response(response)

    @abstractmethod
    def should_retry_response(self, response: Response) -> str | None:
        """The reason to retry after `response`, or `None` not to."""


class retry_if_response(RetryResponseCondition):
    """Retries when `condition` returns `True` or a non-empty reason for the response."""

    def __init__(self, condition: Callable[[Response], bool | str]) -> None:
        self.condition = condition

    @override
    def should_retry_response(self, response: Response) -> str | None:
        return _reason(self.condition(response), "response condition held")


class retry_if_response_text(RetryResponseCondition):
    """Retries when the body equals `text`, or contains a match for it with `regex=True`."""

    def __init__(self, text: str, *, regex: bool = False, case: bool = True) -> None:
        self.text = text
        self.regex = regex
        self.case = case

    @override
    def should_retry_response(self, response: Response) -> str | None:
        body = response.body.decode(errors="replace")
        if self.regex:
            # The reason names the pattern, not the body, which can be large or sensitive and is logged on every retry.
            found = re.search(self.text, body, 0 if self.case else re.IGNORECASE) is not None
            return f"response text matches {self.text!r}" if found else None
        matched = body == self.text if self.case else body.lower() == self.text.lower()
        return f"response text is {self.text!r}" if matched else None


TRANSIENT_STATUS_CODES = (500, 502, 503, 504)
"""Server errors that usually clear up on their own: `retry_if_response_status_code(*TRANSIENT_STATUS_CODES)`."""


class retry_if_response_status_code(RetryResponseCondition):
    """Retries on any of the given status codes."""

    def __init__(self, status_code: int, /, *status_codes: int) -> None:
        self.status_codes: frozenset[int] = frozenset((status_code, *status_codes))

    @override
    def should_retry_response(self, response: Response) -> str | None:
        return f"response status code is {response.status_code}" if response.status_code in self.status_codes else None


TRANSIENT_EXCEPTIONS: tuple[type[Exception], ...] = (NetworkError, TimeoutException, RemoteProtocolError)
"""Connection failures and timeouts: `retry_if_exception_type(*TRANSIENT_EXCEPTIONS)`."""


class retry_if_exception_type(RetryCondition):
    """Retries on any of the given exception types."""

    def __init__(self, exception_type: type[Exception], /, *exception_types: type[Exception]) -> None:
        self.exception_types: tuple[type[Exception], ...] = (exception_type, *exception_types)

    @override
    def should_retry(self, result: RetryResult) -> str | None:
        if not isinstance(result, self.exception_types):
            return None
        # Only the type and status: an exception's message can hold a URL's credentials or a response body, and the
        # reason is logged on every retry.
        response = _response_of(result)
        return type(result).__name__ if response is None else f"{type(result).__name__} ({response.status_code})"


IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE", "PUT", "DELETE"})
"""Methods whose effect is the same however many times a request is sent, so a request may be sent again."""

UNSENT_EXCEPTIONS: tuple[type[Exception], ...] = (ConnectError, ConnectTimeout, PoolTimeout, ProxyError, UnsupportedProtocol)
"""Failures before the request reached the server, so any request may be sent again."""


class retry_if_safe_to_resend(RetryCondition):
    """
    Retries when `condition` holds and sending the attempt again can't repeat an effect: every request of the attempt
    that may have reached the server has one of `methods` (by default `IDEMPOTENT_METHODS`). A request that failed
    with one of `UNSENT_EXCEPTIONS` never reached it, and requests an auth flow fetches don't count. A redirected POST
    counts even when the failure came from the request it was redirected to, since retrying sends the POST again.

    Wrap conditions that a POST or PATCH could also meet, so one that timed out after the server got it isn't applied
    twice: `retry_if_safe_to_resend(retry_if_exception_type(*TRANSIENT_EXCEPTIONS))`.
    """

    def __init__(self, condition: RetryCondition, *, methods: Iterable[str] = IDEMPOTENT_METHODS) -> None:
        self.condition = condition
        self.methods: frozenset[str] = frozenset(method.upper() for method in methods)

    @override
    def should_retry(self, result: RetryResult) -> str | None:
        reason = self.condition.should_retry(result)
        if reason is None:
            return None
        reached = _REACHED.get()
        if reached is not None:
            # Set by the client: the methods of every request of the attempt that may have reached the server, redirects
            # included, since another attempt sends them all again.
            return reason if all(method in self.methods for method in reached) else None
        if isinstance(result, UNSENT_EXCEPTIONS):
            return reason
        request = _request_of(result)
        return reason if request is not None and request.method.upper() in self.methods else None


RetryPolicy: TypeAlias = Mapping[RetryCondition, RetryWait]
"""
Each condition to retry on, mapped to the wait that says how long to wait and when to stop. After each attempt the
conditions are tried in order and the first that holds decides; each counts its own attempts within one call. An
attempt no condition holds for is the call's outcome.
"""

RetrySetting: TypeAlias = RetryPolicy | None | Default
"""A retry policy, `None` for no retries, or `DEFAULT` to use the next level's."""


_REACHED: ContextVar[frozenset[str] | None] = ContextVar("_REACHED", default=None)
"""The methods of the requests of the attempt being judged that may have reached the server, while `Retrying` judges it."""


class Retrying:
    """Applies a retry policy to the attempts of one `send`."""

    def __init__(self, policy: RetryPolicy | None) -> None:
        self.policy = policy or {}
        self.states: dict[RetryCondition, RetryState] = {}

    def wait_after(self, result: RetryResult, reached: Collection[str] | None = None) -> float | None:
        """
        Seconds to wait before another attempt, or `None` to finish with `result`. Raises `RetryLimitExceededError` once
        the matching condition's stop strategy gives up. `reached` holds the methods of the attempt's requests that may
        have reached the server, for `retry_if_safe_to_resend`.
        """
        token = _REACHED.set(None if reached is None else frozenset(method.upper() for method in reached))
        try:
            return self._wait_after(result)
        finally:
            _REACHED.reset(token)

    def _wait_after(self, result: RetryResult) -> float | None:
        for condition, wait in self.policy.items():
            reason = condition.should_retry(result)
            if reason is None:
                continue
            state = self.states.setdefault(condition, RetryState())
            seconds = None if wait.stop(state) else wait(state.attempt_number, result)
            if seconds is None or wait.stop.stops_before_waiting(state, seconds):
                error = RetryLimitExceededError(f"Gave up after {state.attempt_number} attempt(s): {reason}", result)
                raise error from result if isinstance(result, Exception) else None
            state.attempt_number += 1
            logger.warning("Retrying in %.2f second(s): %s", seconds, reason)
            return seconds
        return None


def _response_of(result: RetryResult) -> Response | None:
    if isinstance(result, HTTPStatusError):
        return result.response
    return result if isinstance(result, Response) else None


def _request_of(result: RetryResult) -> PreparedRequest | None:
    """The request `result` answers, or `None` when it doesn't say."""
    if isinstance(result, RequestError):
        return result.request
    response = _response_of(result)
    return None if response is None else response.request


def _reason(verdict: bool | str, default: str) -> str | None:
    if verdict is True:
        return default
    return verdict or None


def _float(value: str | None) -> float | None:
    try:
        return None if value is None else float(value)
    except ValueError:
        return None


def _parse_date(value: str) -> datetime | None:
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _seconds_until(moment: datetime | None) -> float | None:
    return None if moment is None else (moment - datetime.now(UTC)).total_seconds()
