"""
Typed API clients from Pydantic models. The core API is here; auth, retries and concurrency helpers live in
`httpdantic.auth`, `httpdantic.retry` and `httpdantic.concurrent`.
"""

from importlib.metadata import version as _version

from httpcore2 import AsyncConnectionPool, ConnectionPool

from ._api_client import (
    ApiClient,
    AsyncBoundEndpoint,
    AsyncBoundPaginatedEndpoint,
    BoundEndpoint,
    BoundPaginatedEndpoint,
    Endpoint,
    PaginatedEndpoint,
    PoolT,
)
from ._exceptions import (
    ConnectError,
    ConnectTimeout,
    DecodingError,
    ErrorClasses,
    HTTPError,
    HTTPStatusError,
    LocalProtocolError,
    NetworkError,
    PoolTimeout,
    ProtocolError,
    ProxyError,
    ReadError,
    ReadTimeout,
    RemoteProtocolError,
    RequestError,
    StreamClosed,
    StreamConsumed,
    StreamError,
    TimeoutException,
    TooManyRedirects,
    TransportError,
    UnsupportedProtocol,
    WriteError,
    WriteTimeout,
)
from ._models import DEFAULT, Default, Headers, PreparedRequest, Response, Timeout, TimeoutSetting
from ._params import Body, Form, Header, Param, Path, Query
from ._public import publish as _publish
from ._request import BaseRequest, BodyEncoding, PaginatedRequest, delete, get, patch, post, put
from ._streaming import AsyncStreamingResponse, StreamingResponse

__version__ = _version("httpdantic")

__all__ = [
    "DEFAULT",
    "ApiClient",
    "AsyncConnectionPool",
    "BaseRequest",
    "PaginatedRequest",
    "PoolT",
    "Body",
    "BodyEncoding",
    "ConnectionPool",
    "Default",
    "Endpoint",
    "PaginatedEndpoint",
    "BoundEndpoint",
    "AsyncBoundEndpoint",
    "BoundPaginatedEndpoint",
    "AsyncBoundPaginatedEndpoint",
    "ErrorClasses",
    "Form",
    "HTTPStatusError",
    "HTTPError",
    "RequestError",
    "TransportError",
    "TimeoutException",
    "ConnectTimeout",
    "ReadTimeout",
    "WriteTimeout",
    "PoolTimeout",
    "NetworkError",
    "ConnectError",
    "ReadError",
    "WriteError",
    "ProtocolError",
    "LocalProtocolError",
    "RemoteProtocolError",
    "ProxyError",
    "UnsupportedProtocol",
    "DecodingError",
    "TooManyRedirects",
    "Headers",
    "Header",
    "Param",
    "Path",
    "Query",
    "PreparedRequest",
    "Response",
    "StreamingResponse",
    "AsyncStreamingResponse",
    "StreamError",
    "StreamConsumed",
    "StreamClosed",
    "Timeout",
    "TimeoutSetting",
    "delete",
    "get",
    "patch",
    "post",
    "put",
]

_publish(__name__, __all__, globals())
