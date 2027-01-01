# httpdantic guides

Start with the [README](../README.md), which builds a small client for [DummyJSON](https://dummyjson.com). The guides build on it, in this order:

1. [Clients](client.md): settings and where they apply, connection pools, and inspecting a request before it is sent.
2. [Parameters](parameters.md): where request fields go, and how to place and name them yourself.
3. [Responses and errors](errors.md): response types, the exceptions to expect, your API's own error classes, and logging.
4. [Testing](testing.md): mock connection pools for testing clients without a server.
5. [Auth](auth.md): built-in auth, tokens your client fetches and refreshes, and custom auth flows.
6. [Timeouts and retries](timeouts-and-retries.md): per-phase timeouts, retry policies, and what a retry sends again.
7. [Pagination](pagination.md): iterating over pages, and one pagination shared by a whole API.
8. [Streaming](streaming.md): downloads and other bodies read as they arrive.
9. [Redirects and compression](redirects-and-compression.md): following redirects, and decoding compressed responses.
10. [Concurrency](concurrency.md): sending many requests at once, with results in order.
11. [Command line](cli.md): a Typer app built from a client.

Already know httpx? [Coming from httpx](compatibility.md) maps its concepts to httpdantic's and lists what isn't supported yet.

For a complete client with auth, errors, retries and pagination, see [examples/dummyjson.py](../examples/dummyjson.py).
