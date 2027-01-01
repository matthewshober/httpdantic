"""
A complete typed client for DummyJSON (https://dummyjson.com), a free fake REST API that needs no key. Writes are
simulated, so every call here is safe to run:

    uv run python examples/dummyjson.py

Using it looks like this; everything below is the client that makes it work:

    with ConnectionPool() as pool:
        shop = DummyJSON(pool, auth=DummyJSONAuth("emilys", "emilyspass"))
        page = shop.list_products(limit=3)  # ProductPage, validated
        for laptops in shop.list_category.paginate(category="laptops", limit=2):
            ...  # each page fetched as the loop reaches it
        shop.get_me()  # logs in on first use, refreshes the token when it expires
        shop.get_product(id=999_999)  # raises NotFoundError
"""

import asyncio
from functools import partial
from typing import Annotated, Self, TypeVar

from pydantic import BaseModel, Field, ValidationError
from typing_extensions import override

from httpdantic import (
    ApiClient,
    AsyncConnectionPool,
    BaseRequest,
    ConnectionPool,
    Endpoint,
    Form,
    HTTPStatusError,
    PaginatedRequest,
    PoolT,
    Response,
    delete,
    get,
    patch,
    post,
)
from httpdantic.auth import RefreshingTokenAuth, Token, TokenFlow, fetch
from httpdantic.concurrent import aiter_concurrently
from httpdantic.retry import (
    TRANSIENT_EXCEPTIONS,
    TRANSIENT_STATUS_CODES,
    exponential,
    retry_if_exception_type,
    retry_if_response_status_code,
    retry_if_safe_to_resend,
    wait_until_rate_limit_is_reset,
)

# Response models. Fields beyond `id` have defaults because `select=` and the simulated writes return partial products.


class Product(BaseModel):
    id: int
    title: str = ""
    price: float = 0
    category: str = ""
    brand: str | None = None
    rating: float | None = None
    stock: int | None = None


class Page(BaseModel):
    """What every DummyJSON list response has besides its items."""

    total: int
    skip: int
    limit: int


class ProductPage(Page):
    products: list[Product]


class DeletedProduct(Product):
    is_deleted: bool = Field(alias="isDeleted")


class User(BaseModel):
    id: int
    username: str
    first_name: str = Field(alias="firstName")
    last_name: str = Field(alias="lastName")


class Tokens(BaseModel):
    access_token: str = Field(alias="accessToken")
    refresh_token: str = Field(alias="refreshToken")


# Errors: one base class for the API, and specific ones. Status codes alone are ambiguous here: 401 means either a
# missing or an expired token, so `TokenExpiredError` also reads the body.


class ErrorBody(BaseModel):
    message: str = ""


class DummyJSONError(HTTPStatusError):
    """Anything DummyJSON rejected."""

    @property
    def message(self) -> str:
        try:
            return ErrorBody.model_validate_json(self.response.body).message
        except ValidationError:
            return ""


class NotFoundError(DummyJSONError):
    status_codes = {404}


class InvalidCredentialsError(DummyJSONError):
    @classmethod
    @override
    def matches(cls, response: Response) -> bool:
        return response.status_code == 400 and b"Invalid credentials" in response.body


class TokenExpiredError(DummyJSONError):
    @classmethod
    @override
    def matches(cls, response: Response) -> bool:
        return response.status_code == 401 and b"Invalid/Expired Token" in response.body


class InvalidRefreshTokenError(DummyJSONError):
    @classmethod
    @override
    def matches(cls, response: Response) -> bool:
        return response.status_code == 403 and b"Invalid refresh token" in response.body


class RateLimitedError(DummyJSONError):
    status_codes = {429}


# Requests


PageT = TypeVar("PageT", bound=Page)


class Paginated(PaginatedRequest[PageT]):
    """Pagination shared by every DummyJSON list endpoint: `skip` moves past the items already seen."""

    limit: int = 30
    skip: int = 0

    def next_request(self, page: PageT, response: Response) -> Self | None:
        skip = page.skip + page.limit
        if not page.limit or skip >= page.total:  # `limit=0` returns every item at once.
            return None
        return self.model_copy(update={"skip": skip})


@get("/products")
class ListProducts(Paginated[ProductPage]):
    """List products, optionally with only the fields in --select, such as title,price."""

    select: str | None = None


@get("/products/search")
class SearchProducts(Paginated[ProductPage]):
    """Search products by title and description."""

    q: str


@get("/products/category/{category}")
class ListCategory(Paginated[ProductPage]):
    """List the products in one category."""

    category: str


@get("/products/category-list")
class ListCategories(BaseRequest[list[str]]):
    """List the category names."""


@get("/products/{id}")
class GetProduct(BaseRequest[Product]):
    """Get one product."""

    id: int


