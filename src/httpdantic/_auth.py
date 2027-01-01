import base64
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Generator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeAlias

from typing_extensions import TypeAliasType

from ._models import Default, PreparedRequest, Response
from ._retry import IDEMPOTENT_METHODS

if TYPE_CHECKING:
    from ._request import BaseRequest

# `BaseRequest` is quoted, since `_request` imports this module, and the alias is a `TypeAliasType` so that runtime
# introspection (`typing.get_type_hints`) of a `flow` annotated with it never has to resolve that name.
AuthFlow = TypeAliasType("AuthFlow", Generator["PreparedRequest | BaseRequest[Any]", Response, None])
"""
What `Auth.flow` yields and receives. A yielded `BaseRequest` is prepared with the client's `base_url` and headers and
its own route-level auth, but never the client's default auth, so a flow can fetch a token without recursing. Use
`fetch` to send one and get its validated response back.
"""


class Auth:
    """
    Adds credentials to requests. `flow` yields requests for the client to send and receives each one's response; the
    last request it yields is the caller's, and that response is what the caller gets. Because the client does all the
    I/O, one `Auth` serves both sync and async connection pools, and a flow can fetch a token (`token = yield from
    fetch(GetToken(...))`) or retry after a 401 without calling back into the client.

    The base class sends the request unchanged. A flow that caches credentials across requests must not hold a lock
    across a `yield`: in an async client that blocks the event loop, and the request that would release it never runs.
    `RefreshingTokenAuth` handles the common case of a token that is fetched, reused and renewed.
    """

    def flow(self, request: PreparedRequest) -> AuthFlow:
        """
        Sends `request` with credentials added: a generator that yields requests and receives each one's response.

        `request` is the prepared request, without credentials. A flow yields `PreparedRequest`s, such as
        `request.with_header(...)`, and gets each response back from the `yield`; the last response it receives is
        the caller's. It may also yield a request model, usually through `yield from fetch(...)`, which sends it with
        that request class's own route auth and returns the validated response. The flow never sees the client, so
        one `Auth` serves sync and async clients.

        The client runs the flow again on every retry attempt. An exception the flow raises ends the exchange and is
        raised from `send`, where a retry policy sees it as the attempt's result. Transport failures are raised from
        `send` without reaching the flow; only a fetched request's status errors are raised inside it, by `fetch`.
        """
        yield request


class FunctionAuth(Auth):
    """Auth from a function that returns the request with credentials added."""

    def __init__(self, func: Callable[[PreparedRequest], PreparedRequest]) -> None:
        self.func = func

    def flow(self, request: PreparedRequest) -> AuthFlow:
        yield self.func(request)


class BearerAuth(Auth):
    """Sends a fixed token in the `Authorization: Bearer` header."""

    def __init__(self, token: str) -> None:
        self.token = token

    def flow(self, request: PreparedRequest) -> AuthFlow:
        yield request.with_header("Authorization", f"Bearer {self.token}")


class BasicAuth(Auth):
    """Sends a username and password in the `Authorization: Basic` header."""

    def __init__(self, username: str, password: str) -> None:
        self._header = "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()

    def flow(self, request: PreparedRequest) -> AuthFlow:
        yield request.with_header("Authorization", self._header)


@dataclass(frozen=True, init=False)
class Token:
    """
    An access token, with when it expires (`expires_in` seconds from now, if the API says) and any refresh token that
    renews it.
    """

    value: str
    expires_at: float | None
    """When the token expires, on the `time.monotonic()` clock; `None` if unknown."""
    refresh_token: str | None

    def __init__(self, value: str, *, expires_in: float | None = None, refresh_token: str | None = None) -> None:
        object.__setattr__(self, "value", value)
        object.__setattr__(self, "expires_at", None if expires_in is None else time.monotonic() + expires_in)
        object.__setattr__(self, "refresh_token", refresh_token)

    def expires_within(self, seconds: float) -> bool:
        """Whether the token expires within `seconds` from now; `False` when the API gave no expiry."""
        return self.expires_at is not None and time.monotonic() + seconds >= self.expires_at


