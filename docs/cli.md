# Command line

With the `cli` extra (`pip install 'httpdantic[cli]'`), `cli` turns a client into a [Typer](https://typer.tiangolo.com) app. It has one command per endpoint, named after the endpoint with dashes: path fields are arguments and other fields are options. The client's docstring is the app's help, and each request class's docstring its command's. With the `DummyJSON` client from the [README](../README.md) in `shop.py`:

```python
from httpdantic.cli import cli

app = cli(DummyJSON)

if __name__ == "__main__":
    app()
```

```console
$ python shop.py get-product 1
$ python shop.py list-products --limit 3 | jq '.products[].title'
```

Each command opens a new connection pool, builds the client over it, sends one request and closes the pool. To set auth or other client settings, pass a factory that builds the client from that pool. It runs once per command, so a token the auth fetches lasts one command. `DummyJSONAuth` is from the [auth guide](auth.md#tokens-your-client-fetches), which also imports `os`:

```python
def logged_in_dummyjson(pool: ConnectionPool) -> DummyJSON[ConnectionPool]:
    return DummyJSON(pool, auth=DummyJSONAuth(os.environ["DUMMYJSON_USERNAME"], os.environ["DUMMYJSON_PASSWORD"]))


account_app = cli(DummyJSON, client=logged_in_dummyjson)
```

- `--base-url` and `--timeout`, before the command, override the client's for one run: `python shop.py --timeout 30 list-products`. A request class's own `timeout` still wins.
- A list field is a repeated option (`--tags desk --tags led`), and a field Typer can't parse, such as a model, a dataclass or a dict, takes JSON: `--dimensions '{"width_cm": 30}'`. An option left out takes the field's default as the model declares it.
- A model or other structured response prints to stdout as JSON with only the fields the API sent, highlighted on a terminal. A `str` response prints as text, and a `bytes` or raw `Response` writes its body to stdout as it is.
- A failed request, any `HTTPError` or a response that doesn't fit its response type, prints its message to stderr and exits with code 1. An invalid argument or option exits with code 2.

[examples/dummyjson_cli.py](../examples/dummyjson_cli.py) is the command line for the complete DummyJSON client.
