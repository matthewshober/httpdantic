from collections.abc import Coroutine
from typing import Any, assert_type

from pydantic import BaseModel

from httpdantic import ApiClient, AsyncConnectionPool, BaseRequest, ConnectionPool, Response, delete, get, post


class Repo(BaseModel):
    name: str


@get("/users/{user}/repos")
class ListRepos(BaseRequest[list[Repo]]):
    user: str


@post("/user/repos")
class CreateRepo(BaseRequest[Repo]):
    name: str


@delete("/repos/{name}")
class DeleteRepo(BaseRequest):
    name: str


class ListMoreRepos(ListRepos):
    page: int = 1


def route_decorators_preserve_class() -> None:
    assert_type(ListRepos(user="octocat"), ListRepos)
    ListRepos(user=1)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    ListRepos()  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]  # ty: ignore[missing-argument]


def route_decorators_reject_non_requests() -> None:
    @get("/x")  # type: ignore[type-var]  # pyright: ignore[reportArgumentType, reportUntypedClassDecorator]  # ty: ignore[invalid-argument-type]
    class NotARequest: ...


def sync_send_returns_response_type(client: ApiClient[ConnectionPool]) -> None:
    assert_type(client.send(ListRepos(user="octocat")), list[Repo])
    assert_type(client.send(CreateRepo(name="hello")), Repo)
    assert_type(client.send(ListMoreRepos(user="octocat")), list[Repo])
    assert_type(client.send(DeleteRepo(name="hello")), Response)


async def async_send_returns_coroutine(client: ApiClient[AsyncConnectionPool]) -> None:
    assert_type(client.send(ListRepos(user="octocat")), Coroutine[Any, Any, list[Repo]]).close()
    assert_type(await client.send(ListRepos(user="octocat")), list[Repo])
    assert_type(await client.send(DeleteRepo(name="hello")), Response)


async def sync_send_is_not_awaitable(client: ApiClient[ConnectionPool]) -> None:
    await client.send(CreateRepo(name="hello"))  # type: ignore[misc]  # pyright: ignore[reportGeneralTypeIssues]  # ty: ignore[invalid-await]


def send_rejects_non_requests(client: ApiClient[ConnectionPool]) -> None:
    client.send(Repo(name="hello"))  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[no-matching-overload]
