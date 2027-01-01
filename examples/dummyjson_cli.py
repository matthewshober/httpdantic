"""
A command line for DummyJSON, built from the client in `dummyjson.py`:

    uv run examples/dummyjson_cli.py --help
    uv run examples/dummyjson_cli.py get-product 1
    uv run examples/dummyjson_cli.py search-products --q phone --limit 3 | jq '.products[].title'

`get-me` logs in as DUMMYJSON_USERNAME (default `emilys`, a demo account DummyJSON publishes) with DUMMYJSON_PASSWORD (default `emilyspass`).
"""

import os

from dummyjson import DummyJSON, DummyJSONAuth

from httpdantic import ConnectionPool
from httpdantic.cli import cli


def shop(pool: ConnectionPool) -> DummyJSON[ConnectionPool]:
    username = os.environ.get("DUMMYJSON_USERNAME", "emilys")
    password = os.environ.get("DUMMYJSON_PASSWORD", "emilyspass")
    return DummyJSON(pool, auth=DummyJSONAuth(username, password))


app = cli(DummyJSON, client=shop)

if __name__ == "__main__":
    app()
