# Streaming

Calling an endpoint reads the whole response before returning it. To handle a large download, or a body you want to process as it arrives, stream it instead. Every endpoint has `.stream(...)`, with the same parameters, which gives a `StreamingResponse` inside a `with` block:

```python
@get("/image/{size}")
class GetImage(BaseRequest[bytes]):
    size: str
    text: str | None = None


class Images(ApiClient[PoolT]):
    base_url = "https://dummyjson.com"

    get_image = Endpoint(GetImage)


with ConnectionPool() as pool:
    images = Images(pool)
    thumbnail = images.get_image(size="150")  # bytes

    with images.get_image.stream(size="2000x1000", text="poster") as response:
        length = response.content_length  # int | None
        response.save("poster.png")
```

`client.stream(request)` does the same for a request model, and takes the same `base_url`, `headers`, `auth`, `retry`, `timeout`, `follow_redirects` and `errors` overrides as `send`. It works for any request: the response type only matters when you call the endpoint.

## Reading the body

A `StreamingResponse` has the `status_code`, `headers`, `url` and `request` of a `Response`, and `content_length` from the `Content-Length` header, which for a [compressed](redirects-and-compression.md#compression) body is its encoded size. The body you read is decoded. Read it once, in any of these ways:

- `iter_bytes()` yields the body as it arrives, or in pieces of `chunk_size` bytes.
- `iter_lines()` decodes it with the charset from `Content-Type` (UTF-8 by default) and yields each line without its line break.
- `save(path)` writes it to a file, and `save(file)` to a file you opened in binary mode. A path is written through a temporary file beside it and only replaced once the whole body has arrived, so a download that fails partway leaves any existing file untouched, and a file it replaces keeps its permissions. An open file gets each piece as it arrives, so a failure leaves a partial body in it.
- `read()` returns the whole body and keeps it, so you can read it again, in any of these ways, even after the connection is released.

```python
with ConnectionPool() as pool:
    images = Images(pool)
    with images.get_image.stream(size="2000x1000") as response, open("poster.png", "wb") as file:
        for chunk in response.iter_bytes(chunk_size=65_536):
            file.write(chunk)
```

The response owns its connection until the `with` block exits, which releases it whether or not you read the body; `close()` releases it sooner. To stop early, leave the loop: the rest of the body is never downloaded.

Iterating the body a second time raises `StreamConsumed`, and reading it after the connection is released raises `StreamClosed`, unless `read()` kept it; `is_closed` says whether it has been released. Both are `StreamError`s, which are mistakes in the calling code, not failed requests, so they are not `HTTPError`s.

On an async client, use `async with`, and read with `async for` over `aiter_bytes()` or `aiter_lines()`, or with `await response.save(...)` or `await response.aread()`, which keeps the body as `read()` does. `save` writes with ordinary blocking file writes, which pause the event loop while each piece is written. The `StreamingResponse` and `AsyncStreamingResponse` docstrings give each method's exact rules.

```python
async def download() -> None:
    async with AsyncConnectionPool() as pool:
        images = Images(pool)
        async with images.get_image.stream(size="2000x1000") as response:
            await response.save("poster.png")
```

## Errors, auth and retries

Failures come at two points.

- **Entering the block.** The request is sent, with its auth flow and retries, and anything a call would raise is raised here, before the block runs. A non-2xx response raises with its body read in full, so your [error classes](errors.md) can match on it.
- **Reading the body.** Once the block runs, nothing is retried. A failure raises from the loop or call that reads: a `TransportError` such as `ReadTimeout`, `ReadError` or `RemoteProtocolError` when the connection closes early, or a `DecodingError` for a compressed body that is corrupt or cut short.

Only a 2xx response to your own request, with its method and URL (its query aside, which auth may add to), is streamed. An error response, and any request an auth flow fetches or sends to another URL, such as a token or challenge request, is read into memory whole, so a server that sends a huge error body costs that much memory.

A [retry policy](timeouts-and-retries.md#retries) sees a successful response's status and headers, but not its body, so don't retry a streamed request on a condition about the body: it never matches.

The read timeout applies to each wait for more of the body, not to the whole download, so a slow but steady download doesn't time out. The [log line](errors.md#logging) for the request is written when its headers arrive.

A [mock pool](testing.md) streams the body its handler returns as a single chunk.
