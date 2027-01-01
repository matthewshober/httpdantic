import io
import os
import re
import stat
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from conftest import ChunkedPool, download, split_at
from hypothesis import given
from hypothesis import strategies as st
from typing_extensions import Buffer, override

from httpdantic import (
    ApiClient,
    AsyncConnectionPool,
    BaseRequest,
    ConnectionPool,
    Endpoint,
    PoolT,
    RemoteProtocolError,
    Response,
    StreamClosed,
    StreamConsumed,
    get,
)
from httpdantic.testing import AsyncMockPool, MockPool


@get("/download")
class Download(BaseRequest[bytes]):
    size: int


@get("/parts")
class Parts(BaseRequest[str]):
    part: list[str]
    charset: str | None = None


@get("/gated")
class Gated(BaseRequest[str]):
    pass


@get("/gate/open")
class OpenGate(BaseRequest[str]):
    pass


@get("/truncated")
class Truncated(BaseRequest[bytes]):
    pass


def hexed(*parts: bytes) -> list[str]:
    return [part.hex() for part in parts]


class Files(ApiClient[PoolT]):
    download = Endpoint(Download)
    parts = Endpoint(Parts)


@pytest.fixture
def files(base_url: str) -> Iterator[Files[ConnectionPool]]:
    with ConnectionPool() as pool:
        yield Files(pool, base_url=base_url)


@pytest.fixture
async def async_files(base_url: str) -> AsyncIterator[Files[AsyncConnectionPool]]:
    async with AsyncConnectionPool() as pool:
        yield Files(pool, base_url=base_url)


def mocked(body: bytes) -> Files[MockPool]:
    return Files(MockPool(lambda request: Response(status_code=200, body=body)), base_url="https://api.test")


def async_mocked(body: bytes) -> Files[AsyncMockPool]:
    return Files(AsyncMockPool(lambda request: Response(status_code=200, body=body)), base_url="https://api.test")


# Saving the body to a file.


@pytest.mark.anyio
async def test_saves_to_a_path(files: Files[ConnectionPool], async_files: Files[AsyncConnectionPool], tmp_path: Path) -> None:
    with files.download.stream(size=200_000) as response:
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/pdf"
        assert response.content_length == 200_000
        assert response.request.method == "GET"
        assert response.url.endswith("/download?size=200000")
        response.save(tmp_path / "sync.pdf")
    assert (tmp_path / "sync.pdf").read_bytes() == download(200_000)
    async with async_files.download.stream(size=200_000) as async_response:
        await async_response.save(tmp_path / "async.pdf")
    assert (tmp_path / "async.pdf").read_bytes() == download(200_000)


def test_a_saved_file_keeps_the_permissions_of_the_file_it_replaces(files: Files[ConnectionPool], tmp_path: Path) -> None:
    (tmp_path / "opened").write_bytes(b"")
    (tmp_path / "private").write_bytes(b"previous")
    (tmp_path / "private").chmod(0o600)
    for name in ("new", "private"):
        with files.download.stream(size=10) as response:
            response.save(tmp_path / name)
    assert (tmp_path / "private").read_bytes() == download(10)
    assert (tmp_path / "new").stat().st_mode == (tmp_path / "opened").stat().st_mode
    if os.name != "nt":  # Windows files have no POSIX permission bits.
        assert stat.S_IMODE((tmp_path / "private").stat().st_mode) == 0o600
    assert sorted(path.name for path in tmp_path.iterdir()) == ["new", "opened", "private"]


class ShortWrites(io.BytesIO):
    """A file whose `write` takes one byte at a time, as an unbuffered file's may take only part of what it's given."""

    @override
    def write(self, buffer: "Buffer", /) -> int:
        return super().write(bytes(buffer)[:1])


@pytest.mark.anyio
async def test_saves_all_of_the_body_to_an_open_file(
    files: Files[ConnectionPool], async_files: Files[AsyncConnectionPool]
) -> None:
    file, async_file = ShortWrites(), ShortWrites()
    with files.download.stream(size=1000) as response:
        response.save(file)
    async with async_files.download.stream(size=1000) as async_response:
        await async_response.save(async_file)
    assert file.getvalue() == async_file.getvalue() == download(1000)


