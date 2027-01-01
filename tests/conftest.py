import base64
import gzip
import importlib
import itertools
import json
import os
import random
import sys
import threading
import time
import zlib
from collections import Counter
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpcore2
import pytest
from hypothesis import settings
from typing_extensions import override

from httpdantic import PreparedRequest, Response

if sys.version_info >= (3, 14):
    from compression import zstd

brotli: Any = importlib.import_module("brotli")
"""The optional `brotli` package, which has no type information."""

# Property tests run the same examples on every run, so a failure in CI reproduces locally. `HYPOTHESIS_PROFILE=explore`
# searches far more inputs, with fresh randomness each time.
settings.register_profile("default", derandomize=True, database=None, deadline=None)
settings.register_profile("explore", max_examples=5000, deadline=None)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "default"))

TOKEN = "fresh-token"
CLIENT_CREDENTIALS = ("client-id", "client-secret")

ROUTES = {
    "/json": (200, "application/json", json.dumps({"name": "httpdantic", "stars": 3}).encode()),
    "/text": (200, "text/plain", b"hello"),
    "/missing": (404, "application/json", b'{"message": "Not Found"}'),
}


NUMBERS = list(range(1, 8))
"""The items `/numbers` pages through."""

HITS: Counter[str] = Counter()
"""Requests received per `/flaky/{key}` key."""

GATE = threading.Event()
"""Holds back the rest of `/gated` until a request to `/gate/open` sets it."""


