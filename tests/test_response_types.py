import sys
from typing import Any, Generic, TypeVar

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from httpdantic import (
    ApiClient,
    AsyncConnectionPool,
    BaseRequest,
    ConnectionPool,
    HTTPStatusError,
    PreparedRequest,
    Response,
    delete,
    get,
)
from httpdantic.testing import MockPool


class Repo(BaseModel):
    name: str


@get("/json")
class GetRepo(BaseRequest[Repo]):
    pass


@get("/text")
class GetText(BaseRequest):
    pass


@get("/missing")
class GetMissing(BaseRequest[Repo]):
    pass


# The type parameter is recorded at runtime, so `send` knows what to validate the body into.


def test_response_model_recorded_from_type_parameter() -> None:
    class GetMoreRepo(GetRepo):
        page: int = 1

    assert GetRepo.__response_model__ is Repo
    assert GetText.__response_model__ is Response
    assert (GetMoreRepo.__method__, GetMoreRepo.__response_model__) == ("GET", Repo)


ItemT = TypeVar("ItemT")


class Paged(BaseModel, Generic[ItemT]):
    items: list[ItemT]


class ListPaged(BaseRequest[Paged[ItemT]]):
    pass


@get("/items")
class ListRepos(ListPaged[Repo]):
    pass


def test_generic_response_models_resolve_through_intermediate_classes() -> None:
    assert ListRepos.__response_model__ is Paged[Repo]
    page = TypeAdapter(ListRepos.__response_model__).validate_json(b'{"items": [{"name": "a"}]}')
    assert isinstance(page.items[0], Repo)


class Fetch(BaseRequest[ItemT]):
    pass


@get("/anything")
class FetchAnything(Fetch):  # type: ignore[type-arg]  # pyright: ignore[reportMissingTypeArgument]
    pass


def test_a_type_variable_without_a_default_leaves_the_raw_response() -> None:
    assert FetchAnything.__response_model__ is Response


@get("/later")
class GetLater(BaseRequest["Later"]):
    pass


@get("/laters")
class GetLaters(BaseRequest[list["Later"]]):
    pass


class Later(BaseModel):
    name: str


def test_forward_references_in_the_response_type_resolve_in_the_declaring_module() -> None:
    def answer(request: PreparedRequest) -> Response:
        return Response(status_code=200, body=b'[{"name": "a"}]' if request.url.endswith("laters") else b'{"name": "a"}')

    client = ApiClient(MockPool(answer), base_url="https://api.test")
    assert client.send(GetLater()) == Later(name="a")
    assert client.send(GetLaters()) == [Later(name="a")]


@pytest.mark.skipif(sys.version_info < (3, 13), reason="type parameter defaults need Python 3.13")
def test_type_parameter_defaults_may_name_classes_defined_later() -> None:
    namespace: dict[str, Any] = {"BaseModel": BaseModel, "BaseRequest": BaseRequest}
    # Run as source so this module still parses on Python 3.11 and 3.12.
    exec(
        "class Fetch[T = Product](BaseRequest[T]): ...\nclass Product(BaseModel):\n    name: str\n",
        namespace,
    )
    fetch = namespace["Fetch"]
    assert (fetch.__response_model__, fetch[int].__response_model__) == (namespace["Product"], int)


# Sending validates a 2xx body into the response type and raises for anything else.


@pytest.mark.anyio
async def test_send_returns_the_parsed_body(base_url: str) -> None:
    with ConnectionPool() as pool:
        assert ApiClient(pool, base_url=base_url).send(GetRepo()) == Repo(name="httpdantic")
    async with AsyncConnectionPool() as async_pool:
        assert await ApiClient(async_pool, base_url=base_url).send(GetRepo()) == Repo(name="httpdantic")


def test_without_response_type_returns_raw_response(base_url: str) -> None:
    with ConnectionPool() as pool:
        response = ApiClient(pool, base_url=base_url).send(GetText())
    assert (response.status_code, response.body, response.headers["Content-Type"]) == (200, b"hello", "text/plain")


def test_a_300_is_not_a_success() -> None:
    with pytest.raises(HTTPStatusError):
        ApiClient(MockPool(lambda request: Response(status_code=300)), base_url="https://api.test").send(GetRepo())


@pytest.mark.parametrize("status", [200, 204])
def test_an_empty_body_is_none(status: int) -> None:
    @delete("/items/{id}")
    class DeleteItem(BaseRequest[None]):
        id: int

    @get("/items/{id}")
    class MaybeItem(BaseRequest[Repo | None]):
        id: int

    @get("/items/{id}")
    class GetItem(BaseRequest[Repo]):
        id: int

    client = ApiClient(MockPool(lambda request: Response(status_code=status)), base_url="https://api.test")
    assert client.send(DeleteItem(id=1)) is None
    assert client.send(MaybeItem(id=1)) is None
    with pytest.raises(ValidationError):
        client.send(GetItem(id=1))


@pytest.mark.anyio
async def test_non_2xx_raises_with_response(base_url: str) -> None:
    request = GetMissing()
    with ConnectionPool() as pool, pytest.raises(HTTPStatusError) as raised:
        ApiClient(pool, base_url=base_url).send(request)
    assert raised.value.request is request
    assert raised.value.response.status_code == 404
    assert raised.value.response.body == b'{"message": "Not Found"}'
    assert str(raised.value) == f'GET {base_url}/missing returned 404: {{"message": "Not Found"}}'
    async with AsyncConnectionPool() as async_pool:
        with pytest.raises(HTTPStatusError):
            await ApiClient(async_pool, base_url=base_url).send(GetMissing())
