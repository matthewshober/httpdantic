# Coming from httpx

httpdantic sends requests over [httpcore2](https://github.com/pydantic/httpx2/tree/main/src/httpcore2), the transport under [httpx2](https://github.com/pydantic/httpx2), Pydantic's continuation of httpx, so connections, pooling, TLS and HTTP/2 work the same way, though a few defaults differ, as listed below. What changes is how you describe a request: instead of calling `client.get(url, params=...)` and parsing the response, you declare each endpoint once as a request model and call it as a typed method. This page maps httpx's concepts to httpdantic's and lists what httpdantic doesn't do yet. httpx2 has the same API as httpx, so the page applies to it too.

With httpx:

```py
with httpx.Client(base_url="https://dummyjson.com", timeout=10) as client:
    response = client.get("/products", params={"limit": 5})
    response.raise_for_status()
    page = ProductPage.model_validate(response.json())
```

With httpdantic, once `ListProducts` and the `DummyJSON` client from the [README](../README.md) exist:

```python
with ConnectionPool() as pool:
    listed = DummyJSON(pool, timeout=10).list_products(limit=5)  # ProductPage
```

## Clients and requests

| httpx | httpdantic |
|---|---|
| `httpx.Client()` and `httpx.AsyncClient()` | One `ApiClient` subclass, created over a `ConnectionPool` or an `AsyncConnectionPool` |
| `client.get("/products/1")` | A request model with `@get("/products/{id}")`, called as `shop.get_product(id=1)` or `shop.send(GetProduct(id=1))` |
| `params=`, `json=`, `data=` and `headers=` on each call | Fields on the request model, placed by the URL template and the method, or by `Query()`, `Body()`, `Form()` and `Header()` ([Parameters](parameters.md)) |
| `base_url=`, `headers=`, `auth=`, `timeout=` and `follow_redirects=` on the client | The same settings on the client class or instance, overridable per request class (on the route decorator) and per call |
| `response.json()`, then validating the result | The request's response type, validated by Pydantic; a request without one returns the raw `Response` |
| `response.raise_for_status()` | Automatic: a non-2xx response raises `HTTPStatusError`, or the first of your error classes that matches ([Errors](errors.md)) |

## Responses

A `Response` holds `status_code`, `headers`, `body` (the bytes, decoded like httpx's `content`), `url` and the `request` it answers. `headers` look up names case-insensitively, and a repeated header is joined with `", "`. There is no `.text` or `.json()`: give the request a response type instead, or decode `body` yourself.

For a body too large to hold in memory, `shop.get_product.stream(id=1)` or `shop.stream(GetProduct(id=1))` replaces `client.stream("GET", url)`. It gives a `StreamingResponse` with httpx's `iter_bytes()`, `iter_lines()`, `read()` and `close()` (`aiter_bytes()`, `aiter_lines()`, `aread()` and `aclose()` on an async client), and `save()` to write the body to a file. There is no `iter_text()`, and no `iter_raw()` for the body before decoding, and a non-2xx response raises before the block runs ([Streaming](streaming.md)).

## Configuration

| httpx | httpdantic |
|---|---|
| `httpx.Timeout(10, connect=5)` | `Timeout(10, connect=5)`, with the same four phases and the same 5 second default ([Timeouts](timeouts-and-retries.md)) |
| `httpx.Limits(max_connections=..., max_keepalive_connections=..., keepalive_expiry=...)` | The same arguments on `ConnectionPool(...)` |
| `verify=` and `cert=` | `ConnectionPool(ssl_context=...)` with an `ssl.SSLContext` |
| `proxy=` | `ConnectionPool(proxy=httpcore2.Proxy(...))` |
| `http2=True` | `ConnectionPool(http2=True)`, with `httpcore2[http2]` installed |
| `follow_redirects=True` and `max_redirects=` | The same, with redirects off by default as in httpx, and `follow_redirects` also settable per request class and per call ([Redirects](redirects-and-compression.md)) |
| `response.history` | Not kept: the response is the last one in the chain, and each request in it is [logged](errors.md#logging) |
| `Accept-Encoding` sent and `gzip`, `deflate`, `br` and `zstd` bodies decoded | The same, with `br` from the `brotli` extra and `zstd` from the standard library on Python 3.14+. A body with an encoding httpdantic doesn't know is left as it arrived, where httpx skips that encoding and decodes the rest ([Compression](redirects-and-compression.md#compression)) |
| `httpx.HTTPTransport(retries=3)`, which retries failed connections | `ConnectionPool(retries=3)`, or a retry policy that also covers status codes, timeouts and rate limits ([Retries](timeouts-and-retries.md#retries)) |

## Auth

httpdantic's `Auth.flow` is the same kind of generator as httpx's `auth_flow`: it yields requests and receives their responses. One flow serves both sync and async clients, so there are no separate sync and async variants, and a flow can `fetch` a typed request, such as a login, and get its parsed response back. `BasicAuth` matches httpx's, `BearerAuth` sets a fixed token, and `RefreshingTokenAuth` fetches and renews one ([Auth](auth.md)).

## Exceptions

The [exception tree](errors.md#the-exception-tree) uses httpx's names, from `HTTPError` and `RequestError` down to `ReadTimeout` and `TooManyRedirects`. They are httpdantic's own classes, so catch them from `httpdantic`, not `httpx`: an `except httpx.HTTPError` never matches. The differences:

- `HTTPStatusError` is raised automatically, and its `request` is the request model rather than the request sent.
- `RetryLimitExceededError`, from `httpdantic.retry`, is raised when a [retry policy](timeouts-and-retries.md#retries) gives up.
- Reading a streaming response's body twice, or after closing it, raises `StreamConsumed` or `StreamClosed`, which are `StreamError`s as in httpx, not `HTTPError`s.

## Testing and hooks

`httpx.MockTransport(handler)` becomes `MockPool(handler)` or `AsyncMockPool(handler)` from `httpdantic.testing` ([Testing](testing.md)). The handler receives a `PreparedRequest` and returns a `Response`.

There are no `event_hooks`. Every request logs one line on the `httpdantic` logger ([Logging](errors.md#logging)), and an `Auth` flow can change each request and see each response.

## Not supported yet

- **File uploads**: there are no multipart bodies.
- **Cookies**: there is no cookie jar. `Set-Cookie` headers are in `response.headers`.
- **Environment configuration**: `HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY` and `.netrc` are ignored. TLS is the exception: httpcore2's default context trusts the operating system's certificates, or the file or directory named by `SSL_CERT_FILE` or `SSL_CERT_DIR` when set, as httpx2's does. Pass your own `ssl_context` to control it.
- **URL and query objects**: URLs are strings, and there is no `httpx.URL` or `httpx.QueryParams`.

By design, there is no module-level `httpx.get(...)`: every request is a request model sent by a client.
