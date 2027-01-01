import json

import httpcore2
import pytest
from pydantic import BaseModel

from httpdantic import (
    ApiClient,
    BaseRequest,
    ConnectError,
    Endpoint,
    HTTPStatusError,
    PoolT,
    PreparedRequest,
    ReadTimeout,
    Response,
    Timeout,
    get,
    post,
)
from httpdantic.auth import BearerAuth
from httpdantic.retry import RetryPolicy, exponential, retry_if_exception_type
from httpdantic.testing import AsyncMockPool, MockPool


class Product(BaseModel):
    id: int
    title: str


@get("/products/{id}")
class GetProduct(BaseRequest[Product]):
    id: int


@post("/products/add")
class AddProduct(BaseRequest[Product]):
    title: str


class Shop(ApiClient[PoolT]):
    base_url = "https://shop.test"
    get_product = Endpoint(GetProduct)
    add_product = Endpoint(AddProduct)


def product(request: PreparedRequest) -> Response:
    if request.method == "POST":
        title = json.loads(request.body or b"{}")["title"]
        return Response(status_code=201, body=json.dumps({"id": 7, "title": title}).encode())
    product_id = int(request.url.rsplit("/", 1)[-1])
    if product_id == 404:
        return Response(status_code=404, body=b'{"message": "not found"}')
    return Response(
        status_code=200, headers={"Content-Type": "application/json"}, body=f'{{"id": {product_id}, "title": "x"}}'.encode()
    )


def test_mock_pool_answers_from_the_handler() -> None:
    sent: list[PreparedRequest] = []

    def handler(request: PreparedRequest) -> Response:
        sent.append(request)
        return product(request)

    with MockPool(handler) as pool:
        shop = Shop(pool, auth=BearerAuth("t"), timeout=Timeout(3, read=9))
        assert shop.get_product(id=1) == Product(id=1, title="x")
        assert shop.add_product(title="lamp") == Product(id=7, title="lamp")
        with pytest.raises(HTTPStatusError, match="404"):
            shop.get_product(id=404)
    first, second = sent[:2]
    assert (first.method, first.url, first.body) == ("GET", "https://shop.test/products/1", None)
    assert dict(first.headers)["Authorization"] == "Bearer t"
    assert first.timeout == Timeout(3, read=9)
    assert (second.method, json.loads(second.body or b"")) == ("POST", {"title": "lamp"})


def test_handler_failures_are_transport_errors() -> None:
    attempts: list[str] = []

    def flaky(request: PreparedRequest) -> Response:
        attempts.append(request.url)
        if len(attempts) == 1:
            raise httpcore2.ReadTimeout("slow")
        if len(attempts) == 2:
            raise ConnectError("refused", request)
        return product(request)

    retry: RetryPolicy = {retry_if_exception_type(ReadTimeout, ConnectError): exponential(multiplier=0)}
    with MockPool(flaky) as pool:
        assert Shop(pool, retry=retry).get_product(id=2) == Product(id=2, title="x")
    assert len(attempts) == 3


@pytest.mark.anyio
async def test_async_mock_pool_takes_plain_and_coroutine_handlers() -> None:
    async def later(request: PreparedRequest) -> Response:
        return product(request)

    for handler in (product, later):
        async with AsyncMockPool(handler) as pool:
            shop = Shop(pool)
            assert await shop.get_product(id=3) == Product(id=3, title="x")
            assert await shop.add_product(title="desk") == Product(id=7, title="desk")
