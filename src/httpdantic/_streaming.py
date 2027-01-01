import codecs
import os
import re
import secrets
import stat
from collections.abc import AsyncIterator, Awaitable, Callable, Generator, Iterator
from contextlib import contextmanager
from email.message import Message
from pathlib import Path
from typing import IO, cast

from ._exceptions import StreamClosed, StreamConsumed, transport_errors
from ._models import Headers, PreparedRequest, Response

_LINE_BREAK = re.compile(r"\r\n|\r|\n")


class _StreamingHead:
    """What a streaming response knows before its body is read."""

    url: str
    status_code: int
    headers: Headers
    request: PreparedRequest

    def __init__(self, response: Response) -> None:
        if response.request is None:
            raise TypeError("a streaming response needs the request it answers")
        self.url = response.url
        self.status_code = response.status_code
        self.headers = response.headers
        self.request = response.request
        self._content: bytes | None = None
        self._consumed = False
        self._closed = False

    @property
    def content_length(self) -> int | None:
        """The `Content-Length` header as a number, or `None` when the server didn't send a valid one."""
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return None
        return length if length >= 0 else None

    @property
    def is_closed(self) -> bool:
        """
        Whether the connection has been released. After that, the body can be read only if `read` or `aread` kept it.
        """
        return self._closed

    def _start(self) -> None:
        """Claims the body for one read, raising if it can no longer be read."""
        if self._content is None:
            if self._closed:
                raise StreamClosed("the response is closed, so its body can no longer be read")
            if self._consumed:
                raise StreamConsumed("the response body has already been read; iterate it only once, or call read() first")
        self._consumed = True

    def _check_open(self) -> None:
        """Raises if the response was closed while its body, not kept by a read, was being iterated."""
        if self._closed and self._content is None:
            raise StreamClosed("the response was closed while its body was being read")


class StreamingResponse(_StreamingHead):
    """
    A response whose body has not been read yet, from `ApiClient.stream` or an endpoint's `.stream(...)` on a sync
    client. It has the `status_code`, `headers`, `url` and `request` of a `Response`.

    Read the body once: in pieces with `iter_bytes` or `iter_lines`, to a file with `save`, or whole with `read`.
    Only `read` keeps the body, so it can be read again, in any way, even after the connection is released. The
    connection is released when the `with` block exits, or earlier with `close`; the rest of the body is never
    downloaded. Iterators read nothing until iteration starts, and a failure while reading raises from the loop that
    reads, never retried.
    """

    def __init__(self, response: Response, chunks: Iterator[bytes], close: Callable[[], None]) -> None:
        super().__init__(response)
        self._chunks = chunks
        self._release = close

    def iter_bytes(self, chunk_size: int | None = None) -> Iterator[bytes]:
        """
        The body, decoded, as it arrives, or in pieces of `chunk_size` bytes (the last may be shorter). Nothing is
        read, and nothing raised, until iteration starts.

        Raises:
            StreamConsumed: The body was already iterated, and not kept by `read`.
            StreamClosed: The response was closed, and its body was not kept by `read`.
            RequestError: The connection failed while the body arrived (a `TransportError`), or the body doesn't match
                its `Content-Encoding` (`DecodingError`).
            ValueError: `chunk_size` is less than 1.
        """
        return self._while_open(_rechunk(self._iter_raw(), chunk_size))

    def iter_lines(self) -> Iterator[str]:
        """
        The body decoded as text (with the `Content-Type` charset, else UTF-8) and split at `\\n`, `\\r\\n` or `\\r`,
        without the line breaks. Nothing is read, and nothing raised, until iteration starts.

        Raises:
            StreamConsumed: The body was already iterated, and not kept by `read`.
            StreamClosed: The response was closed, and its body was not kept by `read`.
            RequestError: The connection failed while the body arrived (a `TransportError`), or the body doesn't match
                its `Content-Encoding` (`DecodingError`).
        """
        decoder = _LineDecoder(self.headers)
        for chunk in self._iter_raw():
            for line in decoder.feed(chunk):
                yield line
                self._check_open()
        yield from decoder.feed(b"", final=True)

    def read(self) -> bytes:
        """
        The whole body, which is kept: calling `read` again, iterating or saving after this uses it, even once the
        connection is released.

        Raises:
            StreamConsumed: The body was already iterated, and not kept by `read`.
            StreamClosed: The response was closed, and its body was not kept by `read`.
            RequestError: The connection failed while the body arrived (a `TransportError`), or the body doesn't match
                its `Content-Encoding` (`DecodingError`).
        """
        if self._content is None:
            self._content = b"".join(self._iter_raw())
        return self._content

    def save(self, destination: str | os.PathLike[str] | IO[bytes]) -> None:
        """
        Writes the body to an open binary file as it arrives, or to a file path. A path is written through a temporary
        file beside it and only replaced once the whole body has arrived, so a failure leaves any file already there
        as it was, and a file it replaces keeps its permissions. An open file gets each piece as it arrives, so a failure leaves what was already written there.

        Raises:
            StreamConsumed: The body was already iterated, and not kept by `read`.
            StreamClosed: The response was closed, and its body was not kept by `read`.
            RequestError: The connection failed while the body arrived (a `TransportError`), or the body doesn't match
                its `Content-Encoding` (`DecodingError`).
            OSError: Writing the file failed.
        """
        if not isinstance(destination, str | os.PathLike):
            for chunk in self.iter_bytes():
                _write_all(destination, chunk)
            return
        with _replacing(Path(destination)) as file:
            for chunk in self.iter_bytes():
                file.write(chunk)

    def close(self) -> None:
        """
        Releases the connection, leaving the rest of the body unread. A body `read` kept stays readable. Closing again
        does nothing.

        Raises:
            TransportError: The connection failed while being released.
        """
        if not self._closed:
            self._closed = True
            self._release()

    def _while_open(self, items: Iterator[bytes]) -> Iterator[bytes]:
        for item in items:
            yield item
            self._check_open()

    def _iter_raw(self) -> Iterator[bytes]:
        self._start()
        if self._content is not None:
            yield self._content
            return
        with transport_errors(self.request):
            for chunk in self._chunks:
                if chunk:
                    yield chunk
                    self._check_open()


