from datetime import timedelta
from typing import assert_type

from httpdantic import ApiClient, BaseRequest, ConnectionPool, Response, get
from httpdantic.retry import (
    TRANSIENT_EXCEPTIONS,
    TRANSIENT_STATUS_CODES,
    RetryPolicy,
    RetryResult,
    exponential,
    retry_if,
    retry_if_exception_type,
    retry_if_response,
    retry_if_response_status_code,
    retry_if_safe_to_resend,
    wait_until_rate_limit_is_reset,
)

POLICY: RetryPolicy = {
    retry_if_response_status_code(*TRANSIENT_STATUS_CODES): exponential(multiplier=0.5, max=30).stop_after_attempt(5),
    retry_if_response_status_code(429): wait_until_rate_limit_is_reset().stop_after_duration(timedelta(minutes=5)),
    retry_if_exception_type(*TRANSIENT_EXCEPTIONS): exponential().stop_after_duration(60),
}


@get("/zen", retry=POLICY)
class GetZen(BaseRequest[str]):
    pass


@get("/octocat", retry=None)
class GetOctocat(BaseRequest[str]):
    pass


class GitHub(ApiClient[ConnectionPool]):
    retry = POLICY


def stop_methods_keep_the_wait_type() -> None:
    assert_type(exponential().stop_after_attempt(3), exponential)
    assert_type(wait_until_rate_limit_is_reset().stop_after_duration(5), wait_until_rate_limit_is_reset)


def retry_is_set_at_every_level(pool: ConnectionPool) -> None:
    client = ApiClient(pool, retry=POLICY)
    ApiClient(pool, retry=None)
    assert_type(client.send(GetZen(), retry=None), str)
    assert_type(client.send(GetZen(), retry=POLICY), str)


def retry_rejects_non_policies(pool: ConnectionPool) -> None:
    ApiClient(pool, retry=exponential())  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    ApiClient(pool, retry={retry_if_response_status_code(*TRANSIENT_STATUS_CODES): 5})  # type: ignore[dict-item]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]

    @get("/x", retry=exponential())  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    class BadRetry(BaseRequest): ...


def conditions_require_what_they_match() -> None:
    retry_if_response_status_code(429)
    retry_if_response_status_code(*TRANSIENT_STATUS_CODES, 429)
    retry_if_exception_type(TimeoutError, ConnectionError)
    retry_if_response_status_code()  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]  # ty: ignore[missing-argument]
    retry_if_exception_type()  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]  # ty: ignore[missing-argument]


def conditions_take_results() -> None:
    def is_value_error(result: RetryResult) -> bool:
        return isinstance(result, ValueError)

    def is_conflict(response: Response) -> str | bool:
        return "conflict" if response.status_code == 409 else False

    retry_if(is_value_error)
    retry_if_response(is_conflict)
    retry_if_response(lambda response: response.status_code == 409)
    retry_if_response(lambda response: response.status_code)  # type: ignore[arg-type, return-value]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    retry_if_exception_type(int)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


retry_if_safe_to_resend(retry_if_exception_type(*TRANSIENT_EXCEPTIONS))
retry_if_safe_to_resend(retry_if_response_status_code(503), methods={"GET", "POST"})
retry_if_safe_to_resend(ValueError)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