def encode(body: bytes, encoding: str) -> bytes:
    """
    `body` with each `Content-Encoding` in `encoding` applied in order. `gzip-members` gzips each half of the body as
    its own member, and a `-truncated` suffix drops the last 10 bytes of that encoding's output.
    """
    for part in (part.strip() for part in encoding.split(",")):
        name = part.removesuffix("-truncated")
        if name == "gzip":
            body = gzip.compress(body, mtime=0)
        elif name == "gzip-members":
            body = gzip.compress(body[: len(body) // 2], mtime=0) + gzip.compress(body[len(body) // 2 :], mtime=0)
        elif name == "deflate":
            body = zlib.compress(body)
        elif name == "raw-deflate":
            compressor = zlib.compressobj(wbits=-zlib.MAX_WBITS)
            body = compressor.compress(body) + compressor.flush()
        elif name == "br":
            body = bytes(brotli.compress(body))
        elif name == "zstd" and sys.version_info >= (3, 14):
            body = zstd.compress(body)
        elif name == "corrupt":
            body = b"not gzip at all"
        if part != name:
            body = body[:-10]
    return body


def sent_encoding(encoding: str) -> str:
    """The `Content-Encoding` `/encoded` sends for `encoding`, naming the real encodings `encode` stands in for."""
    names = (part.strip().removesuffix("-truncated") for part in encoding.split(","))
    real = {"raw-deflate": "deflate", "corrupt": "gzip", "gzip-members": "gzip"}
    return ", ".join(real.get(name, name) for name in names)


def download(size: int) -> bytes:
    """The body `/download?size=N` answers: pseudo-random, so it barely compresses and an encoded body spans chunks."""
    return random.Random(size).randbytes(size)


class ChunkedPool(httpcore2.ConnectionPool):
    """Answers every request with `chunks` as the body, one read each, and `headers`."""

    def __init__(self, chunks: list[bytes], headers: dict[str, str] | None = None) -> None:
        super().__init__()
        self.chunks = chunks
        self.headers = headers or {}

    @override
    def handle_request(self, request: httpcore2.Request) -> httpcore2.Response:
        return httpcore2.Response(200, headers=list(self.headers.items()), content=iter(self.chunks))


def split_at(body: bytes, cuts: list[int]) -> list[bytes]:
    """`body` cut at each index in `cuts`, which may repeat and be in any order, so some pieces may be empty."""
    bounds = [0, *sorted(cut % (len(body) + 1) for cut in cuts), len(body)]
    return [body[start:end] for start, end in itertools.pairwise(bounds)]


class Site:
    """
    A `MockPool` handler for an API on `https://api.test` whose `/jump` redirects with `status` to `to`. Every other
    path answers "arrived", with the statuses in `then` first. `sent` records every request.
    """

    def __init__(self, to: str, status: int = 302, then: list[int] | None = None) -> None:
        self.to = to
        self.status = status
        self.then = then or []
        self.sent: list[PreparedRequest] = []

    def __call__(self, request: PreparedRequest) -> Response:
        self.sent.append(request)
        if urlsplit(request.url).path == "/jump":
            return Response(status_code=self.status, headers={"Location": self.to})
        return Response(status_code=self.then.pop(0) if self.then else 200, body=b"arrived")


class Handler(BaseHTTPRequestHandler):
    """
    Serves `ROUTES` and reflects requests under `/echo/` back as JSON. `/oauth/token` grants `TOKEN` for a form-encoded
    client credentials request authenticated with `CLIENT_CREDENTIALS`, and `/protected` requires that token.
    `/flaky/{key}?fail=N&status=S` answers status S (503 by default) to its first N requests, then 200 "ok"; while
    failing, `body` replaces the "try again" body and `header=Name:value` adds a header. `/numbers` pages through
    `NUMBERS`: `?skip=&limit=` answers an object with the total, and `?page=&per_page=` a bare list with a `Link` header
    to the next page. `/slow?seconds=S` answers "done" after S seconds.

    For streaming: `/download?size=N` answers `download(N)`. `/parts?part=61&part=62` sends each hex-encoded part separately with no
    `Content-Length`, so the body ends when the connection closes, with `charset` in its Content-Type if given. `/gated`
    sends "first\\n", then "second\\n" once a request to `/gate/open` sets `GATE`, or "timeout\\n" if none comes
    within 5 seconds, and closes the gate again. `/truncated`
    promises 100 bytes and sends 10.

    `/redirect?to=URL&status=S` answers status S (302 by default) with `Location: URL`, and `/loop` redirects to itself.
    `/encoded?encoding=gzip,br&size=N&status=S` answers `download(N)` encoded with `encode`, and in `Content-Encoding`
    the encodings `sent_encoding` names. `/parts?part=HEX&encoding=E` sends each part as its own write, with `E` as its
    `Content-Encoding`.
    """

    def _read_body(self) -> Any:
        length = int(self.headers.get("Content-Length", 0))
        if not length:
            return None
        content = self.rfile.read(length).decode()
        if self.headers.get("Content-Type") == "application/x-www-form-urlencoded":
            return parse_qs(content)
        return json.loads(content)

    def _respond(self) -> None:
        url = urlsplit(self.path)
        if url.path in ("/parts", "/gated", "/truncated"):
            self._stream(url.path, parse_qs(url.query))
            return
        extra_headers: list[tuple[str, str]] = []
        if url.path.startswith("/echo/"):
            status, content_type = 200, "application/json"
            body = json.dumps(
                {
                    "method": self.command,
                    "path": url.path,
                    "query": parse_qs(url.query),
                    "content_type": self.headers.get("Content-Type"),
                    "authorization": self.headers.get("Authorization"),
                    "headers": {name.lower(): value for name, value in self.headers.items()},
                    "body": self._read_body(),
                }
            ).encode()
        elif url.path.startswith("/flaky/"):
            HITS[url.path] += 1
            params = {name: values[0] for name, values in parse_qs(url.query).items()}
            failing = HITS[url.path] <= int(params.get("fail", 0))
            content_type = "text/plain"
            if failing:
                status, body = int(params.get("status", 503)), params.get("body", "try again").encode()
                if "header" in params:
                    name, value = params["header"].split(":", 1)
                    extra_headers.append((name, value))
            else:
                status, body = 200, b"ok"
        elif url.path in ("/redirect", "/loop"):
            params = {name: values[0] for name, values in parse_qs(url.query).items()}
            status, content_type, body = int(params.get("status", 302)), "text/plain", b""
            extra_headers.append(("Location", params.get("to", "/loop")))
        elif url.path == "/encoded":
            params = {name: values[0] for name, values in parse_qs(url.query).items()}
            encoding = params["encoding"]
            status, content_type = int(params.get("status", 200)), "application/octet-stream"
            body = encode(download(int(params.get("size", 100))), encoding)
            extra_headers.append(("Content-Encoding", sent_encoding(encoding)))
        elif url.path == "/gate/open":
            # Over HTTP, so a test opens the server's gate even when it has imported another copy of this module.
            GATE.set()
            status, content_type, body = 200, "text/plain", b"open"
        elif url.path == "/download":
            size = int(parse_qs(url.query).get("size", ["0"])[0])
            status, content_type, body = 200, "application/pdf", download(size)
        elif url.path == "/slow":
            time.sleep(float(parse_qs(url.query).get("seconds", ["1"])[0]))
            status, content_type, body = 200, "text/plain", b"done"
        elif url.path == "/numbers":
            paging = {name: int(values[0]) for name, values in parse_qs(url.query).items()}
            content_type, status = "application/json", 200
            if "page" in paging:
                per_page = paging.get("per_page", 3)
                start = (paging["page"] - 1) * per_page
                body = json.dumps(NUMBERS[start : start + per_page]).encode()
                if start + per_page < len(NUMBERS):
                    extra_headers.append(("Link", f'<{url.path}?page={paging["page"] + 1}>; rel="next"'))
            else:
                skip, limit = paging.get("skip", 0), paging.get("limit", 3)
                page = {"numbers": NUMBERS[skip : skip + limit], "total": len(NUMBERS), "skip": skip, "limit": limit}
                body = json.dumps(page).encode()
        elif url.path == "/oauth/token":
            basic = base64.b64encode(":".join(CLIENT_CREDENTIALS).encode()).decode()
            granted = self.headers.get("Authorization") == f"Basic {basic}" and self._read_body() == {
                "grant_type": ["client_credentials"]
            }
            content_type = "application/json"
            status, body = (200, json.dumps({"access_token": TOKEN, "expires_in": 3600}).encode()) if granted else (401, b"{}")
        elif url.path == "/protected":
            authorized = self.headers.get("Authorization") == f"Bearer {TOKEN}"
            status, content_type, body = (200, "text/plain", b"secret") if authorized else (401, "text/plain", b"")
        else:
            status, content_type, body = ROUTES[url.path]
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in extra_headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _stream(self, path: str, query: dict[str, list[str]]) -> None:
        self.send_response(200)
        charset = f"; charset={query['charset'][0]}" if "charset" in query else ""
        self.send_header("Content-Type", f"text/plain{charset}")
        if "encoding" in query:
            self.send_header("Content-Encoding", query["encoding"][0])
        if path == "/truncated":
            self.send_header("Content-Length", "100")
        self.end_headers()
        if path == "/parts":
            for part in query.get("part", []):
                self.wfile.write(bytes.fromhex(part))
                self.wfile.flush()
                time.sleep(0.01)
        elif path == "/gated":
            self.wfile.write(b"first\n")
            self.wfile.flush()
            self.wfile.write(b"second\n" if GATE.wait(5) else b"timeout\n")
            GATE.clear()
        else:
            self.wfile.write(b"0123456789")

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _respond

    def log_message(self, format: str, *args: object) -> None:
        pass


class Server(ThreadingHTTPServer):
    def handle_error(self, request: Any, client_address: Any) -> None:
        # A client that gave up, as timeout tests do, closes the connection mid-response; anything else is reported.
        if not isinstance(sys.exception(), ConnectionError):
            super().handle_error(request, client_address)


@pytest.fixture(scope="session")
def base_url() -> Iterator[str]:
    # A test run may not be the process's first (mutmut runs several), so the server starts from a clean state.
    HITS.clear()
    GATE.clear()
    server = Server(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def hits(base_url: str) -> Callable[[str], int]:
    """
    How many requests the server has received for a `/flaky/{key}` key. A fixture rather than an import of `HITS`, so it
    reads the copy of this module the server runs from.
    """
    return lambda key: HITS[f"/flaky/{key}"]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
