from datetime import date
from enum import Enum
from typing import Annotated, Any
from urllib.parse import unquote, urlsplit
from uuid import UUID

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from pydantic import BaseModel

from httpdantic import ApiClient, BaseRequest, ConnectionPool, Form, Header, PreparedRequest, get, post


class Echo(BaseModel):
    path: str
    query: dict[str, list[str]]


def prepare(request: BaseRequest[Any]) -> PreparedRequest:
    with ConnectionPool() as pool:
        return ApiClient(pool, base_url="https://api.test").prepare(request)


@get("/echo/users/{user}/repos")
class ListRepos(BaseRequest[Echo]):
    user: str
    archived: bool = False


def test_a_route_fragment_is_dropped(base_url: str) -> None:
    @get("/echo/items#section")
    class Section(BaseRequest[Echo]):
        page: int

    with ConnectionPool() as pool:
        echo = ApiClient(pool, base_url=base_url).send(Section(page=2))
    assert (echo.path, echo.query) == ("/echo/items", {"page": ["2"]})


def test_path_parameters_after_a_semicolon_are_sent(base_url: str) -> None:
    @get("/echo/matrix;v=1/items;page=2")
    class GetMatrix(BaseRequest[Echo]):
        q: str

    with ConnectionPool() as pool:
        echo = ApiClient(pool, base_url=base_url).send(GetMatrix(q="x"))
    assert (echo.path, echo.query) == ("/echo/matrix;v=1/items;page=2", {"q": ["x"]})


@get("/items?active=true")
class ListActiveItems(BaseRequest[Echo]):
    page: int = 1


def test_query_fields_extend_a_query_in_the_url_template() -> None:
    assert prepare(ListActiveItems(page=2)).url == "https://api.test/items?active=true&page=2"


@get("/items/{item_id}")
class GetMaybeItem(BaseRequest[Echo]):
    item_id: int | None = None


def test_missing_path_value_is_rejected() -> None:
    with pytest.raises(ValueError, match=r"no value for URL template parameters \['item_id'\]"):
        prepare(GetMaybeItem())


@given(st.text())
@example(".")
@example("..")
@example("a/..")
@example("")
def test_a_path_value_stays_within_its_segment(user: str) -> None:
    segments = urlsplit(prepare(ListRepos(user=user)).url).path.split("/")
    assert segments[:3] == ["", "echo", "users"]
    assert segments[4:] == ["repos"]
    assert unquote(segments[3]) == user
    assert segments[3] not in (".", "..")  # A dot segment would be resolved by the server and send the request elsewhere.


@get("/items/{active}")
class ByActivity(BaseRequest[str]):
    active: bool


@get("/items")
class ListFiltered(BaseRequest[Echo]):
    flags: list[bool | None] = []
    where: dict[str, str] | None = None


def test_booleans_are_lowercase_in_the_path_and_query() -> None:
    assert prepare(ByActivity(active=True)).url == "https://api.test/items/true"
    assert prepare(ListFiltered(flags=[True, None, False])).url == "https://api.test/items?flags=true&flags=false"


@post("/items")
class AddFiltered(BaseRequest[Echo]):
    where: Annotated[dict[str, str] | None, Form()] = None
    trace: Annotated[dict[str, str] | None, Header()] = None


def test_structured_values_are_rejected_outside_a_json_body() -> None:
    with pytest.raises(TypeError, match=r"ListFiltered\.where is a query parameter"):
        prepare(ListFiltered(where={"category": "books"}))
    with pytest.raises(TypeError, match=r"AddFiltered\.where is a form parameter"):
        prepare(AddFiltered(where={"category": "books"}))
    with pytest.raises(TypeError, match=r"AddFiltered\.trace is a header parameter"):
        prepare(AddFiltered(trace={"id": "1"}))


class Color(Enum):
    RED = "red"


@get("/items")
class ListSince(BaseRequest[Echo]):
    since: date
    color: Color
    id: UUID


def test_values_are_sent_as_pydantic_serializes_them_to_json() -> None:
    request = ListSince(since=date(2027, 1, 1), color=Color.RED, id=UUID(int=1))
    assert prepare(request).url == f"https://api.test/items?since=2027-01-01&color=red&id={UUID(int=1)}"


@pytest.mark.parametrize(
    ("base_url", "route", "url"),
    [
        ("https://api.test/v1/", "/items", "https://api.test/v1/items"),
        ("https://api.test/v1", "items", "https://api.test/v1/items"),
        ("https://api.test/v1", "https://other.test/items", "https://other.test/items"),
        ("https://api.test/v1", "http://other.test/items", "http://other.test/items"),
    ],
)
def test_a_route_joins_the_base_url_unless_it_is_absolute(base_url: str, route: str, url: str) -> None:
    @get(route)
    class ListAnywhere(BaseRequest[Echo]):
        pass

    with ConnectionPool() as pool:
        assert ApiClient(pool, base_url=base_url).prepare(ListAnywhere()).url == url
