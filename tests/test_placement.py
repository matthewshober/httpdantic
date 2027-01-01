import json
import sys
from typing import Annotated, Any, TypeVar

import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from typing_extensions import TypeAliasType

from httpdantic import (
    ApiClient,
    BaseRequest,
    Body,
    ConnectionPool,
    Form,
    Header,
    Path,
    PreparedRequest,
    Query,
    delete,
    get,
    patch,
    post,
    put,
)


class Echo(BaseModel):
    method: str
    path: str
    query: dict[str, list[str]]
    content_type: str | None
    authorization: str | None
    headers: dict[str, str]
    body: Any


def send(request: BaseRequest[Echo], base_url: str, **headers: str) -> Echo:
    """What the local server received for `request`."""
    with ConnectionPool() as pool:
        return ApiClient(pool, base_url=base_url, headers=headers).send(request)


def prepare(request: BaseRequest[Any]) -> PreparedRequest:
    with ConnectionPool() as pool:
        return ApiClient(pool, base_url="https://api.test").prepare(request)


# Fields without markers: template names fill the path, the rest go in the query of a bodyless method and the body
# of any other.


@get("/echo/users/{user}/repos")
class ListRepos(BaseRequest[Echo]):
    user: str
    per_page: int | None = None
    archived: bool = False
    labels: list[str] = []


@post("/echo/users/{user}/repos")
class CreateRepo(BaseRequest[Echo]):
    user: str
    name: str
    private: bool = False


@put("/echo/repos/{name}")
class ReplaceRepo(BaseRequest[Echo]):
    name: str
    description: str


@patch("/echo/repos/{name}")
class UpdateRepo(BaseRequest[Echo]):
    name: str
    description: str | None = None


@delete("/echo/repos/{name}")
class DeleteRepo(BaseRequest[Echo]):
    name: str


def test_get_sends_path_and_query(base_url: str) -> None:
    echo = send(ListRepos(user="a b/c", archived=True, labels=["x", "y"]), base_url)
    assert echo.method == "GET"
    assert echo.path == "/echo/users/a%20b%2Fc/repos"
    assert echo.query == {"archived": ["true"], "labels": ["x", "y"]}
    assert echo.body is None


@pytest.mark.parametrize(
    ("request_model", "method", "path", "body"),
    [
        (CreateRepo(user="octocat", name="hello"), "POST", "/echo/users/octocat/repos", {"name": "hello", "private": False}),
        (ReplaceRepo(name="hello", description="d"), "PUT", "/echo/repos/hello", {"description": "d"}),
        (UpdateRepo(name="hello", description="d"), "PATCH", "/echo/repos/hello", {"description": "d"}),
    ],
)
def test_body_methods_send_json(
    base_url: str, request_model: BaseRequest[Echo], method: str, path: str, body: dict[str, Any]
) -> None:
    echo = send(request_model, base_url)
    assert (echo.method, echo.path, echo.content_type, echo.body, echo.query) == (method, path, "application/json", body, {})


def test_delete_sends_no_body(base_url: str) -> None:
    echo = send(DeleteRepo(name="hello"), base_url)
    assert (echo.method, echo.path, echo.body) == ("DELETE", "/echo/repos/hello", None)


def test_none_fields_are_left_out_of_json_bodies(base_url: str) -> None:
    echo = send(UpdateRepo(name="hello"), base_url)
    assert (echo.content_type, echo.body) == (None, None)


@post("/echo/login")
class LogIn(BaseRequest[Echo]):
    username: Annotated[str, Form()]
    remember: bool = False
    scopes: list[str] = []
    note: str | None = None


def test_a_form_field_makes_the_body_a_form(base_url: str) -> None:
    echo = send(LogIn(username="octo cat", remember=True, scopes=["repo", "user"]), base_url)
    assert (echo.content_type, echo.body) == (
        "application/x-www-form-urlencoded",
        {"username": ["octo cat"], "remember": ["true"], "scopes": ["repo", "user"]},
    )


@post("/echo/login", body="form")
class LogInWithoutMarkers(BaseRequest[Echo]):
    username: str
    remember: bool = False
    client_version: Annotated[str, Header()] = "1"


def test_a_route_can_make_the_body_a_form_for_its_subclasses_too(base_url: str) -> None:
    class LogInAgain(LogInWithoutMarkers):
        pass

    echo = send(LogInAgain(username="octocat"), base_url)
    assert (echo.content_type, echo.body) == (
        "application/x-www-form-urlencoded",
        {"username": ["octocat"], "remember": ["false"]},
    )
    assert echo.headers["client-version"] == "1"


# Markers place a field explicitly, and wire names come from a marker's alias, else Pydantic's serialization alias.


