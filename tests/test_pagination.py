from itertools import chain
from typing import Self, TypeVar

import pytest
from conftest import NUMBERS
from pydantic import BaseModel

from httpdantic import (
    ApiClient,
    AsyncConnectionPool,
    BaseRequest,
    ConnectionPool,
    Endpoint,
    PaginatedEndpoint,
    PaginatedRequest,
    PoolT,
    Response,
    get,
)


class OffsetPage(BaseModel):
    total: int
    skip: int
    limit: int


class NumberPage(OffsetPage):
    numbers: list[int]


PageT = TypeVar("PageT", bound=OffsetPage)


class OffsetPaginated(PaginatedRequest[PageT]):
    """Pagination shared by every request whose response is an `OffsetPage`."""

    skip: int = 0
    limit: int = 3

    def next_request(self, page: PageT, response: Response) -> Self | None:
        skip = page.skip + page.limit
        return self.model_copy(update={"skip": skip}) if skip < page.total else None


@get("/numbers")
class ListNumbers(OffsetPaginated[NumberPage]):
    pass


@get("/numbers")
class ListLaterNumbers(OffsetPaginated[NumberPage]):
    skip: int = 4


@get("/numbers")
class ListNumberPages(PaginatedRequest[list[int]]):
    """A bare list in the body, so the next page is only in the `Link` header."""

    page: int = 1
    per_page: int = 3

    def next_request(self, page: list[int], response: Response) -> Self | None:
        if 'rel="next"' not in response.headers.get("link", ""):
            return None
        return self.model_copy(update={"page": self.page + 1})


@get("/json")
class GetJson(BaseRequest[dict[str, object]]):
    pass


class Numbers(ApiClient[PoolT]):
    list_numbers = Endpoint(ListNumbers)
    list_number_pages = Endpoint(ListNumberPages)
    get_json = Endpoint(GetJson)


def test_response_type_resolves_through_a_generic_base() -> None:
    assert ListNumbers.__response_model__ is NumberPage
    assert ListNumberPages.__response_model__ == list[int]


def test_paginate_follows_next_request_from_the_body(base_url: str) -> None:
    with ConnectionPool() as pool:
        pages = list(Numbers(pool, base_url=base_url).paginate(ListNumbers()))
    assert [page.skip for page in pages] == [0, 3, 6]
    assert list(chain.from_iterable(page.numbers for page in pages)) == NUMBERS


def test_requests_share_pagination_through_a_base_class(base_url: str) -> None:
    with ConnectionPool() as pool:
        pages = Numbers(pool, base_url=base_url).paginate(ListLaterNumbers(limit=2))
        assert [page.numbers for page in pages] == [[5, 6], [7]]


def test_paginate_follows_next_request_from_headers(base_url: str) -> None:
    with ConnectionPool() as pool:
        pages = list(Numbers(pool, base_url=base_url).paginate(ListNumberPages()))
    assert pages == [[1, 2, 3], [4, 5, 6], [7]]


def test_pages_are_fetched_as_iteration_reaches_them(base_url: str) -> None:
    with ConnectionPool() as pool:
        pages = Numbers(pool, base_url=base_url).paginate(ListNumberPages(per_page=1))
        assert next(pages) == [1]
        assert next(pages) == [2]


def test_paginated_endpoint_calls_one_page_or_paginates(base_url: str) -> None:
    assert isinstance(Numbers.list_numbers, PaginatedEndpoint)
    assert not isinstance(Numbers.get_json, PaginatedEndpoint)
    with ConnectionPool() as pool:
        numbers = Numbers(pool, base_url=base_url)
        assert numbers.list_numbers(limit=5).numbers == [1, 2, 3, 4, 5]
        assert [page.numbers for page in numbers.list_numbers.paginate(limit=5)] == [[1, 2, 3, 4, 5], [6, 7]]
        assert not hasattr(numbers.get_json, "paginate")


@pytest.mark.anyio
async def test_paginate_async(base_url: str) -> None:
    async with AsyncConnectionPool() as pool:
        numbers = Numbers(pool, base_url=base_url)
        assert (await numbers.list_numbers()).numbers == [1, 2, 3]
        assert [page async for page in numbers.paginate(ListNumberPages())] == [[1, 2, 3], [4, 5, 6], [7]]
        assert [page.skip async for page in numbers.list_numbers.paginate()] == [0, 3, 6]


def test_next_request_is_required() -> None:
    @get("/numbers")
    class Unfinished(PaginatedRequest[list[int]]):
        pass

    with pytest.raises(TypeError, match="abstract"):
        Unfinished()  # type: ignore[abstract]  # pyright: ignore[reportAbstractUsage]  # ty: ignore[abstract-class-instantiation]


def test_endpoints_take_only_request_classes() -> None:
    def list_small_pages(*, limit: int = 2) -> ListNumbers:
        return ListNumbers(limit=limit)

    with pytest.raises(TypeError, match="Endpoint takes a request class"):
        Endpoint(list_small_pages)
