from dataclasses import replace
from urllib.parse import SplitResult, urljoin, urlsplit

from ._exceptions import RemoteProtocolError
from ._models import PreparedRequest

REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
"""The statuses whose `Location` header is followed."""

CREDENTIAL_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})
"""Headers a redirect to another origin always drops, along with those the auth flow added."""

_BODY_HEADERS = frozenset({"content-type", "content-length", "content-encoding", "transfer-encoding"})
_DEFAULT_PORTS = {"http": 80, "https": 443}


def redirect_request(
    request: PreparedRequest, status_code: int, location: str, credentials: frozenset[str] = frozenset()
) -> PreparedRequest | None:
    """
    The request that follows a redirect to `location`, or `None` if it must not be followed. A 302 or 303 becomes a GET
    without a body unless the request was a HEAD, as does a 301 answering a POST; 307 and 308 resend the method and
    body, as browsers and httpx do.

    A redirect to another origin (scheme, host and port, though an upgrade from http to https on the same host counts as
    the same origin) drops `Authorization`, `Proxy-Authorization`, `Cookie`, `Host` and the headers named in
    `credentials`, those the auth flow added, so credentials only reach the server they were meant for. A redirect to
    another origin that would resend a body, which could hold a password or token, is not followed. A `location` that
    isn't a valid URL, or names a scheme or authority without a host, raises `RemoteProtocolError`.
    """
    invalid = RemoteProtocolError("the redirect's Location header is not a valid URL", request)
    try:
        target = urlsplit(location)
        url = urlsplit(urljoin(request.url, location))._replace(fragment="")
        url.port  # noqa: B018  # Parsed lazily, so this is what rejects an invalid port.
    except ValueError as error:
        # The message leaves out the location, which can carry credentials, such as a presigned URL's signature.
        raise invalid from error
    # A location that names a scheme or an authority must name a host: `urljoin` would otherwise fill in the original
    # one, so `https://` or `https:///other` would send the request back to the server that redirected it.
    if (target.scheme or location.startswith("//")) and not target.hostname:
        raise invalid
    method, body, headers = request.method, request.body, request.headers
    if (status_code in (302, 303) and method != "HEAD") or (status_code == 301 and method == "POST"):
        method, body = "GET", None
        headers = tuple((name, value) for name, value in headers if name.lower() not in _BODY_HEADERS)
    if not _same_origin(urlsplit(request.url), url):
        if body is not None:
            return None
        dropped = CREDENTIAL_HEADERS | credentials | {"host"}
        headers = tuple((name, value) for name, value in headers if name.lower() not in dropped)
    return replace(request, method=method, url=url.geturl(), body=body, headers=headers)


def _same_origin(origin: SplitResult, target: SplitResult) -> bool:
    if origin.hostname != target.hostname:
        return False
    if origin.scheme == target.scheme:
        return _port(origin) == _port(target)
    return origin.scheme == "http" and target.scheme == "https" and _port(origin) == 80 and _port(target) == 443


def _port(url: SplitResult) -> int | None:
    return url.port or _DEFAULT_PORTS.get(url.scheme)
