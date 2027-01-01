import typer

from httpdantic import ApiClient, AsyncConnectionPool, ConnectionPool, PoolT
from httpdantic.cli import cli


class SyncShop(ApiClient[ConnectionPool]):
    pass


class AsyncShop(ApiClient[AsyncConnectionPool]):
    pass


class AnyShop(ApiClient[PoolT]):
    pass


def cli_builds_a_typer_app() -> None:
    app: typer.Typer = cli(SyncShop)
    cli(AnyShop)
    cli(AnyShop, client=lambda pool: AnyShop(pool, base_url="https://shop.test"))
    del app


def cli_rejects_async_clients() -> None:
    cli(AsyncShop)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def cli_rejects_async_factories(pool: AsyncConnectionPool) -> None:
    cli(SyncShop, client=lambda _: AsyncShop(pool))  # type: ignore[arg-type,return-value]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