@post("/echo/orgs/{org}/search")
class Search(BaseRequest[Echo]):
    organization: Annotated[str, Path(alias="org")]
    page: Annotated[int, Query()] = 1
    per_page: Annotated[int, Query(alias="per-page")] = 30
    request_id: Annotated[str | None, Header()] = None
    api_version: Annotated[str, Header(alias="X-GitHub-Api-Version")] = "2022-11-28"
    accept: Annotated[str, Header()] = "application/json"
    features: Annotated[list[str | bool | None], Header(alias="X-Features")] = ["a", None, True]
    query: str


def test_markers_place_fields(base_url: str) -> None:
    with ConnectionPool() as pool:
        client = ApiClient(pool, base_url=base_url, headers={"Accept": "text/plain", "X-Client": "client"})
        echo = client.send(Search(organization="python", page=2, request_id="abc", query="typing"))
        override = client.send(Search(organization="python", query="typing"), headers={"Accept": "application/xml"})
    assert (echo.method, echo.path, echo.query) == ("POST", "/echo/orgs/python/search", {"page": ["2"], "per-page": ["30"]})
    assert echo.body == {"query": "typing"}
    assert {name: echo.headers[name] for name in ("request-id", "x-github-api-version", "accept", "x-client", "x-features")} == {
        "request-id": "abc",
        "x-github-api-version": "2022-11-28",
        "accept": "application/json",
        "x-client": "client",
        "x-features": "a, true",
    }
    assert "request-id" not in override.headers
    assert override.headers["accept"] == "application/xml"


@delete("/echo/repos/{name}")
class DeleteRepoWithReason(BaseRequest[Echo]):
    name: str
    reason: Annotated[str, Body()]
    force: bool = False


def test_body_marker_sends_a_body_for_bodyless_methods(base_url: str) -> None:
    echo = send(DeleteRepoWithReason(name="hello", reason="spam"), base_url)
    assert (echo.path, echo.query, echo.body) == ("/echo/repos/hello", {"force": ["false"]}, {"reason": "spam"})


@post("/echo/items/{item_id}")
class RenameItem(BaseRequest[Echo]):
    item_id: int = Field(serialization_alias="itemId")
    new_name: str = Field(serialization_alias="newName")
    dry_run: Annotated[bool, Query(alias="dry-run")] = Field(default=False, serialization_alias="ignored")


def test_pydantic_serialization_aliases_name_fields_on_the_wire(base_url: str) -> None:
    echo = send(RenameItem(item_id=7, new_name="x"), base_url)
    assert (echo.path, echo.query, echo.body) == ("/echo/items/7", {"dry-run": ["false"]}, {"newName": "x"})


class Item(BaseModel):
    item_name: str = Field(serialization_alias="itemName")


@post("/items")
class AddItem(BaseRequest[Echo]):
    model_config = ConfigDict(serialize_by_alias=True)

    secret: str = Field(default="hidden", exclude=True)
    item: Item
    note: str = Field(serialization_alias="itemNote")


def test_body_follows_serialization_aliases_and_exclusions() -> None:
    prepared = prepare(AddItem(item=Item(item_name="widget"), note="n"))
    assert json.loads(prepared.body or b"") == {"item": {"itemName": "widget"}, "itemNote": "n"}


@get("/items")
class ListWithUnderscoreHeader(BaseRequest[Echo]):
    x_api_key: Annotated[str, Header(alias="x_api_key")]
    x_trace_id: Annotated[str, Header()]


def test_explicit_header_aliases_are_kept() -> None:
    headers = dict(prepare(ListWithUnderscoreHeader(x_api_key="k", x_trace_id="t")).headers)
    assert (headers["x_api_key"], headers["x-trace-id"]) == ("k", "t")


ApiToken = TypeAliasType("ApiToken", Annotated[str, Header(alias="X-API-Key")])
TagT = TypeVar("TagT")
Tagged = TypeAliasType("Tagged", Annotated[TagT, Header()], type_params=(TagT,))


@get("/items")
class ListWithTokens(BaseRequest[Echo]):
    token: ApiToken
    tag: Tagged[str] = "t"
    trace: Annotated[str, Header(alias="X-Trace")] | None = None
    api_key: str = "public"
    secret: Annotated[str, Header()] = Field(default="s3cret", serialization_alias="api_key")


def test_markers_inside_type_aliases_and_unions_place_fields() -> None:
    prepared = prepare(ListWithTokens(token="t", trace="x"))
    headers = dict(prepared.headers)
    assert (headers["X-API-Key"], headers["tag"], headers["X-Trace"]) == ("t", "t", "x")
    assert prepared.url == "https://api.test/items?api_key=public"  # The header's alias doesn't leak into the query.
    assert headers["api_key"] == "s3cret"


