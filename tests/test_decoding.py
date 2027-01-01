import gzip
import subprocess
import sys
from collections.abc import Iterator

import pytest
from conftest import ChunkedPool, download, encode, sent_encoding, split_at
from hypothesis import given
from hypothesis import strategies as st
from pydantic import BaseModel

from httpdantic import (
    ApiClient,
    AsyncConnectionPool,
    BaseRequest,
    ConnectionPool,
    DecodingError,
    HTTPStatusError,
    PreparedRequest,
    Response,
    get,
)
from httpdantic.testing import MockPool

ENCODINGS = [
    *("gzip", "deflate", "raw-deflate", "br", "gzip, br", "identity"),
    *(("zstd", "br, zstd") if sys.version_info >= (3, 14) else ()),
]


@get("/encoded")
class Encoded(BaseRequest[bytes]):
    encoding: str
    size: int = 100
    status: int | None = None


class Sent(BaseModel):
    headers: dict[str, str]


@get("/echo/headers")
class EchoHeaders(BaseRequest[Sent]):
    pass


@pytest.fixture
def client(base_url: str) -> Iterator[ApiClient[ConnectionPool]]:
    with ConnectionPool() as pool:
        yield ApiClient(pool, base_url=base_url)


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_decodes_each_encoding(client: ApiClient[ConnectionPool], encoding: str) -> None:
    assert client.send(Encoded(encoding=encoding, size=10_000)) == download(10_000)


def test_asks_for_the_encodings_it_can_decode(client: ApiClient[ConnectionPool]) -> None:
    expected = "gzip, deflate, zstd, br" if sys.version_info >= (3, 14) else "gzip, deflate, br"
    assert client.send(EchoHeaders()).headers["accept-encoding"] == expected
    overridden = client.send(EchoHeaders(), headers={"Accept-Encoding": "identity"})
    assert overridden.headers["accept-encoding"] == "identity"


def test_an_unknown_encoding_is_left_as_is(client: ApiClient[ConnectionPool]) -> None:
    assert client.send(Encoded(encoding="gzip, compress", size=10)) == gzip.compress(download(10), mtime=0)


def test_a_corrupt_body_raises(client: ApiClient[ConnectionPool]) -> None:
    with pytest.raises(DecodingError, match="could not decode") as raised:
        client.send(Encoded(encoding="corrupt"))
    assert "/encoded?encoding=corrupt" in raised.value.request.url


@pytest.mark.parametrize("encoding", [name for name in ENCODINGS if name != "identity"])
def test_a_truncated_body_raises(client: ApiClient[ConnectionPool], encoding: str) -> None:
    with pytest.raises(DecodingError, match="ended partway"):
        client.send(Encoded(encoding=f"{encoding}-truncated", size=1000))
    with client.stream(Encoded(encoding=f"{encoding}-truncated", size=1000)) as response, pytest.raises(DecodingError):
        response.read()


def test_decodes_every_gzip_member(client: ApiClient[ConnectionPool]) -> None:
    assert client.send(Encoded(encoding="gzip-members", size=1000)) == download(1000)


@get("/parts")
class EncodedParts(BaseRequest[bytes]):
    part: list[str]
    encoding: str


@given(
    body=st.binary(max_size=300),
    encoding=st.sampled_from([name for name in ENCODINGS if name != "identity"]),
    cuts=st.lists(st.integers(min_value=0), max_size=6),
)
def test_a_streamed_body_decodes_however_it_is_split(body: bytes, encoding: str, cuts: list[int]) -> None:
    pool = ChunkedPool(split_at(encode(body, encoding), cuts), {"Content-Encoding": sent_encoding(encoding)})
    with ApiClient(pool, base_url="https://api.test").stream(Encoded(encoding=encoding)) as response:
        assert response.read() == body


def test_data_after_a_deflate_stream_raises() -> None:
    def handler(request: PreparedRequest) -> Response:
        return Response(status_code=200, headers={"Content-Encoding": "deflate"}, body=encode(b"hello", "deflate") + b"x")

    with pytest.raises(DecodingError, match="continues after"):
        ApiClient(MockPool(handler), base_url="https://api.test").send(Encoded(encoding="deflate"))


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "br", *(["zstd"] if sys.version_info >= (3, 14) else [])])
def test_an_empty_encoded_body_is_empty(client: ApiClient[ConnectionPool], encoding: str) -> None:
    with client.stream(EncodedParts(part=[], encoding=encoding)) as response:
        assert response.read() == b""
    assert client.send(EncodedParts(part=[], encoding=encoding)) == b""
    with pytest.raises(DecodingError, match="ended partway"):
        client.send(EncodedParts(part=[encode(b"hello", encoding)[:1].hex()], encoding=encoding))


def test_error_bodies_are_decoded(client: ApiClient[ConnectionPool]) -> None:
    with pytest.raises(HTTPStatusError) as raised:
        client.send(Encoded(encoding="gzip", size=10, status=500))
    assert raised.value.response.body == download(10)


def test_streams_decode_as_they_read(client: ApiClient[ConnectionPool]) -> None:
    with client.stream(Encoded(encoding="gzip", size=500_000)) as response:
        chunks = list(response.iter_bytes())
    assert len(chunks) > 1
    assert b"".join(chunks) == download(500_000)
    with client.stream(Encoded(encoding="corrupt")) as response, pytest.raises(DecodingError):
        response.read()


def test_mock_pool_responses_are_decoded() -> None:
    def handler(request: PreparedRequest) -> Response:
        return Response(status_code=200, headers={"Content-Encoding": "gzip"}, body=gzip.compress(b'"hello"'))

    @get("/greeting")
    class Greeting(BaseRequest[str]):
        pass

    assert ApiClient(MockPool(handler), base_url="https://api.test").send(Greeting()) == '"hello"'


@pytest.mark.anyio
async def test_async_decoding(base_url: str) -> None:
    async with AsyncConnectionPool() as pool:
        client = ApiClient(pool, base_url=base_url)
        assert await client.send(Encoded(encoding="gzip, br", size=1000)) == download(1000)
        async with client.stream(Encoded(encoding="deflate", size=500_000)) as response:
            assert await response.aread() == download(500_000)


def test_python_without_zstd_still_imports_httpdantic() -> None:
    script = """
import sys
sys.modules["compression.zstd"] = None  # What a Python built without the `_zstd` extension raises ImportError for.
from httpdantic import ApiClient, BaseRequest, get
from httpdantic.testing import MockPool

@get("/")
class Root(BaseRequest[bytes]):
    pass

print(dict(ApiClient(MockPool(print), base_url="https://api.test").prepare(Root()).headers)["Accept-Encoding"])
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
    assert "zstd" not in result.stdout
    assert "gzip" in result.stdout
