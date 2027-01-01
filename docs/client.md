# Clients

A client holds what every request to one API shares: its base URL, headers, auth, retry policy, timeout and redirect setting. A request model's fields are one call's parameters. Calling an endpoint takes only those fields; to change a setting for one call, send the request model yourself with `send`, which takes the settings as keyword arguments. The examples use the `DummyJSON` client and request models from the [README](../README.md):

```python
with ConnectionPool() as pool:
    shop = DummyJSON(pool, headers={"X-Trace": "docs"}, timeout=10)
    product_one = shop.get_product(id=1)  # Product
    patient = shop.send(GetProduct(id=1), timeout=30, headers={"X-Trace": "one-off"})
```

`ApiClient[PoolT]` is generic in its pool, so `DummyJSON(pool)` is a `DummyJSON[ConnectionPool]` or a `DummyJSON[AsyncConnectionPool]`, and its methods return results or coroutines to match. A client meant for one kind of pool can say so: `class SyncShop(ApiClient[ConnectionPool])`.

## Settings

Each setting can be given at four levels: the `send` call, the request class (through its route decorator), the client instance (its constructor), then the client class (a class attribute). The other guides refer to this order.

| Setting | Default | Meaning |
|---|---|---|
| `base_url` | `""` | Joined with each route's path; a route with a full URL ignores it. |
| `headers` | none | [Merged](#headers) across levels instead of replaced. |
| `auth` | `None` | An [`Auth`](auth.md), or `None` for no auth. |
| `retry` | `None` | A [retry policy](timeouts-and-retries.md#retries), or `None` for no retries. |
| `timeout` | `Timeout(5.0)` | Seconds, a [`Timeout`](timeouts-and-retries.md) per phase, or `None` to wait forever. |
| `follow_redirects` | `False` | Whether to [follow redirects](redirects-and-compression.md). |
| `errors` | none | [Error classes](errors.md) to raise for non-2xx responses, combined across levels. |

`max_redirects` (20 by default) is set on the client only.

```python
class BrowserLikeDummyJSON(DummyJSON[PoolT]):
    headers = {"User-Agent": "docs-example"}
    timeout = 10


@get("/products/category-list", auth=None, timeout=2)
class ListCategoryNames(BaseRequest[list[str]]):
    pass
```

Most settings are replaced: the most specific level that sets one wins, and leaving it out means "use the next level's". `send`, the route decorators and the constructor's `auth`, `retry`, `timeout` and `follow_redirects` also accept `DEFAULT`, which means the same as leaving the setting out, for code that passes a setting through. `None` is a value: `auth=None` sends the request without auth even when the client has some, and `timeout=None` waits as long as it takes. `auth=None` only turns off auth flows, so a credential you put in `headers` yourself is still sent.

Two settings combine instead. The `errors` of every level are tried in order, the call's first, and the first class that matches a response is raised. Headers merge, as described next.

### Headers

Headers merge from the least specific level to the most: the client class, the client instance, the request class, the request model's [header fields](parameters.md), then the call's. A header replaces any of the same name, ignoring case, from a less specific level. Every request also asks for a [compressed response](redirects-and-compression.md#compression) with an `Accept-Encoding` header that any of these levels can replace.

## Connection pools

The pool holds the connections, and the client only borrows it: closing it is up to you, and a client never closes its pool. Connections are reused between requests, so create one pool for your program, share it between all its clients, and close it when the program ends, with `with` as above or with `close()`. In a long-running app, create it at startup and close it at shutdown:

```python
pool = ConnectionPool(max_connections=20)
catalog = DummyJSON(pool)
try:
    lamp = catalog.get_product(id=1)  # Product
finally:
    pool.close()
```

`ConnectionPool` and `AsyncConnectionPool` are httpcore2's, re-exported. Their options, such as connection limits, TLS, proxies and HTTP/2, are listed in [Coming from httpx](compatibility.md).

## Inspecting a request

`prepare` returns the request `send` would send, with its method, URL, headers and body, and takes the same `base_url`, `headers`, `timeout` and `follow_redirects` overrides. It sends nothing and comes before auth, which `send` applies to it. It raises the same `TypeError` or `ValueError` that `send` would for a value that [can't be encoded](parameters.md#values):

```python
with ConnectionPool() as pool:
    prepared = DummyJSON(pool).prepare(AddProduct(title="Lamp", price=9.5))
    print(prepared.method, prepared.url)  # POST https://dummyjson.com/products/add
    print(prepared.body)  # b'{"title": "Lamp", "price": 9.5}'
```

In tests, a [mock pool](testing.md) shows each request as it is sent, auth included.