@pytest.mark.anyio
async def test_a_broken_body_raises_and_leaves_a_saved_path_as_it_was(base_url: str, tmp_path: Path) -> None:
    (tmp_path / "kept").write_bytes(b"previous")
    with ConnectionPool() as pool:
        client = ApiClient(pool, base_url=base_url)
        with client.stream(Truncated()) as response, pytest.raises(RemoteProtocolError) as raised:
            list(response.iter_bytes())
        assert raised.value.request is response.request
        for name in ("partial", "kept"):
            with client.stream(Truncated()) as response, pytest.raises(RemoteProtocolError):
                response.save(tmp_path / name)
    async with AsyncConnectionPool() as async_pool:
        async_client = ApiClient(async_pool, base_url=base_url)
        for name in ("partial", "kept"):
            async with async_client.stream(Truncated()) as async_response:
                with pytest.raises(RemoteProtocolError) as async_raised:
                    await async_response.save(tmp_path / name)
            assert async_raised.value.request is async_response.request
    assert [path.name for path in tmp_path.iterdir()] == ["kept"]
    assert (tmp_path / "kept").read_bytes() == b"previous"


# Iterating the body.


@pytest.mark.anyio
async def test_iterates_in_chunks_of_a_given_size(files: Files[ConnectionPool], async_files: Files[AsyncConnectionPool]) -> None:
    with files.download.stream(size=10_000) as response:
        chunks = list(response.iter_bytes(chunk_size=3000))
    assert [len(chunk) for chunk in chunks] == [3000, 3000, 3000, 1000]
    assert b"".join(chunks) == download(10_000)
    async with async_files.download.stream(size=10_000) as async_response:
        assert [len(chunk) async for chunk in async_response.aiter_bytes(chunk_size=3000)] == [3000, 3000, 3000, 1000]
    with files.download.stream(size=10) as response, pytest.raises(ValueError, match="chunk_size"):
        next(response.iter_bytes(chunk_size=0))
    async with async_files.download.stream(size=10) as async_response:
        with pytest.raises(ValueError, match="chunk_size"):
            await anext(async_response.aiter_bytes(chunk_size=0))
    async with async_files.download.stream(size=3) as async_response:
        assert [chunk async for chunk in async_response.aiter_bytes(chunk_size=1)] == [bytes([byte]) for byte in download(3)]


@given(body=st.binary(max_size=200), cuts=st.lists(st.integers(min_value=0), max_size=6), chunk_size=st.integers(1, 50))
def test_chunks_have_the_given_size_however_the_body_arrives(body: bytes, cuts: list[int], chunk_size: int) -> None:
    client = Files(ChunkedPool(split_at(body, cuts)), base_url="https://api.test")
    with client.download.stream(size=1) as response:
        chunks = list(response.iter_bytes(chunk_size=chunk_size))
    assert b"".join(chunks) == body
    assert all(len(chunk) == chunk_size for chunk in chunks[:-1])
    assert all(0 < len(chunk) <= chunk_size for chunk in chunks[-1:])


@pytest.mark.anyio
async def test_splits_lines_across_chunks(files: Files[ConnectionPool], async_files: Files[AsyncConnectionPool]) -> None:
    parts = hexed(b"one\r", b"\ntwo\nthr", b"ee\rfour\n", b"\n", b"five")
    expected = ["one", "two", "three", "four", "", "five"]
    with files.parts.stream(part=parts) as response:
        assert list(response.iter_lines()) == expected
    async with async_files.parts.stream(part=parts) as async_response:
        assert [line async for line in async_response.aiter_lines()] == expected


@given(
    text=st.lists(st.sampled_from(["a", "é", "\r", "\n", "\r\n"]), max_size=30).map("".join),
    cuts=st.lists(st.integers(min_value=0), max_size=6),
)
def test_lines_do_not_depend_on_how_the_body_is_split(text: str, cuts: list[int]) -> None:
    expected = re.split(r"\r\n|\r|\n", text)
    if expected[-1] == "":
        expected.pop()
    client = Files(ChunkedPool(split_at(text.encode(), cuts)), base_url="https://api.test")
    with client.download.stream(size=1) as response:
        assert list(response.iter_lines()) == expected


