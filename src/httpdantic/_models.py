from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from enum import Enum
from typing import Final, TypeAlias, cast
from urllib.parse import urlsplit


def redacted_url(url: str) -> str:
    """
    `url` without its userinfo, query and fragment, for logs and exception messages: those parts can carry credentials
    such as passwords and API keys.
    """
    parts = urlsplit(url)
    return parts._replace(netloc=parts.netloc.rpartition("@")[2], query="", fragment="").geturl()


class Default(Enum):
    """The type of `DEFAULT`, for annotating a parameter that accepts it."""

    DEFAULT = "DEFAULT"


DEFAULT: Final = Default.DEFAULT
"""Leaves a setting to the next level down: call, then request class, then client instance, then client class."""


@dataclass(frozen=True, init=False)
class Timeout:
    """
    How many seconds a request may wait in each phase: `connect` to the server, `read` each chunk of the response,
    `write` each chunk of the request, and `pool` for a free connection. `None` waits forever. `Timeout(10)` sets every
    phase, and keywords override single phases: `Timeout(10, connect=3)`.
    """

    connect: float | None
    read: float | None
    write: float | None
    pool: float | None

    def __init__(
        self,
        seconds: float | None,
        *,
        connect: float | None | Default = DEFAULT,
        read: float | None | Default = DEFAULT,
        write: float | None | Default = DEFAULT,
        pool: float | None | Default = DEFAULT,
    ) -> None:
        for name, value in (("connect", connect), ("read", read), ("write", write), ("pool", pool)):
            object.__setattr__(self, name, seconds if isinstance(value, Default) else value)

    def extension(self) -> dict[str, float | None]:
        """The phases as httpcore2's `timeout` request extension."""
        return {"connect": self.connect, "read": self.read, "write": self.write, "pool": self.pool}


TimeoutSetting: TypeAlias = Timeout | float | None | Default
"""A `Timeout`, a number of seconds for every phase, `None` to wait forever, or `DEFAULT` to use the next level's."""


def as_timeout(setting: Timeout | float | None) -> Timeout | None:
    return Timeout(setting) if isinstance(setting, (int, float)) else setting


class Headers(Mapping[str, str]):
    """
    Read-only HTTP headers with case-insensitive names: `headers["content-type"]` and `headers["Content-Type"]` are the
    same header. Iterating gives each name as first received. Repeated headers are joined with `", "`.
    """

    def __init__(self, headers: Mapping[str, str] | Iterable[tuple[str, str]] = ()) -> None:
        # A mapping is also iterable, so `isinstance` can't narrow the union on its own.
        items = cast(Mapping[str, str], headers).items() if isinstance(headers, Mapping) else headers
        self._headers: dict[str, tuple[str, str]] = {}
        for name, value in items:
            key = name.lower()
            if key in self._headers:
                first_name, first_value = self._headers[key]
                self._headers[key] = (first_name, f"{first_value}, {value}")
            else:
                self._headers[key] = (name, value)

    def __getitem__(self, name: str) -> str:
        return self._headers[name.lower()][1]

    def __iter__(self) -> Iterator[str]:
        return (name for name, _ in self._headers.values())

    def __len__(self) -> int:
        return len(self._headers)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name.lower() in self._headers

    def __repr__(self) -> str:
        return f"Headers({dict(self.items())!r})"


@dataclass(frozen=True)
class PreparedRequest:
    """A request as it goes over the wire, after the request model, client defaults and overrides are applied."""

    method: str
    url: str
    headers: tuple[tuple[str, str], ...] = ()
    body: bytes | None = None
    timeout: Timeout | None | Default = DEFAULT
    """`DEFAULT` takes the timeout of the request being sent, for requests an auth flow builds itself."""
    follow_redirects: bool | Default = DEFAULT
    """Whether a redirect response is followed; `DEFAULT` takes the setting of the request being sent, as `timeout` does."""

    def with_header(self, name: str, value: str) -> "PreparedRequest":
        """A copy with `name` set to `value`, replacing any existing header of that name."""
        kept = tuple((key, val) for key, val in self.headers if key.lower() != name.lower())
        return replace(self, headers=(*kept, (name, value)))


@dataclass(frozen=True, init=False)
class Response:
    """
    A response as received. `headers` look up names case-insensitively, and `body` is the bytes, decoded by their
    `Content-Encoding`. `request` is the request it answers, as sent, and `url` is that request's URL; after
    redirects, both are the last request's. A response built by hand, such as a `MockPool` handler's, may leave out
    what it doesn't need.
    """

    url: str
    status_code: int
    headers: Headers
    body: bytes
    request: PreparedRequest | None

    def __init__(
        self,
        *,
        status_code: int,
        headers: Mapping[str, str] | Iterable[tuple[str, str]] = (),
        body: bytes = b"",
        url: str = "",
        request: PreparedRequest | None = None,
    ) -> None:
        object.__setattr__(self, "url", url)
        object.__setattr__(self, "status_code", status_code)
        object.__setattr__(self, "headers", headers if isinstance(headers, Headers) else Headers(headers))
        object.__setattr__(self, "body", body)
        object.__setattr__(self, "request", request)
