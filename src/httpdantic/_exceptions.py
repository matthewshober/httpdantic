"""
The exceptions httpdantic raises while sending a request:

    HTTPError
    ├── RequestError: no usable response arrived
    │   ├── TransportError
    │   │   ├── TimeoutException: ConnectTimeout, ReadTimeout, WriteTimeout, PoolTimeout
    │   │   ├── NetworkError: ConnectError, ReadError, WriteError
    │   │   ├── ProtocolError: LocalProtocolError, RemoteProtocolError
    │   │   ├── ProxyError
    │   │   └── UnsupportedProtocol
    │   ├── DecodingError
    │   └── TooManyRedirects
    ├── HTTPStatusError: a non-2xx response, and an API's own error classes
    └── RetryLimitExceededError

Misusing a streaming response raises a `StreamError` instead: `StreamConsumed` or `StreamClosed`.
"""

from collections.abc import Collection, Generator, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, ClassVar, TypeAlias

import httpcore2

from ._models import PreparedRequest, Response, redacted_url

if TYPE_CHECKING:
    from ._request import BaseRequest


BODY_PREVIEW_LENGTH = 300


class HTTPError(Exception):
    """Base class of every exception httpdantic raises while sending a request."""


class RequestError(HTTPError):
    """
    No usable response arrived: the request failed in transit, the body couldn't be decoded, or the redirects ran out.
    `request` is the request as it was being sent, with its full URL, query string and any credentials in it.
    """

    def __init__(self, message: str, request: PreparedRequest) -> None:
        super().__init__(message)
        self.request = request

    def __reduce__(self) -> tuple[Any, ...]:
        """Pickles through `__init__`'s arguments, which differ from `args`, so the error can cross processes."""
        return type(self), (self.args[0], self.request), self.__dict__


class TransportError(RequestError):
    """The connection failed: it timed out, the network failed, or either side broke the HTTP protocol."""


class TimeoutException(TransportError):
    """A phase of the request took longer than its `Timeout` allows."""


class ConnectTimeout(TimeoutException):
    """Connecting to the server took longer than the `connect` timeout."""


class ReadTimeout(TimeoutException):
    """The server sent nothing for longer than the `read` timeout."""


class WriteTimeout(TimeoutException):
    """Sending part of the request took longer than the `write` timeout."""


class PoolTimeout(TimeoutException):
    """No connection in the pool became free in time."""


class NetworkError(TransportError):
    """The network failed while connecting, sending or receiving."""


class ConnectError(NetworkError):
    """The connection could not be opened, for example because the host name did not resolve or was refused."""


class ReadError(NetworkError):
    """The connection failed while receiving the response."""


class WriteError(NetworkError):
    """The connection failed while sending the request."""


class ProtocolError(TransportError):
    """One side broke the HTTP protocol."""


class LocalProtocolError(ProtocolError):
    """The request broke the HTTP protocol."""


class RemoteProtocolError(ProtocolError):
    """The server broke the HTTP protocol, for example by closing the connection without a response."""


class ProxyError(TransportError):
    """The proxy could not connect to the server."""


class UnsupportedProtocol(TransportError):
    """The URL's scheme is not `http` or `https`."""


class DecodingError(RequestError):
    """The response body could not be decoded by its `Content-Encoding`, such as a corrupt gzip body."""


class TooManyRedirects(RequestError):
    """A chain of redirects was longer than the client's `max_redirects`; `request` is the redirect not followed."""


TRANSPORT_ERRORS: dict[type[Exception], type[TransportError]] = {
    httpcore2.ConnectTimeout: ConnectTimeout,
    httpcore2.ReadTimeout: ReadTimeout,
    httpcore2.WriteTimeout: WriteTimeout,
    httpcore2.PoolTimeout: PoolTimeout,
    httpcore2.TimeoutException: TimeoutException,
    httpcore2.ConnectError: ConnectError,
    httpcore2.ReadError: ReadError,
    httpcore2.WriteError: WriteError,
    httpcore2.NetworkError: NetworkError,
    httpcore2.LocalProtocolError: LocalProtocolError,
    httpcore2.RemoteProtocolError: RemoteProtocolError,
    httpcore2.ProtocolError: ProtocolError,
    httpcore2.ProxyError: ProxyError,
    httpcore2.UnsupportedProtocol: UnsupportedProtocol,
}
"""httpcore2's exceptions and the httpdantic exceptions they become, subclasses before their bases."""


@contextmanager
def transport_errors(request: PreparedRequest) -> Generator[None, None, None]:
    """Raises httpcore2's exceptions as httpdantic's, chained to the original, while `request` is sent."""
    try:
        yield
    except Exception as error:
        for source, target in TRANSPORT_ERRORS.items():
            if isinstance(error, source):
                raise target(str(error) or type(error).__name__, request) from error
        raise


class HTTPStatusError(HTTPError):
    """
    Raised when the final response status is not 2xx. `response` is the raw response, its body read in full, and
    `request` is the request model. The message has the method, the URL without its userinfo, query and fragment, the
    status, and the start of the body, which is usually where an API says what went wrong, and which may hold data
    the API echoed back.

    Subclass it for an API's own errors and list them in a client's `errors`. A subclass matches a response through
    `matches`: by default, any status in `status_codes`, or any non-2xx status when `status_codes` is empty. Override
    `matches` to also look at headers or the body.
    """

    status_codes: ClassVar[Collection[int]] = ()

    @classmethod
    def matches(cls, response: Response) -> bool:
        """Whether this error describes the non-2xx `response`."""
        return not cls.status_codes or response.status_code in cls.status_codes

    def __init__(self, request: "BaseRequest[Any]", response: Response) -> None:
        method = request.__method__ if response.request is None else response.request.method
        message = f"{method} {redacted_url(response.url)} returned {response.status_code}"
        if preview := " ".join(response.body.decode(errors="replace").split()):
            if len(preview) > BODY_PREVIEW_LENGTH:
                preview = preview[:BODY_PREVIEW_LENGTH] + "..."
            message += f": {preview}"
        super().__init__(message)
        self.request = request
        self.response = response

    def __reduce__(self) -> tuple[Any, ...]:
        """Pickles through `__init__`'s arguments, which differ from `args`, so the error can cross processes."""
        return type(self), (self.request, self.response), self.__dict__


ErrorClasses: TypeAlias = Sequence[type[HTTPStatusError]]
"""Exception classes to try for a non-2xx response, in order: the first whose `matches` accepts it is raised."""


def error_class(response: Response, *levels: ErrorClasses) -> type[HTTPStatusError]:
    """The first class in `levels`, read in order, that matches `response`, else `HTTPStatusError`."""
    for level in levels:
        for candidate in level:
            if candidate.matches(response):
                return candidate
    return HTTPStatusError


class RetryLimitExceededError(HTTPError):
    """
    Raised when a retry condition still holds after its stop strategy says to give up. `result` is the last attempt's
    response or exception; an exception is also chained as `__cause__`.
    """

    def __init__(self, message: str, result: Response | Exception) -> None:
        super().__init__(message)
        self.result = result

    def __reduce__(self) -> tuple[Any, ...]:
        """Pickles through `__init__`'s arguments, which differ from `args`, so the error can cross processes."""
        return type(self), (self.args[0], self.result), self.__dict__


class StreamError(RuntimeError):
    """A streaming response's body was read in a way it can't be: a mistake in the calling code, not a failed request."""


class StreamConsumed(StreamError):
    """The body was iterated a second time. Call `read()` first to keep it and read it more than once."""


class StreamClosed(StreamError):
    """The body was read after the response was closed, such as after its `with` block exited."""