def test_decodes_lines_with_the_charset(files: Files[ConnectionPool]) -> None:
    with files.parts.stream(part=hexed(b"caf\xe9\n", b"na\xefve"), charset="latin-1") as response:
        assert list(response.iter_lines()) == ["café", "naïve"]
    # UTF-8 by default, with a character split across chunks.
    with files.parts.stream(part=hexed(b"caf\xc3", b"\xa9")) as response:
        assert list(response.iter_lines()) == ["café"]
    # Bytes the charset can't decode, or a character the body ends partway through, become U+FFFD.
    with files.parts.stream(part=hexed(b"caf\xff\n", b"caf\xc3")) as response:
        assert list(response.iter_lines()) == ["caf\ufffd", "caf\ufffd"]
    # A charset that isn't a text encoding, or isn't one at all, falls back to UTF-8.
    for charset in ("base64", "rot13", "no-such-charset"):
        with files.parts.stream(part=hexed(b"caf\xc3\xa9"), charset=charset) as response:
            assert list(response.iter_lines()) == ["café"]


def test_a_long_line_is_read_in_linear_time() -> None:
    chunks = [b"x" * 100] * 50_000 + [b"\nend"]
    started = time.monotonic()
    with Files(ChunkedPool(chunks), base_url="https://api.test").download.stream(size=1) as response:
        lengths = [len(line) for line in response.iter_lines()]
    assert lengths == [5_000_000, 3]
    assert time.monotonic() - started < 5


def test_yields_the_body_as_it_arrives(base_url: str) -> None:
    with ConnectionPool() as pool:
        client = ApiClient(pool, base_url=base_url)
        with client.stream(Gated()) as response:
            lines = response.iter_lines()
            assert next(lines) == "first"
            client.send(OpenGate())
            assert list(lines) == ["second"]


@pytest.mark.anyio
async def test_a_mock_pool_streams_its_body(tmp_path: Path) -> None:
    with mocked(b"%PDF").download.stream(size=4) as response:
        response.save(tmp_path / "file.pdf")
    assert (tmp_path / "file.pdf").read_bytes() == b"%PDF"
    async with async_mocked(b"%PDF").download.stream(size=4) as async_response:
        assert [chunk async for chunk in async_response.aiter_bytes()] == [b"%PDF"]


# Reading the body once, unless `read` keeps it.


@pytest.mark.anyio
async def test_read_keeps_the_body(files: Files[ConnectionPool], async_files: Files[AsyncConnectionPool]) -> None:
    with files.download.stream(size=100) as response:
        assert response.read() == download(100)
        assert response.read() == download(100)
        assert b"".join(response.iter_bytes()) == download(100)
    assert response.read() == download(100)
    async with async_files.download.stream(size=100) as async_response:
        assert await async_response.aread() == download(100)
        assert await async_response.aread() == download(100)


def test_iterating_twice_raises(files: Files[ConnectionPool]) -> None:
    with files.download.stream(size=100) as response:
        list(response.iter_bytes())
        with pytest.raises(StreamConsumed):
            list(response.iter_bytes())


@pytest.mark.anyio
async def test_reading_after_close_raises(files: Files[ConnectionPool], async_files: Files[AsyncConnectionPool]) -> None:
    with files.download.stream(size=100) as response:
        pass
    assert response.is_closed
    with pytest.raises(StreamClosed):
        response.read()
    async with async_files.download.stream(size=100) as async_response:
        await async_response.aclose()
    with pytest.raises(StreamClosed):
        await async_response.aread()


@pytest.mark.anyio
async def test_iterating_stops_when_the_response_is_closed(
    files: Files[ConnectionPool], async_files: Files[AsyncConnectionPool]
) -> None:
    with files.download.stream(size=200_000) as response:
        chunks = response.iter_bytes(chunk_size=10)
        next(chunks)
        response.close()
        with pytest.raises(StreamClosed):
            next(chunks)
    with mocked(b"a\nb\nc\n").download.stream(size=6) as response:
        lines = response.iter_lines()
        assert next(lines) == "a"
        response.close()
        with pytest.raises(StreamClosed):
            next(lines)
    async with async_files.download.stream(size=200_000) as async_response:
        async_chunks = async_response.aiter_bytes(chunk_size=10)
        await anext(async_chunks)
        await async_response.aclose()
        with pytest.raises(StreamClosed):
            await anext(async_chunks)
    async with async_mocked(b"a\nb\nc\n").download.stream(size=6) as async_response:
        async_lines = async_response.aiter_lines()
        assert await anext(async_lines) == "a"
        await async_response.aclose()
        with pytest.raises(StreamClosed):
            await anext(async_lines)
