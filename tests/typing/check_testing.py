from collections.abc import Coroutine
from typing import Any, assert_type

from pydantic import BaseModel

from httpdantic import ApiClient, BaseRequest, Endpoint, PoolT, PreparedRequest, Response, get
from httpdantic.testing import AsyncMockPool, MockPool


class Product(BaseModel):
    id: int


@get("/products/{id}")
class GetProduct(BaseRequest[Product]):
    id: int


class Shop(ApiClient[PoolT]):
    get_product = Endpoint(GetProduct)


def answer(request: PreparedRequest) -> Response:
    return Response(status_code=200, body=b'{"id": 1}')


async def answer_later(request: PreparedRequest) -> Response:
    return answer(request)


# A mock pool is a connection pool, so a client over one types exactly like a client over the real pool.
assert_type(Shop(MockPool(answer)).get_product(id=1), Product)
assert_type(Shop(MockPool(answer)).send(GetProduct(id=1)), Product)
_pending = assert_type(Shop(AsyncMockPool(answer)).get_product(id=1), Coroutine[Any, Any, Product])
_pending_send = assert_type(Shop(AsyncMockPool(answer_later)).send(GetProduct(id=1)), Coroutine[Any, Any, Product])

MockPool(answer_later)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