TokenFlow = TypeAliasType("TokenFlow", Generator["PreparedRequest | BaseRequest[Any]", Response, Token])
"""What `RefreshingTokenAuth.fetch_token` returns: a flow, like `AuthFlow`, whose return value is the new `Token`."""


class RefreshingTokenAuth(Auth, ABC):
    """
    Bearer auth with a token the client fetches itself. Subclasses implement `fetch_token`, usually with `fetch`:

        def fetch_token(self, previous: Token | None) -> TokenFlow:
            tokens = yield from fetch(GetToken(client_id=..., client_secret=...))
            return Token(tokens.access_token, expires_in=tokens.expires_in)

    A token is fetched on first use, and again `leeway` seconds before it expires. After a response that
    `needs_new_token` (by default a 401), the request is sent once more with a new token, and the second response is
    the caller's even if it is rejected too. It is not sent again if the rejected response came from a redirect that
    no longer carried the token, or if the request was redirected and its method isn't idempotent.

    One instance serves every request of a client, sync or async, and keeps the token on `token`. Concurrent requests
    that find the token missing or expiring may each fetch one, and the last one fetched is kept; after a rejection,
    a request fetches a new token only if no other request has already replaced the one it sent.
    """

    token: Token | None = None
    leeway: float = 30.0
    """Seconds before a token's expiry at which a new one is fetched."""

    @abstractmethod
    def fetch_token(self, previous: Token | None) -> TokenFlow:
        """
        Fetches a new token: a flow, like `Auth.flow`, that yields the requests to send, usually through `fetch`, and
        returns the `Token`. `previous` is the token being replaced, for its `refresh_token`, or `None` on first use.
        An `HTTPStatusError` that `fetch` raises here can be caught, for example to log in again when a refresh token
        is rejected; uncaught, it is raised from the call that needed the token.
        """

    def authorize(self, request: PreparedRequest, token: Token) -> PreparedRequest:
        """`request` with `token` added, by default as an `Authorization: Bearer` header."""
        return request.with_header("Authorization", f"Bearer {token.value}")

    def needs_new_token(self, response: Response) -> bool:
        """Whether `response` rejected the token, so the request is sent again with a new one."""
        return response.status_code == 401

    def flow(self, request: PreparedRequest) -> AuthFlow:
        token = self.token
        if token is None or token.expires_within(self.leeway):
            token = self.token = yield from self.fetch_token(token)
        sent = self.authorize(request, token)
        response = yield sent
        if self.needs_new_token(response) and _may_resend(request, sent, response):
            current = self.token
            if current is None or current is token:
                current = self.token = yield from self.fetch_token(token)
            yield self.authorize(request, current)


def _may_resend(request: PreparedRequest, sent: PreparedRequest, response: Response) -> bool:
    """
    Whether a new token could fix `response` to `sent` (`request` authorized), so `sent` is worth resending. Not if the
    request that got `response` no longer carried the token, as after a redirect to another origin, and not if `sent`
    was redirected and isn't safe to send again, since resending it repeats the whole chain.
    """
    final = response.request
    if final is None:
        return True
    credentials = set(sent.headers) - set(request.headers)
    carried = credentials <= set(final.headers) if credentials else final.url == sent.url
    # The client answers a request with the very object it sent unless a redirect built another, so a chain that came
    # back to the URL it started from still counts as redirected. A copy made for any other reason only errs toward
    # not resending.
    redirected = final is not sent
    return carried and (not redirected or sent.method.upper() in IDEMPOTENT_METHODS)


AuthSetting: TypeAlias = Auth | None | Default
"""An `Auth`, `None` for no credentials, or `DEFAULT` to use the next level's setting."""
