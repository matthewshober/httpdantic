import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import pytest
from pydantic import BaseModel, Field
from typer.testing import CliRunner, Result

from httpdantic import ApiClient, BaseRequest, ConnectionPool, Endpoint, PreparedRequest, get, post
from httpdantic.auth import Auth, AuthFlow, BearerAuth, fetch
from httpdantic.cli import ClientFactory, cli


class Echo(BaseModel):
    method: str
    path: str
    query: dict[str, list[str]] = {}
    body: Any = None
    authorization: str | None = None
    note: str | None = None


@dataclass
class Size:
    width: int
    height: int


class Item(BaseModel):
    name: str
    tags: list[str] = []


@get("/echo/items/{item_id}")
class GetItem(BaseRequest[Echo]):
    """Fetches one item."""

    item_id: int
    verbose: bool = False
    fields: list[str] | None = Field(None, description="Fields to include.")


@post("/echo/items")
class AddItem(BaseRequest[Echo]):
    item: Item
    labels: dict[str, str] = {}


@post("/echo/options")
class SetOptions(BaseRequest[Echo]):
    count: Literal[1, 2] = 1
    filters: dict[str, str] | list[str] | None = None
    label: str | dict[str, str] = "plain"
    extra: Item | None = Field(default_factory=lambda: Item(name="default"))
    weights: Mapping[str, int] | None = None
    limit: int | str = 4
    size: Size | None = None


@get("/text")
class GetText(BaseRequest[str]):
    pass


@get("/json")
class GetRaw(BaseRequest):
    pass


@get("/missing")
class GetMissing(BaseRequest[Echo]):
    pass


@get("/json")
class GetMismatched(BaseRequest[Echo]):
    pass


class Shop(ApiClient[ConnectionPool]):
    """A test shop."""

    get_item = Endpoint(GetItem)
    add_item = Endpoint(AddItem)
    get_text = Endpoint(GetText)
    set_options = Endpoint(SetOptions)


class FullShop(Shop):
    get_raw = Endpoint(GetRaw)
    get_missing = Endpoint(GetMissing)
    get_mismatched = Endpoint(GetMismatched)


class Run(Protocol):
    def __call__(self, *args: str, client: ClientFactory | None = None) -> Result: ...


@pytest.fixture
def run(base_url: str) -> Run:
    runner = CliRunner()

    def invoke(*args: str, client: ClientFactory | None = None) -> Result:
        app = cli(FullShop, client=client or (lambda pool: FullShop(pool, base_url=base_url)))
        return runner.invoke(app, list(args))

    return invoke


def test_commands_include_inherited_endpoints(run: Run) -> None:
    result = run("--help")
    assert result.exit_code == 0
    for command in ("get-item", "add-item", "get-text", "get-raw", "get-missing"):
        assert command in result.output
    assert "A test shop." in result.output


def test_command_help_uses_docstring_and_descriptions(run: Run) -> None:
    result = run("get-item", "--help")
    assert "Fetches one item." in result.output
    assert "Fields to include." in result.output


def test_path_fields_are_arguments_and_the_rest_options(run: Run) -> None:
    result = run("get-item", "7", "--verbose", "--fields", "name", "--fields", "tags")
    assert result.exit_code == 0, result.output
    echo = json.loads(result.output)
    assert echo["path"] == "/echo/items/7"
    assert echo["query"] == {"verbose": ["true"], "fields": ["name", "tags"]}


def test_complex_fields_take_json(run: Run) -> None:
    result = run("add-item", "--item", '{"name": "widget", "tags": ["new"]}', "--labels", '{"colour": "red"}')
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["body"] == {"item": {"name": "widget", "tags": ["new"]}, "labels": {"colour": "red"}}


def test_invalid_json_is_a_usage_error(run: Run) -> None:
    result = run("add-item", "--item", "{not json")
    assert result.exit_code == 2
    assert "item expects JSON" in result.output


def test_invalid_field_is_a_usage_error(run: Run) -> None:
    result = run("add-item", "--item", '{"tags": []}')
    assert result.exit_code == 2
    assert "item.name" in result.output


def test_output_leaves_out_unset_fields(run: Run) -> None:
    echo = json.loads(run("get-item", "1").output)
    assert "note" not in echo
    assert echo["body"] is None  # Sent by the server, so set, even to null.