@post("/products/add")
class AddProduct(BaseRequest[Product]):
    """Add a product. DummyJSON simulates the write and returns the new product."""

    title: str
    price: float
    category: str | None = None


@patch("/products/{id}")
class UpdateProduct(BaseRequest[Product]):
    """Change a product's price. DummyJSON simulates the write."""

    id: int
    price: float


@delete("/products/{id}")
class DeleteProduct(BaseRequest[DeletedProduct]):
    """Delete a product. DummyJSON simulates the write."""

    id: int


@post("/auth/login", auth=None, body="form")
class LogIn(BaseRequest[Tokens]):
    username: str
    password: str
    expires_in_mins: Annotated[int, Form(alias="expiresInMins")] = 30


@post("/auth/refresh", auth=None)
class RefreshTokens(BaseRequest[Tokens]):
    refresh_token: str = Field(serialization_alias="refreshToken")
    expires_in_mins: int = Field(default=30, serialization_alias="expiresInMins")


@get("/auth/me")
class GetMe(BaseRequest[User]):
    """Show the logged-in user."""


# Auth: log in on first use, then refresh the token shortly before it expires, or once DummyJSON says it has. The same
# auth serves sync and async clients.


class DummyJSONAuth(RefreshingTokenAuth):
    def __init__(self, username: str, password: str) -> None:
        self.username = username
        self.password = password

    @override
    def needs_new_token(self, response: Response) -> bool:
        return TokenExpiredError.matches(response)

    @override
    def fetch_token(self, previous: Token | None) -> TokenFlow:
        log_in = LogIn(username=self.username, password=self.password)
        if previous is None or previous.refresh_token is None:
            tokens = yield from fetch(log_in)
        else:
            try:
                tokens = yield from fetch(RefreshTokens(refresh_token=previous.refresh_token))
            except InvalidRefreshTokenError:
                tokens = yield from fetch(log_in)
        return Token(tokens.access_token, expires_in=30 * 60, refresh_token=tokens.refresh_token)


# The client


class DummyJSON(ApiClient[PoolT]):
    """DummyJSON, a free fake REST API: products, and a demo account to log in with."""

    base_url = "https://dummyjson.com"
    errors = [
        NotFoundError,
        InvalidCredentialsError,
        TokenExpiredError,
        InvalidRefreshTokenError,
        RateLimitedError,
        DummyJSONError,
    ]
    retry = {
        retry_if_response_status_code(429): wait_until_rate_limit_is_reset(ceiling_seconds=60).stop_after_attempt(3),
        # Sending a POST or PATCH again could apply it twice, so these only retry what is safe to resend.
        retry_if_safe_to_resend(retry_if_response_status_code(*TRANSIENT_STATUS_CODES)): exponential(max=10),
        retry_if_safe_to_resend(retry_if_exception_type(*TRANSIENT_EXCEPTIONS)): exponential(max=10),
    }

    list_products = Endpoint(ListProducts)
    search_products = Endpoint(SearchProducts)
    list_category = Endpoint(ListCategory)
    list_categories = Endpoint(ListCategories)
    get_product = Endpoint(GetProduct)
    add_product = Endpoint(AddProduct)
    update_product = Endpoint(UpdateProduct)
    delete_product = Endpoint(DeleteProduct)
    get_me = Endpoint(GetMe)


def run_sync() -> None:
    with ConnectionPool() as pool:
        shop = DummyJSON(pool, auth=DummyJSONAuth("emilys", "emilyspass"))
        page = shop.list_products(limit=3, select="title,price")
        print(f"{page.total} products, starting with {[product.title for product in page.products]}")
        print("phones:", [product.title for product in shop.search_products(q="phone", limit=3).products])
        laptops = [
            product.title for page in shop.list_category.paginate(category="laptops", limit=2) for product in page.products
        ]
        print(f"{len(laptops)} laptops, fetched 2 per page")
        print("added:", shop.add_product(title="Widget", price=9.99))
        print("repriced:", shop.update_product(id=1, price=12.5).price)
        print("deleted:", shop.delete_product(id=1).is_deleted)
        print("logged in as:", shop.get_me().username)
        try:
            shop.get_product(id=999_999)
        except NotFoundError as error:
            print("not found:", error.message)


async def run_async() -> None:
    async with AsyncConnectionPool() as pool:
        shop = DummyJSON(pool)
        categories = (await shop.list_categories())[:3]
        pages = aiter_concurrently([partial(shop.list_category, category=category, limit=1) for category in categories], 3)
        async for page in pages:
            print(f"{page.products[0].category}: {page.total} products")


if __name__ == "__main__":
    run_sync()
    asyncio.run(run_async())