@pytest.mark.skipif(sys.version_info < (3, 12), reason="the `type` statement needs Python 3.12")
def test_markers_inside_type_statements_place_fields() -> None:
    namespace: dict[str, Any] = {"Annotated": Annotated, "Header": Header, "BaseRequest": BaseRequest, "Echo": Echo}
    # Run as source so this module still parses on Python 3.11.
    exec(
        'type Token = Annotated[str, Header(alias="X-Token")]\n'
        "class ListWithStatementToken(BaseRequest[Echo]):\n"
        "    token: Token\n",
        namespace,
    )
    request_class = get("/items")(namespace["ListWithStatementToken"])
    assert dict(prepare(request_class(token="t")).headers)["X-Token"] == "t"


@patch("/items/{item_id}")
class MergePatchItem(BaseRequest[Echo]):
    item_id: int
    name: str
    content_type: Annotated[str, Header()] = "application/merge-patch+json"


def test_content_type_header_field_overrides_the_body_type() -> None:
    headers = prepare(MergePatchItem(item_id=1, name="x")).headers
    assert [value for name, value in headers if name.lower() == "content-type"] == ["application/merge-patch+json"]


# The route decorator rejects a class whose fields it can't place, and the model rejects fields it doesn't have.


def test_route_rejects_fields_it_cannot_place() -> None:
    with pytest.raises(TypeError, match=r"\['owner'\]"):

        @get("/repos/{owner}/{name}")
        class GetRepo(BaseRequest[Echo]):
            name: str

    with pytest.raises(TypeError, match=r"path fields \['user'\] that the URL template '/x' doesn't use"):

        @get("/x")
        class UnusedPath(BaseRequest):
            user: Annotated[str, Path()]

    with pytest.raises(TypeError, match=r"no path fields for URL template parameters \['user'\]"):

        @get("/users/{user}")
        class QueryInTemplate(BaseRequest):
            user: Annotated[str, Query()]

    with pytest.raises(TypeError, match=r"has Body\(\) fields \['b'\] in a form body"):

        @post("/x")
        class Mixed(BaseRequest):
            a: Annotated[str, Form()]
            b: Annotated[str, Body()]

    with pytest.raises(TypeError, match=r"has Body\(\) fields \['b'\] in a form body"):

        @post("/x", body="form")
        class FormWithJson(BaseRequest):
            a: str
            b: Annotated[str, Body()]

    with pytest.raises(TypeError, match=r"has Form\(\) fields \['a'\] in a json body"):

        @post("/x", body="json")
        class JsonWithForm(BaseRequest):
            a: Annotated[str, Form()]


def test_route_rejects_fields_that_collide_or_disagree() -> None:
    with pytest.raises(TypeError, match=r"Twice.a and Twice.b are both the query parameter 'key'"):

        @get("/items")
        class Twice(BaseRequest[Echo]):
            a: Annotated[str, Query(alias="key")]
            b: Annotated[str, Query(alias="key")]

    with pytest.raises(TypeError, match=r"x_trace and Headers.trace are both the header parameter 'X-Trace'"):

        @get("/items")
        class Headers(BaseRequest[Echo]):
            x_trace: Annotated[str, Header()]
            trace: Annotated[str, Header(alias="X-Trace")]

    with pytest.raises(TypeError, match=r"Torn.value has markers that place it differently"):

        @get("/items")
        class Torn(BaseRequest[Echo]):
            value: Annotated[str, Query(), Header()]

    with pytest.raises(TypeError, match=r"Nested.value has markers that place it differently"):

        @get("/items")
        class Nested(BaseRequest[Echo]):
            value: Annotated[Annotated[str, Header()] | None, Query()] = None

    with pytest.raises(TypeError, match=r"Members.value has markers that place it differently"):

        @get("/items")
        class Members(BaseRequest[Echo]):
            value: Annotated[str, Header()] | Annotated[int, Query()]

    @get("/items")
    class SameNameElsewhere(BaseRequest[Echo]):
        key: Annotated[str, Query()]
        header_key: Annotated[str, Header(alias="key")]


def test_unknown_fields_are_rejected() -> None:
    with pytest.raises(ValidationError, match="per_pgae"):
        ListRepos(user="u", per_pgae=5)  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]  # ty: ignore[unknown-argument]
    with pytest.raises(ValidationError, match="auth"):
        ListRepos.model_validate({"user": "u", "auth": None})


# Serializing the body.


def test_json_bodies_follow_pydantic_for_nan_and_infinity() -> None:
    @post("/readings")
    class Record(BaseRequest[Echo]):
        value: float

    @post("/readings")
    class RecordAsStrings(BaseRequest[Echo]):
        model_config = ConfigDict(ser_json_inf_nan="strings")

        value: float

    assert prepare(Record(value=float("nan"))).body == b'{"value":null}'
    assert prepare(RecordAsStrings(value=float("inf"))).body == b'{"value":"Infinity"}'
