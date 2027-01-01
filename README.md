# httpdantic

[![CI](https://img.shields.io/github/actions/workflow/status/matthewshober/httpdantic/ci.yml?branch=main&logo=github&label=CI)](https://github.com/matthewshober/httpdantic/actions?query=event%3Apush+branch%3Amain+workflow%3ACI)
[![PyPI](https://img.shields.io/pypi/v/httpdantic.svg)](https://pypi.org/project/httpdantic/)
[![Python versions](https://img.shields.io/pypi/pyversions/httpdantic.svg)](https://pypi.org/project/httpdantic/)
[![License](https://img.shields.io/github/license/matthewshober/httpdantic.svg)](https://github.com/matthewshober/httpdantic/blob/main/LICENSE)
[![Pydantic v2](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/pydantic/pydantic/main/docs/badge/v2.json)](https://pydantic.dev)

Typed API clients from [Pydantic](https://docs.pydantic.dev/) models. Write each endpoint once, and call it from sync or async code.

Describe each endpoint as a request model, list them on a client, and call them as methods. The same request classes and the same client work with a sync or an async connection pool. Your type checker knows every parameter and return type, and responses are validated into your models.

> **Status:** alpha. Python 3.11+, and the API may change before 1.0.

```sh
pip install httpdantic
```

The examples use [DummyJSON](https://dummyjson.com), a free fake REST API, so they run as written.

```python
from pydantic import BaseModel

from httpdantic import ApiClient, AsyncConnectionPool, BaseRequest, ConnectionPool, Endpoint, PoolT, get, post


class Product(BaseModel):
    id: int
    title: str
    price: float


class ProductPage(BaseModel):
    products: list[Product]
    total: int


@get("/products")
class ListProducts(BaseRequest[ProductPage]):
    limit: int = 30
    skip: int = 0


@get("/products/{id}")
class GetProduct(BaseRequest[Product]):
    id: int


@post("/products/add")
class AddProduct(BaseRequest[Product]):
    title: str
    price: float


class DummyJSON(ApiClient[PoolT]):
    base_url = "https://dummyjson.com"

    list_products = Endpoint(ListProducts)
    get_product = Endpoint(GetProduct)
    add_product = Endpoint(AddProduct)


# In a script: a sync pool, and methods return results.
with ConnectionPool() as pool:
    shop = DummyJSON(pool)
    page = shop.list_products(limit=5)  # ProductPage
    product = shop.add_product(title="Widget", price=9.99)  # Product


# In an async app: the same client with an async pool, and methods return coroutines.
async def main() -> None:
    async with AsyncConnectionPool() as pool:
        shop = DummyJSON(pool)
        page = await shop.list_products(limit=5)  # ProductPage
```

There is no URL formatting, parameter building, status check or JSON parsing to write per endpoint, and a misspelled parameter or wrong type is a type error, not a runtime surprise. For a complete client with auth, errors and retries, see [examples/dummyjson.py](https://github.com/matthewshober/httpdantic/blob/main/examples/dummyjson.py).

## Features

- One definition for sync and async: the same request models and client work with a `ConnectionPool` or an `AsyncConnectionPool`, and the type checker knows which one you have.
- Requests are Pydantic models, with FastAPI-style [parameters](https://github.com/matthewshober/httpdantic/blob/main/docs/parameters.md): path, query, headers, and a JSON or form body.
- Responses are validated into any type Pydantic supports. `str` and `bytes` give the raw body, and an untyped request gives the raw `Response`.
- [Client settings](https://github.com/matthewshober/httpdantic/blob/main/docs/client.md): `base_url`, `headers`, `auth`, `retry`, `timeout` and `follow_redirects` are set on the client and can be overridden per request class or per call.
- [Redirects](https://github.com/matthewshober/httpdantic/blob/main/docs/redirects-and-compression.md) followed when you opt in, and compressed responses decoded.
- [Errors](https://github.com/matthewshober/httpdantic/blob/main/docs/errors.md) in your API's terms, matched by status, headers or body, and one log line per request.
- [Auth](https://github.com/matthewshober/httpdantic/blob/main/docs/auth.md) whose tokens are fetched, reused and refreshed through your own typed login and refresh endpoints.
- [Timeouts and retries](https://github.com/matthewshober/httpdantic/blob/main/docs/timeouts-and-retries.md) with backoff or until a rate limit resets, and a guard that keeps a POST that may have been applied from being sent again.
- [Pagination](https://github.com/matthewshober/httpdantic/blob/main/docs/pagination.md) defined once per API and shared by its list endpoints.
- [Streaming](https://github.com/matthewshober/httpdantic/blob/main/docs/streaming.md) from any endpoint, for downloads and bodies read as they arrive.
- [Concurrency](https://github.com/matthewshober/httpdantic/blob/main/docs/concurrency.md) helpers that keep results in order.
- A [command line](https://github.com/matthewshober/httpdantic/blob/main/docs/cli.md) built from your client, with one command per endpoint.
- [Mock connection pools](https://github.com/matthewshober/httpdantic/blob/main/docs/testing.md) for testing your clients without a server.
- Fully typed, and tested with mypy, pyright and ty.

The [guides](https://github.com/matthewshober/httpdantic/blob/main/docs/README.md) cover each feature. Coming from httpx? [This guide](https://github.com/matthewshober/httpdantic/blob/main/docs/compatibility.md) maps its concepts to httpdantic's.

## Stability

Import only from `httpdantic` and its public submodules (`auth`, `retry`, `concurrent`, `cli`, `testing`); modules starting with `_` are private. Until 1.0, a minor release may break the API, so pin the minor version (`httpdantic>=0.1,<0.2`).

## Contributing

See [CONTRIBUTING.md](https://github.com/matthewshober/httpdantic/blob/main/CONTRIBUTING.md).

## License

[Apache-2.0](https://github.com/matthewshober/httpdantic/blob/main/LICENSE)
