import io
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import assert_type

from httpdantic import (
    ApiClient,
    AsyncConnectionPool,
    AsyncStreamingResponse,
    BaseRequest,
    ConnectionPool,
    Endpoint,
    PoolT,
    StreamingResponse,
    get,
)


@get("/reports/{id}")
class GetReport(BaseRequest[bytes]):
    id: int


class Reports(ApiClient[PoolT]):
    base_url = "https://api.example.com"

    get_report = Endpoint(GetReport)


def sync_streams(reports: Reports[ConnectionPool]) -> None:
    assert_type(reports.get_report(id=1), bytes)
    with reports.get_report.stream(id=1) as response:
        assert_type(response, StreamingResponse)
        assert_type(response.status_code, int)
        assert_type(response.content_length, int | None)
        assert_type(response.iter_bytes(chunk_size=1024), Iterator[bytes])
        assert_type(response.iter_lines(), Iterator[str])
        assert_type(response.read(), bytes)
        response.save("report.pdf")
        response.save(Path("report.pdf"))
        response.save(io.BytesIO())
        response.save(1)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    with reports.stream(GetReport(id=1)) as response:
        assert_type(response, StreamingResponse)
    reports.get_report.stream()  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]  # ty: ignore[missing-argument]


async def async_streams(reports: Reports[AsyncConnectionPool]) -> None:
    assert_type(await reports.get_report(id=1), bytes)
    async with reports.get_report.stream(id=1) as response:
        assert_type(response, AsyncStreamingResponse)
        assert_type(response.aiter_bytes(), AsyncIterator[bytes])
        assert_type(response.aiter_lines(), AsyncIterator[str])
        assert_type(await response.aread(), bytes)
        await response.save("report.pdf")
    async with reports.stream(GetReport(id=1)) as response:
        assert_type(response, AsyncStreamingResponse)


def sync_streams_need_with(reports: Reports[ConnectionPool]) -> None:
    reports.get_report.stream(id=1).read()  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]  # ty: ignore[missing-attribute]


async def async_streams_need_async_with(reports: Reports[AsyncConnectionPool]) -> None:
    with reports.get_report.stream(id=1):  # type: ignore[attr-defined]  # pyright: ignore[reportGeneralTypeIssues]  # ty: ignore[invalid-context-manager]
        pass
