from collections.abc import AsyncIterator, Coroutine, Iterator
from typing import Any, Self, TypeVar, assert_type

from pydantic import BaseModel

from httpdantic import (
    ApiClient,
    AsyncBoundPaginatedEndpoint,
    AsyncConnectionPool,
    BaseRequest,
    BoundPaginatedEndpoint,
    ConnectionPool,
    Endpoint,
    PaginatedEndpoint,
    PaginatedRequest,
    PoolT,
    Response,
    get,
)


class Page(BaseModel):
    total: int
    skip: int


class ItemPage(Page):
    items: list[str]


PageT = TypeVar("PageT", bound=Page)


class Paged(PaginatedRequest[PageT]):
    skip: int = 0

    def next_request(self, page: PageT, response: Response) -> Self | None:
        return self.model_copy(update={"skip": page.skip + 1}) if page.skip + 1 < page.total else None


@get("/items")
class ListItems(Paged[ItemPage]):
    query: str


@get("/item")
class GetItem(BaseRequest[str]):
    pass


class Shop(ApiClient[PoolT]):
    list_items = Endpoint(ListItems)
    get_item = Endpoint(GetItem)


def endpoint_kinds() -> None:
    paginated: PaginatedEndpoint[..., ItemPage] = Shop.list_items
    plain: Endpoint[..., str] = Shop.get_item
    not_paginated: PaginatedEndpoint[..., str] = Shop.get_item  # type: ignore[assignment]  # pyright: ignore[reportAssignmentType]  # ty: ignore[invalid-assignment]
    del paginated, plain, not_paginated


def sync_pagination(shop: Shop[ConnectionPool]) -> None:
    bound: BoundPaginatedEndpoint[..., ItemPage] = shop.list_items
    del bound
    assert_type(shop.list_items(query="a"), ItemPage)
    assert_type(shop.list_items.paginate(query="a", skip=2), Iterator[ItemPage])
    assert_type(shop.paginate(ListItems(query="a")), Iterator[ItemPage])


def async_pagination(shop: Shop[AsyncConnectionPool]) -> None:
    bound: AsyncBoundPaginatedEndpoint[..., ItemPage] = shop.list_items
    del bound
    assert_type(shop.list_items(query="a"), Coroutine[Any, Any, ItemPage])  # type: ignore[unused-coroutine]  # pyright: ignore[reportUnusedCoroutine]
    assert_type(shop.list_items.paginate(query="a"), AsyncIterator[ItemPage])
    assert_type(shop.paginate(ListItems(query="a")), AsyncIterator[ItemPage])


def only_paginated_requests_paginate(shop: Shop[ConnectionPool]) -> None:
    shop.paginate(GetItem())  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[no-matching-overload]
    shop.get_item.paginate()  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]  # ty: ignore[missing-attribute]


def paginate_checks_parameters(shop: Shop[ConnectionPool]) -> None:
    shop.list_items.paginate(query=1)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


class AcceptsAnyPage(PaginatedRequest[ItemPage]):
    def next_request(self, page: Page, response: Response) -> Self | None:
        return None


class WrongReturn(PaginatedRequest[ItemPage]):
    def next_request(self, page: ItemPage, response: Response) -> GetItem | None:  # type: ignore[override]  # pyright: ignore[reportIncompatibleMethodOverride]  # ty: ignore[incompatible-method-override]
        return None