def test_text_and_raw_responses_print_as_is(run: Run) -> None:
    assert run("get-text").output == "hello\n"
    assert json.loads(run("get-raw").output) == {"name": "httpdantic", "stars": 3}


def test_http_errors_exit_with_one(run: Run) -> None:
    result = run("get-missing")
    assert result.exit_code == 1
    assert "returned 404" in result.output


def test_invalid_responses_exit_with_one(run: Run) -> None:
    result = run("get-mismatched")
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "2 validation errors for Echo" in result.output


def test_factory_sets_auth(run: Run, base_url: str) -> None:
    result = run("get-item", "1", client=lambda pool: FullShop(pool, base_url=base_url, auth=BearerAuth("token")))
    assert json.loads(result.output)["authorization"] == "Bearer token"


def test_base_url_option_overrides_the_client(base_url: str) -> None:
    app = cli(Shop, client=lambda pool: Shop(pool, base_url="http://127.0.0.1:9"))
    result = CliRunner().invoke(app, ["--base-url", base_url, "get-text"])
    assert result.output == "hello\n"


def test_default_factory_is_the_client_class(base_url: str) -> None:
    class LocalShop(Shop):
        pass

    LocalShop.base_url = base_url
    assert CliRunner().invoke(cli(LocalShop), ["get-text"]).output == "hello\n"


def test_numeric_literals_keep_their_type(run: Run) -> None:
    assert json.loads(run("set-options").output)["body"]["count"] == 1
    assert json.loads(run("set-options", "--count", "2").output)["body"]["count"] == 2


def test_unions_with_structured_members_take_json_or_text(run: Run) -> None:
    body = json.loads(run("set-options", "--filters", '["a", "b"]', "--label", '{"k": "v"}').output)["body"]
    assert (body["filters"], body["label"]) == (["a", "b"], {"k": "v"})
    assert json.loads(run("set-options", "--label", "just text").output)["body"]["label"] == "just text"


def test_explicit_json_null_is_sent_as_none(run: Run) -> None:
    assert "extra" in json.loads(run("set-options").output)["body"]
    assert "extra" not in json.loads(run("set-options", "--extra", "null").output)["body"]  # None is left out of the body.


def test_omitted_options_keep_the_declared_default(run: Run) -> None:
    assert json.loads(run("set-options").output)["body"]["limit"] == 4
    assert json.loads(run("set-options", "--limit", "all").output)["body"]["limit"] == "all"
    assert "[default: (4)]" in run("set-options", "--help").output


def test_dataclass_fields_take_json(run: Run) -> None:
    body = json.loads(run("set-options", "--size", '{"width": 2, "height": 3}').output)["body"]
    assert body["size"] == {"width": 2, "height": 3}


def test_parametrized_mappings_take_json(run: Run) -> None:
    assert json.loads(run("set-options", "--weights", '{"a": 1}').output)["body"]["weights"] == {"a": 1}


def test_base_url_option_also_applies_to_requests_the_auth_flow_fetches(base_url: str) -> None:
    class TextAuth(Auth):
        def flow(self, request: PreparedRequest) -> AuthFlow:
            text = yield from fetch(GetText())
            yield request.with_header("Authorization", f"Bearer {text}")

    app = cli(FullShop, client=lambda pool: FullShop(pool, base_url="http://127.0.0.1:9", auth=TextAuth()))
    result = CliRunner().invoke(app, ["--base-url", base_url, "get-item", "1"])
    assert json.loads(result.output)["authorization"] == "Bearer hello"


@get("/slow")
class GetSlow(BaseRequest[str]):
    seconds: float


class SlowShop(ApiClient[ConnectionPool]):
    get_slow = Endpoint(GetSlow)


def test_timeout_option_overrides_the_client(base_url: str) -> None:
    app = cli(SlowShop, client=lambda pool: SlowShop(pool, base_url=base_url, timeout=0.1))
    assert CliRunner().invoke(app, ["get-slow", "--seconds", "0.3"]).exit_code == 1
    assert CliRunner().invoke(app, ["--timeout", "2", "get-slow", "--seconds", "0.3"]).output == "done\n"


@pytest.mark.parametrize("value", ["-1", "nan", "inf"])
def test_timeout_option_rejects_values_that_are_not_seconds(value: str) -> None:
    result = CliRunner().invoke(cli(SlowShop), ["--timeout", value, "get-slow", "--seconds", "0"])
    assert result.exit_code == 2
    assert "is not a number of seconds" in result.output
