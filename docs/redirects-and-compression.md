# Redirects and compression

## Redirects

Redirects are not followed unless you say so: a 3xx response raises `HTTPStatusError` like any other non-2xx response, so a moved endpoint shows up as an error rather than a silent extra request. This [mock pool](testing.md) answers for an API whose product moved:

```python
from httpdantic.testing import MockPool


def moved(request: PreparedRequest) -> Response:
    if request.url.endswith("/products/old"):
        return Response(status_code=301, headers={"Location": "/products/1"})
    return Response(status_code=200, body=b'{"id": 1, "title": "Lamp", "price": 9.5}')


@get("/products/old")
class GetMovedProduct(BaseRequest[Response]):
    pass


with MockPool(moved) as mock_pool:
    mock_shop = DummyJSON(mock_pool)
    try:
        mock_shop.send(GetMovedProduct())
    except HTTPStatusError as error:
        print(error.response.status_code, error.response.headers["Location"])  # 301 /products/1
    arrived = mock_shop.send(GetMovedProduct(), follow_redirects=True)  # Response
    print(arrived.status_code, arrived.url)  # 200 https://dummyjson.com/products/1
```

Set `follow_redirects` at the level it applies to, like any other [setting](client.md#settings): the call, the request class, the client instance or the client class. `max_redirects` is set on the client only:

```python
@get("/image/{size}", follow_redirects=True)
class GetRedirectedImage(BaseRequest[bytes]):
    size: str


class Following(ApiClient[PoolT]):
    base_url = "https://dummyjson.com"
    follow_redirects = True
    max_redirects = 5
```

A redirect is followed the way browsers and httpx follow it:

- 301, 302, 303, 307 and 308 responses with a `Location` header are followed; the URL may be relative.
- A 302 or 303 becomes a GET without a body, unless the request was a HEAD, and so does a 301 answering a POST. A 307 or 308 sends the same method and body again.
- A redirect to another origin drops `Authorization`, `Proxy-Authorization`, `Cookie`, `Host` and every header the [auth](auth.md) added. The origin is the scheme, host and port; an upgrade from `http` on port 80 to `https` on port 443 of the same host counts as the same origin.
- A redirect to another origin that would resend a body, such as a 307 or 308, isn't followed: you get the redirect response, raised as an `HTTPStatusError` like any other non-2xx.
- More than `max_redirects` redirects in a row (20 by default) raises `TooManyRedirects`, and a `Location` that isn't a valid URL raises `RemoteProtocolError`.

Other headers go wherever the redirect leads, including credentials you set in `headers` yourself, such as an API key. Send those through an [auth](auth.md), such as `FunctionAuth`, so a cross-origin redirect drops them. A 307 or 308 also sends the same method and body on, so a POST is delivered wherever the same-origin redirect points: turn on `follow_redirects` only for endpoints whose redirects you expect. A [retry](timeouts-and-retries.md#what-a-retry-sends-again) of a redirected request sends the whole chain again.

The response you get is the last one, so its `url` and `request` are those of the final request. Each request in the chain writes its own [log line](errors.md#logging). Redirects happen inside an attempt: the auth flow and the [retry policy](timeouts-and-retries.md#retries) see only the final response, and a [streamed](streaming.md) response is the body at the end of the chain.

## Compression

Every request asks for a compressed response with an `Accept-Encoding` header, and a response body is decoded by its `Content-Encoding` before you see it, whether it is parsed, raised in an error or [streamed](streaming.md). `gzip` and `deflate` are always supported, `zstd` on Python 3.14 and later (unless Python was built without its `zstd` support), and `br` (Brotli) with the `brotli` extra:

```sh
pip install "httpdantic[brotli]"
```

```python
@get("/products/{id}")
class GetProductResponse(BaseRequest[Response]):
    id: int


with ConnectionPool() as pool:
    compressed = DummyJSON(pool).send(GetProductResponse(id=1))  # Response
    print(compressed.headers.get("Content-Encoding"), len(compressed.body))  # br, then the decoded size
```

To turn compression off, send your own header, at any level headers can be set: `headers={"Accept-Encoding": "identity"}`. A body in an encoding httpdantic can't decode is left as it arrived, with its `Content-Encoding` header, and a body that fails to decode, or ends before its compressed data does, raises `DecodingError`. Headers are always as received, so `Content-Length` is the size of the encoded body.
