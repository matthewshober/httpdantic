# Auth

Set `auth` on a client, like its other [settings](client.md#settings), and every request it sends carries the credentials. The examples use the `DummyJSON` client from the [README](../README.md):

```python
import os

from httpdantic import PreparedRequest
from httpdantic.auth import Auth, AuthFlow, BasicAuth, BearerAuth, FunctionAuth, RefreshingTokenAuth, Token, TokenFlow, fetch

with ConnectionPool() as pool:
    shop = DummyJSON(pool, auth=BearerAuth(os.environ.get("DUMMYJSON_TOKEN", "token")))
```

- `BearerAuth(token)` sends `Authorization: Bearer <token>`.
- `BasicAuth(username, password)` sends HTTP Basic credentials.
- `FunctionAuth(function)` calls your function with each request and sends the request it returns, for anything else that doesn't change between requests, such as an API key header.

```python
basic = BasicAuth("emilys", "emilyspass")
api_key = FunctionAuth(lambda request: request.with_header("X-Api-Key", "secret"))
```

Auth can be set on the client class, a client, a route decorator or a `send` call, and the most specific wins. `auth=None` turns auth off there, for a public endpoint of an API that otherwise needs it:

```python
@get("/products/category-list", auth=None)
class ListPublicCategories(BaseRequest[list[str]]):
    pass
```

`auth=None` only turns off auth flows: a credential you put in `headers` yourself is still sent. Prefer an auth to `headers` for credentials: a [redirect](redirects-and-compression.md#redirects) to another origin drops `Authorization`, `Cookie` and every header the auth added, but keeps other headers you set yourself, such as an API key in `headers`.

## Tokens your client fetches

For a token the client gets from the API itself, subclass `RefreshingTokenAuth` and implement `fetch_token`. It runs on first use, 30 seconds (`leeway`) before the token expires, and after a response that `needs_new_token`, a 401 unless you say otherwise; the request is then sent once more with the new token. `fetch` sends a request model from inside it and returns the typed response. `LogIn`, `RefreshTokens` and `Tokens` come from [Parameters](parameters.md#forms), and `TokenExpiredError`, `HTTPStatusError`, `Response` and `override` from [Errors](errors.md#your-apis-errors):

```python
class DummyJSONAuth(RefreshingTokenAuth):
    def __init__(self, username: str, password: str) -> None:
        self.username = username
        self.password = password

    @override
    def needs_new_token(self, response: Response) -> bool:
        return TokenExpiredError.matches(response)

    @override
    def fetch_token(self, previous: Token | None) -> TokenFlow:
        log_in = LogIn(username=self.username, password=self.password)
        if previous is None or previous.refresh_token is None:
            tokens = yield from fetch(log_in)
        else:
            try:
                tokens = yield from fetch(RefreshTokens(refresh_token=previous.refresh_token))
            except HTTPStatusError as error:  # A rejected refresh token: log in again.
                if error.response.status_code != 403:
                    raise
                tokens = yield from fetch(log_in)
        return Token(tokens.access_token, expires_in=30 * 60, refresh_token=tokens.refresh_token)


with ConnectionPool() as pool:
    account = DummyJSON(pool, auth=DummyJSONAuth("emilys", "emilyspass"))
    first_call = account.get_product(id=1)  # Product
    second_call = account.get_product(id=2)  # Product
```

The first call logs in and the second reuses the token. One auth instance serves every request of its client, sync or async.

- A request `fetch` sends is prepared with the client's `base_url` and headers and the fetched request class's own settings, but not the client's default auth, which would need the token being fetched. Give its route an `auth` if the token endpoint needs credentials of its own.
- A non-2xx response to a `fetch` raises the client's [error class](errors.md#your-apis-errors) for it inside `fetch_token`, where you can catch it, as above. A request that gets no response at all, such as one that times out, ends the flow: its `RequestError` is raised from the call, or retried if your [retry policy](timeouts-and-retries.md#retries) says so.
- A rejected request is sent again once. If the new token is rejected too, that response is the call's, and raises its error class. The request isn't sent again if the rejection came from a [redirect](redirects-and-compression.md#redirects) that no longer carried the token, or if it was redirected and its method isn't idempotent.
- Concurrent requests that find the token missing or expiring may each fetch one, and the last one fetched is kept. After a rejection, a request fetches a new token only if no other request has already replaced the one it sent.

## Custom auth

For anything else, subclass `Auth`. Its `flow` is a generator that yields requests and receives their responses, so one auth works with both sync and async pools, and it can `fetch` too. This one answers a server's challenge:

```python
class ChallengeAuth(Auth):
    def __init__(self, secret: str) -> None:
        self.secret = secret

    @override
    def flow(self, request: PreparedRequest) -> AuthFlow:
        response = yield request
        if response.status_code == 401 and (nonce := response.headers.get("X-Nonce")):
            yield request.with_header("X-Nonce-Reply", f"{nonce}:{self.secret}")
```

`request` arrives prepared and without credentials, and the last response the flow receives is the call's. The flow runs again on every [retry](timeouts-and-retries.md#what-a-retry-sends-again) attempt. A request the flow builds itself, to a different URL than the request it is for, is read in full rather than [streamed](streaming.md). `Auth.flow`'s docstring describes everything a flow can yield and receive.

A flow must never hold a lock across a `yield`: on an async client, the event loop runs other requests' flows while one waits for its response, so a lock held there deadlocks them.