class AsyncStreamingResponse(_StreamingHead):
    """
    `StreamingResponse` for an async client, with the same rules: read the body once with `async for` over
    `aiter_bytes` or `aiter_lines`, or await `save` or `aread`, and only `aread` keeps it. The connection is released
    when the `async with` block exits, or earlier with `aclose`.
    """

    def __init__(self, response: Response, chunks: AsyncIterator[bytes], close: Callable[[], Awaitable[None]]) -> None:
        super().__init__(response)
        self._chunks = chunks
        self._release = close

    async def aiter_bytes(self, chunk_size: int | None = None) -> AsyncIterator[bytes]:
        """
        The body, decoded, as it arrives, or in pieces of `chunk_size` bytes (the last may be shorter), for
        `async for`. Nothing is read, and nothing raised, until iteration starts.

        Raises:
            StreamConsumed: The body was already iterated, and not kept by `aread`.
            StreamClosed: The response was closed, and its body was not kept by `aread`.
            RequestError: The connection failed while the body arrived (a `TransportError`), or the body doesn't match
                its `Content-Encoding` (`DecodingError`).
            ValueError: `chunk_size` is less than 1.
        """
        if chunk_size is not None and chunk_size < 1:
            raise ValueError("chunk_size must be a positive number of bytes")
        buffer = bytearray()
        async for chunk in self._aiter_raw():
            if chunk_size is None:
                yield chunk
                self._check_open()
                continue
            buffer += chunk
            while len(buffer) >= chunk_size:
                yield bytes(buffer[:chunk_size])
                del buffer[:chunk_size]
                self._check_open()
        if buffer:
            yield bytes(buffer)

    async def aiter_lines(self) -> AsyncIterator[str]:
        """
        The body as lines, decoded and split as `StreamingResponse.iter_lines` does, for `async for`. Nothing is read,
        and nothing raised, until iteration starts.

        Raises:
            StreamConsumed: The body was already iterated, and not kept by `aread`.
            StreamClosed: The response was closed, and its body was not kept by `aread`.
            RequestError: The connection failed while the body arrived (a `TransportError`), or the body doesn't match
                its `Content-Encoding` (`DecodingError`).
        """
        decoder = _LineDecoder(self.headers)
        async for chunk in self._aiter_raw():
            for line in decoder.feed(chunk):
                yield line
                self._check_open()
        for line in decoder.feed(b"", final=True):
            yield line

    async def aread(self) -> bytes:
        """
        The whole body, which is kept: calling `aread` again, iterating or saving after this uses it, even once the
        connection is released.

        Raises:
            StreamConsumed: The body was already iterated, and not kept by `aread`.
            StreamClosed: The response was closed, and its body was not kept by `aread`.
            RequestError: The connection failed while the body arrived (a `TransportError`), or the body doesn't match
                its `Content-Encoding` (`DecodingError`).
        """
        if self._content is None:
            self._content = b"".join([chunk async for chunk in self._aiter_raw()])
        return self._content

    async def save(self, destination: str | os.PathLike[str] | IO[bytes]) -> None:
        """
        Writes the body to an open binary file or a file path, as `StreamingResponse.save` does. The writes themselves
        are ordinary blocking file writes, which pause the event loop while they run.

        Raises:
            StreamConsumed: The body was already iterated, and not kept by `aread`.
            StreamClosed: The response was closed, and its body was not kept by `aread`.
            RequestError: The connection failed while the body arrived (a `TransportError`), or the body doesn't match
                its `Content-Encoding` (`DecodingError`).
            OSError: Writing the file failed.
        """
        if not isinstance(destination, str | os.PathLike):
            async for chunk in self.aiter_bytes():
                _write_all(destination, chunk)
            return
        with _replacing(Path(destination)) as file:
            async for chunk in self.aiter_bytes():
                file.write(chunk)

    async def aclose(self) -> None:
        """
        Releases the connection, leaving the rest of the body unread. A body `aread` kept stays readable. The release
        finishes even if this is cancelled, and closing again waits for it.

        Raises:
            TransportError: The connection failed while being released.
        """
        self._closed = True
        await self._release()

    async def _aiter_raw(self) -> AsyncIterator[bytes]:
        self._start()
        if self._content is not None:
            yield self._content
            return
        with transport_errors(self.request):
            async for chunk in self._chunks:
                if chunk:
                    yield chunk
                    self._check_open()


