# Pagination

A request that returns one page of many subclasses `PaginatedRequest` instead of `BaseRequest`, and implements `next_request`: given the page it got, it returns the request for the next one, or `None` after the last. Its endpoint then does two things: a call gets one page, and `.paginate(...)` iterates over every page, fetching each as the loop reaches it. DummyJSON pages with `skip` and `limit`, and says how many items there are in `total`:

```python
from typing import Self, TypeVar

from httpdantic import PaginatedRequest


class Comment(BaseModel):
    id: int
    body: str


class CommentPage(BaseModel):
    comments: list[Comment]
    total: int
    skip: int
    limit: int


@get("/comments")
class ListComments(PaginatedRequest[CommentPage]):
    limit: int = 30
    skip: int = 0

    def next_request(self, page: CommentPage, response: Response) -> Self | None:
        skip = page.skip + page.limit
        if skip <= page.skip or skip >= page.total:  # No progress, or past the end.
            return None
        return self.model_copy(update={"skip": skip})


class Forum(ApiClient[PoolT]):
    base_url = "https://dummyjson.com"

    list_comments = Endpoint(ListComments)


with ConnectionPool() as pool:
    forum = Forum(pool)
    first_comments = forum.list_comments(limit=10)  # CommentPage
    for comments in forum.list_comments.paginate(limit=10):
        print([comment.body for comment in comments.comments])
```

`.paginate(...)` takes the same parameters as the call, and iterates over every page from that one on. Each page is fetched with the client's auth, retries and error classes, so stopping early fetches no more, and a page that fails raises from the loop after the pages before it. With an async pool, `paginate` returns an async iterator for `async for`, and `client.paginate(ListComments(limit=10))` does the same for a request that isn't an endpoint.

`next_request` must stop when a page makes no progress: an API that answers `limit=0` with every item, or a zero `limit`, would otherwise return the same request forever.

## Pages in headers

`next_request` also gets the raw `Response`, for APIs that say where the next page is in a header, or return a bare list with nothing to count. GitHub does both, with a `Link` header:

```python
class Issue(BaseModel):
    number: int
    title: str


@get("/repos/{owner}/{repo}/issues")
class ListIssues(PaginatedRequest[list[Issue]]):
    owner: str
    repo: str
    page: int = 1
    per_page: int = 30

    def next_request(self, page: list[Issue], response: Response) -> Self | None:
        if 'rel="next"' not in response.headers.get("Link", ""):
            return None
        return self.model_copy(update={"page": self.page + 1})


class GitHub(ApiClient[PoolT]):
    base_url = "https://api.github.com"

    list_issues = Endpoint(ListIssues)


with ConnectionPool() as pool:
    issues = [issue for page in GitHub(pool).list_issues.paginate(owner="pydantic", repo="pydantic") for issue in page]
```

## One pagination for a whole API

An API usually pages every list the same way. Put `next_request` in a generic base class, once, and each list endpoint only names its page type and its own fields:

```python
class Page(BaseModel):
    total: int
    skip: int
    limit: int


PageT = TypeVar("PageT", bound=Page)


class Paginated(PaginatedRequest[PageT]):
    limit: int = 30
    skip: int = 0

    def next_request(self, page: PageT, response: Response) -> Self | None:
        skip = page.skip + page.limit
        if skip <= page.skip or skip >= page.total:
            return None
        return self.model_copy(update={"skip": skip})


class Post(BaseModel):
    id: int
    title: str


class PostPage(Page):
    posts: list[Post]


@get("/posts")
class ListPosts(Paginated[PostPage]):
    pass


class Blog(ApiClient[PoolT]):
    base_url = "https://dummyjson.com"

    list_posts = Endpoint(ListPosts)


with ConnectionPool() as pool:
    first = Blog(pool).list_posts(limit=10)  # PostPage
```
