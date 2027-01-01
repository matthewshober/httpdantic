# Parameters

A request model's fields are the request's parameters, and each one goes to the path, the query string, a header or the body. Most fields need no annotation; annotate one, as in FastAPI, to put it somewhere else. The examples build on the `Product`, `ProductPage` and `DummyJSON` definitions in the [README](../README.md):

```python
from typing import Annotated

from pydantic import Field

from httpdantic import Body, Form, Header, Query, delete, put


class Dimensions(BaseModel):
    width_cm: float = Field(serialization_alias="widthCm")
    depth_cm: float | None = Field(default=None, serialization_alias="depthCm")


@put("/products/{id}")
class UpdateProduct(BaseRequest[Product]):
    id: int
    title: str | None = None
    price: float | None = None
    tags: list[str] = []
    dimensions: Dimensions | None = None
    notify: Annotated[bool, Query()] = False
    request_id: Annotated[str | None, Header()] = None
```

[`prepare`](client.md#inspecting-a-request) shows what a request model becomes:

```python
with ConnectionPool() as pool:
    update = DummyJSON(pool).prepare(
        UpdateProduct(id=1, title="Lamp", tags=["desk", "led"], dimensions=Dimensions(width_cm=30), request_id="abc")
    )
```

```http
PUT https://dummyjson.com/products/1?notify=false
request-id: abc
Content-Type: application/json

{"title": "Lamp", "tags": ["desk", "led"], "dimensions": {"widthCm": 30.0, "depthCm": null}}
```

## Where fields go

- A field named in the route's `{template}` fills that part of the path, percent-encoded so it stays within its segment. It must have a value.
- Other fields go in the query string for GET and DELETE, and in the body for POST, PUT and PATCH. The body is JSON unless it is a [form](#forms).
- `Query()`, `Header()`, `Body()`, `Form()` and `Path()` place a field yourself. `Body()` can add a JSON body to a DELETE, and `Query()` can put a field of a POST in the query string.
- A field whose value is `None` is left out. Inside a JSON value, such as a nested model, `None` is sent as `null`. There is no way yet to send a top-level `null`.

```python
@delete("/products/{id}")
class DeleteProduct(BaseRequest[Product]):
    id: int
    reason: Annotated[str | None, Body()] = None
```

The decorator checks field placement when the class is defined. For example, if the route contains `{id}` and no path field supplies it, the class definition raises `TypeError`. The other checks, such as a body with both JSON and form fields or two fields with one wire name, are listed in `get`'s docstring.

## Names on the wire

A field is sent under its own name, unless a marker's `alias` or Pydantic's `serialization_alias` names it. The marker's alias wins when both are set, and a nested model's fields use their serialization aliases too. A header field without an alias has its underscores turned into hyphens, so `request_id` is sent as `request-id`.

```python
@get("/products/search")
class SearchProducts(BaseRequest[ProductPage]):
    q: str
    skip: Annotated[int, Query(alias="offset")] = 0  # Sent as ?offset=...
```

## Values

A list becomes a repeated query or form parameter (`?tags=desk&tags=led`), and a JSON array in a body. Booleans are `true` and `false`, in the path too. Values are serialized by Pydantic in JSON mode, so dates, enums and UUIDs are sent as strings, and a JSON body follows the model's `ser_json_inf_nan` setting for NaN and infinity, as `model_dump_json` does: `null` by default.

Values are checked twice. Creating a request model validates its fields, and rejects fields it doesn't define, so a misspelled parameter raises Pydantic's `ValidationError` instead of being dropped. Preparing or sending it checks how each value can be encoded: a model or a dict in a query, form or header field raises `TypeError`, since those only have a JSON form, and a path field that is `None` raises `ValueError`.

## Forms

`body="form"` on the decorator sends every body field form-encoded, and a single `Form()` field does the same for its request. Use `body="form"` when the whole endpoint takes a form, and `Form()` to rename a field or to place it explicitly. A body is JSON or a form, never both, so mixing `Body()` and `Form()` fields raises `TypeError` when the class is defined. These login requests are the ones the [auth guide](auth.md) uses:

```python
class Tokens(BaseModel):
    access_token: str = Field(alias="accessToken")
    refresh_token: str = Field(alias="refreshToken")


@post("/auth/login", body="form")
class LogIn(BaseRequest[Tokens]):
    username: str
    password: str
    expires_in_mins: Annotated[int, Form(alias="expiresInMins")] = 30
    request_id: Annotated[str | None, Header(alias="X-Request-Id")] = None


@post("/auth/refresh")
class RefreshTokens(BaseRequest[Tokens]):
    refresh_token: str = Field(serialization_alias="refreshToken")
```

`Tokens` uses `alias` because it is a response model: the alias is the name Pydantic reads from the JSON.
