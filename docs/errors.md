# Responses and errors

A call returns the response validated into its request's response type, or raises. These are the exceptions to expect, and what each one means for the caller:

```python
from pydantic import ValidationError

from httpdantic import HTTPStatusError, RequestError

with ConnectionPool() as pool:
    shop = DummyJSON(pool)
    try:
        found = shop.get_product(id=1)  # Product
    except HTTPStatusError as error:
        print("the API refused:", error.response.status_code)
    except RequestError as error:
        print("no usable response:", type(error).__name__)
    except ValidationError as error:
        print(f"{error.title} rejected the data: {error.error_count()} error(s)")
```

| Exception | Raised when | What the caller can do |
|---|---|---|
| `HTTPStatusError`, or [your API's error class](#your-apis-errors) | The final response isn't 2xx. `response` is the whole response and `request` the request model. | Act on the status, or on your error class; read `response.body` for the API's explanation. |
| `RequestError` | There is no usable response: the request timed out or the connection failed, the body couldn't be decoded, or the redirects ran out. `request` is the request that was being sent. | Try again later, or let a [retry policy](timeouts-and-retries.md#retries) do it when resending is safe. |
| `RetryLimitExceededError`, from `httpdantic.retry` | A retry policy gave up. `result` is the last response or exception. | Report the failure: retrying has already happened. |
| Pydantic's `ValidationError` | Your input: an endpoint's arguments don't fit the request model, raised before anything is sent. Or the API's output: a 2xx body doesn't fit the response type. `title` names the model that rejected it. | Fix the arguments, or loosen the response model. |

A request that can't be encoded raises `TypeError` or `ValueError` when it is prepared or sent, such as one with a dict in a query field or `None` in a path field (see [Parameters](parameters.md#values)). Like a `ValidationError` for your input, that is a mistake in the calling code, not a failed request.

## Response types

The response type is the type argument of `BaseRequest`, and decides what a successful call returns:

| Request class | Returns |
|---|---|
| `BaseRequest`, or `BaseRequest[Response]` | The raw `Response`, with `status_code`, `headers`, `body`, `url` and `request` |
| `BaseRequest[bytes]` | The body |
| `BaseRequest[str]` | The body decoded as UTF-8 text, as it is: a JSON string keeps its quotes |
| `BaseRequest[None]` | `None`, for an empty body (such as a 204) or JSON `null` |
| `BaseRequest[Product]`, `BaseRequest[list[Product]]` or any type Pydantic validates | The JSON body validated into that type. An empty body is `None` for an optional type and a `ValidationError` otherwise |

A non-2xx status raises before the body is parsed, whatever the type. Bodies are [decoded](redirects-and-compression.md#compression) first when compressed.

## Your API's errors

Give an API its own errors by subclassing `HTTPStatusError`, so callers catch them in the API's terms. A class matches by `status_codes` or, when one status means several things, by overriding `matches` to read headers or the body. DummyJSON answers 401 both for a missing and for an expired token:

```python
from typing_extensions import override

from httpdantic import Response


class DummyJSONError(HTTPStatusError): ...  # no status_codes: any non-2xx


class NotFoundError(DummyJSONError):
    status_codes = {404}


class TokenExpiredError(DummyJSONError):
    @classmethod
    @override
    def matches(cls, response: Response) -> bool:
        return response.status_code == 401 and b"Invalid/Expired Token" in response.body


class StrictDummyJSON(DummyJSON[PoolT]):
    errors = [NotFoundError, TokenExpiredError, DummyJSONError]


with ConnectionPool() as pool:
    try:
        StrictDummyJSON(pool).get_product(id=0)
    except NotFoundError as error:
        print(error)  # GET https://dummyjson.com/products/0 returned 404: {"message":"Product with id '0' not found"}
```

The client tries its `errors` in order and raises the first that matches, else `HTTPStatusError`. A request class (`@get(..., errors=[...])`) or a `send` call can add errors that are tried first.

## The exception tree

Every failure of a request is an `HTTPError`, with the names httpx uses. Each class's docstring says when it is raised:

```text
HTTPError
├── HTTPStatusError, and your API's error classes
├── RequestError
│   ├── TransportError
│   │   ├── TimeoutException: ConnectTimeout, ReadTimeout, WriteTimeout, PoolTimeout
│   │   ├── NetworkError: ConnectError, ReadError, WriteError
│   │   ├── ProtocolError: LocalProtocolError, RemoteProtocolError
│   │   ├── ProxyError
│   │   └── UnsupportedProtocol
│   ├── DecodingError
│   └── TooManyRedirects
└── RetryLimitExceededError
```

Mistakes in the calling code are not `HTTPError`s: Pydantic's `ValidationError` for your input, the `TypeError` or `ValueError` of a request that can't be encoded, and the `StreamError`s that reading a [streamed](streaming.md) body twice or after closing it raises.

## Logging

Each request logs one line at INFO on the `httpdantic` logger, named after its request class: `GetProduct: GET https://dummyjson.com/products/1 -> 200 (84 ms)`. Retries log a WARNING with their reason, which names an exception by its type and, for an `HTTPStatusError`, its status. Bodies are never logged.

URLs in those log lines and in exception messages leave out any username, password, query string and fragment, which can hold credentials such as API keys. That protection covers only what httpdantic writes. A `RequestError`'s `request.url` is the full URL, `response.body` is whatever the API sent, and an `HTTPStatusError`'s message quotes the start of the body, which may echo data you sent. Check what they can contain before you log them.