def _write_all(file: IO[bytes], chunk: bytes) -> None:
    """
    Writes all of `chunk` to a file whose `write` may take only part of it, as an unbuffered file's does, returning
    how much it took. A `write` that returns anything but such a count is taken to have written everything.
    """
    # A file-like object's `write` may return anything, whatever its annotation says.
    write = cast(Callable[[bytes], object], file.write)
    written = write(chunk)
    while isinstance(written, int) and 0 < written < len(chunk):
        chunk = chunk[written:]
        written = write(chunk)


def _rechunk(chunks: Iterator[bytes], chunk_size: int | None) -> Iterator[bytes]:
    if chunk_size is not None and chunk_size < 1:
        raise ValueError("chunk_size must be a positive number of bytes")
    if chunk_size is None:
        yield from chunks
        return
    buffer = bytearray()
    for chunk in chunks:
        buffer += chunk
        while len(buffer) >= chunk_size:
            yield bytes(buffer[:chunk_size])
            del buffer[:chunk_size]
    if buffer:
        yield bytes(buffer)


class _LineDecoder:
    """
    Decodes body chunks incrementally and splits them into lines, keeping a line that spans chunks whole. Only new text
    is scanned, and a partial line is kept in pieces, so a long line costs time in proportion to its length.
    """

    def __init__(self, headers: Headers) -> None:
        self._decoder = codecs.getincrementaldecoder(_charset(headers))(errors="replace")
        self._partial: list[str] = []
        self._held_cr = False

    def feed(self, chunk: bytes, *, final: bool = False) -> list[str]:
        text = self._decoder.decode(chunk, final)
        if self._held_cr:
            text, self._held_cr = "\r" + text, False
        # A trailing "\r" may be the first half of a "\r\n" split across chunks, so it waits for the next chunk.
        if not final and text.endswith("\r"):
            text, self._held_cr = text[:-1], True
        *lines, rest = _LINE_BREAK.split(text)
        if lines:
            lines[0] = "".join(self._partial) + lines[0]
            self._partial = []
        if rest:
            self._partial.append(rest)
        if final and self._partial:
            lines.append("".join(self._partial))
            self._partial = []
        return lines


def _charset(headers: Headers) -> str:
    message = Message()
    message["Content-Type"] = headers.get("Content-Type", "")
    charset = message.get_content_charset() or "utf-8"
    try:
        codec = codecs.lookup(charset)
    except LookupError:
        return "utf-8"
    # Codecs such as `base64` and `rot13` don't turn bytes into text; this is the flag `bytes.decode` checks.
    return codec.name if getattr(codec, "_is_text_encoding", True) else "utf-8"


@contextmanager
def _replacing(path: Path) -> Generator[IO[bytes], None, None]:
    """
    A new file beside `path` that replaces it when the block succeeds and is deleted when it fails. A new file gets
    the permissions a plain `open` would give, not the owner-only ones of `tempfile`; replacing a file keeps its
    permissions, so a private download stays private. The temporary file is owner-only until then, so the body is
    never readable more widely than the file it replaces.
    """
    try:
        existing: int | None = stat.S_IMODE(os.stat(path).st_mode)
    except FileNotFoundError:
        existing = None
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.part")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    file = os.fdopen(os.open(temporary, flags, 0o666 if existing is None else 0o600), "wb")
    try:
        if existing is not None:
            os.chmod(temporary, existing)
        with file:
            yield file
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
