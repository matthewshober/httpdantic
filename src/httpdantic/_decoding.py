import importlib
import sys
import zlib
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any, Protocol

from ._exceptions import DecodingError
from ._models import Headers, PreparedRequest


class _Decoder(Protocol):
    def decode(self, data: bytes) -> bytes: ...

    def flush(self) -> bytes: ...


class _ZlibDecoder:
    """
    Decodes a zlib-family stream, raising if the body ends before the stream does. A gzip body may hold several
    members one after another, and each is decoded.
    """

    def __init__(self, wbits: int, *, members: bool = False) -> None:
        self._wbits = wbits
        self._members = members
        self._decompressor = zlib.decompressobj(wbits)
        self._started = False

    def decode(self, data: bytes) -> bytes:
        output: list[bytes] = []
        self._started = self._started or bool(data)
        while data:
            if self._decompressor.eof:
                if not self._members:
                    raise zlib.error("the body continues after the end of its compressed stream")
                self._decompressor = zlib.decompressobj(self._wbits)
            output.append(self._decompressor.decompress(data))
            data = self._decompressor.unused_data if self._decompressor.eof else b""
        return b"".join(output)

    def flush(self) -> bytes:
        rest = self._decompressor.flush()
        if self._started and not self._decompressor.eof:
            raise zlib.error("the body ended partway through its compressed stream")
        return rest


def _gzip_decoder() -> _ZlibDecoder:
    return _ZlibDecoder(zlib.MAX_WBITS | 16, members=True)


class _DeflateDecoder:
    """
    `deflate` is meant to be zlib-wrapped, but some servers send a raw deflate stream, so a body that doesn't start
    with a zlib header is read as raw deflate. The header is two bytes, held back until both have arrived.
    """

    def __init__(self) -> None:
        self._head = b""
        self._decoder: _ZlibDecoder | None = None

    def decode(self, data: bytes) -> bytes:
        if self._decoder is None:
            self._head += data
            if len(self._head) < 2:
                return b""
            first, second = self._head[0], self._head[1]
            wrapped = first & 0x0F == 8 and (first << 8 | second) % 31 == 0
            self._decoder = _ZlibDecoder(zlib.MAX_WBITS if wrapped else -zlib.MAX_WBITS)
            data, self._head = self._head, b""
        return self._decoder.decode(data)

    def flush(self) -> bytes:
        if self._decoder is None:
            if self._head:
                raise zlib.error("the body ended partway through its compressed stream")
            return b""
        return self._decoder.flush()


_decoding_errors: list[type[Exception]] = [zlib.error]
_DECODERS: dict[str, Callable[[], _Decoder]] = {"gzip": _gzip_decoder, "deflate": _DeflateDecoder}

if sys.version_info >= (3, 14):
    try:
        from compression import zstd
    except ImportError:  # Python built without its optional `_zstd` extension: leave zstd out.
        pass
    else:

        class _ZstdDecoder:
            """Decodes every zstd frame in the body, not only the first."""

            def __init__(self) -> None:
                self._decompressor = zstd.ZstdDecompressor()
                self._started = False

            def decode(self, data: bytes) -> bytes:
                output: list[bytes] = []
                self._started = self._started or bool(data)
                while data:
                    if self._decompressor.eof:
                        self._decompressor = zstd.ZstdDecompressor()
                    output.append(self._decompressor.decompress(data))
                    data = self._decompressor.unused_data if self._decompressor.eof else b""
                return b"".join(output)

            def flush(self) -> bytes:
                if self._started and not self._decompressor.eof:
                    raise zstd.ZstdError("the zstd body ended partway through a frame")
                return b""

        _decoding_errors.append(zstd.ZstdError)
        _DECODERS["zstd"] = _ZstdDecoder

try:
    # The optional `brotli` package has no type information.
    brotli: Any = importlib.import_module("brotli")
except ImportError:
    pass
else:

    class _BrotliDecoder:
        def __init__(self) -> None:
            self._decompressor: Any = brotli.Decompressor()
            self._started = False

        def decode(self, data: bytes) -> bytes:
            self._started = self._started or bool(data)
            decoded: bytes = self._decompressor.process(data)
            return decoded

        def flush(self) -> bytes:
            if self._started and not self._decompressor.is_finished():
                raise brotli.error("the body ended partway through its compressed stream")
            return b""

    _decoding_errors.append(brotli.error)
    _DECODERS["br"] = _BrotliDecoder

_DECODING_ERRORS = tuple(_decoding_errors)

ACCEPT_ENCODING = ", ".join(_DECODERS)
"""The `Accept-Encoding` header value naming every encoding httpdantic can decode."""


class ContentDecoder:
    """
    Decodes a body by its `Content-Encoding`, undoing the encodings in reverse order. A body with an encoding
    httpdantic can't decode is left as it is, since undoing only some of its encodings would give neither form.
    """

    def __init__(self, headers: Headers, request: PreparedRequest) -> None:
        encodings = [name.strip().lower() for name in headers.get("Content-Encoding", "").split(",")]
        encodings = [name for name in encodings if name and name != "identity"]
        self._decoders = (
            [_DECODERS[name]() for name in reversed(encodings)] if all(name in _DECODERS for name in encodings) else []
        )
        self._request = request

    def decode(self, data: bytes) -> bytes:
        try:
            for decoder in self._decoders:
                data = decoder.decode(data)
        except _DECODING_ERRORS as error:
            raise DecodingError(f"could not decode the response body: {error}", self._request) from error
        return data

    def flush(self) -> bytes:
        data = b""
        try:
            for decoder in self._decoders:
                data = decoder.decode(data) + decoder.flush()
        except _DECODING_ERRORS as error:
            raise DecodingError(f"could not decode the response body: {error}", self._request) from error
        return data


def decode_body(content: bytes, headers: Headers, request: PreparedRequest) -> bytes:
    decoder = ContentDecoder(headers, request)
    return decoder.decode(content) + decoder.flush()


def decode_chunks(chunks: Iterator[bytes], headers: Headers, request: PreparedRequest) -> Iterator[bytes]:
    decoder = ContentDecoder(headers, request)
    for chunk in chunks:
        if decoded := decoder.decode(chunk):
            yield decoded
    if rest := decoder.flush():
        yield rest


async def adecode_chunks(chunks: AsyncIterator[bytes], headers: Headers, request: PreparedRequest) -> AsyncIterator[bytes]:
    decoder = ContentDecoder(headers, request)
    async for chunk in chunks:
        if decoded := decoder.decode(chunk):
            yield decoded
    if rest := decoder.flush():
        yield rest
