import string
import sys
import types
import typing
from abc import abstractmethod
from collections.abc import Callable, Generator, Mapping
from typing import Annotated, Any, ClassVar, Generic, Literal, Self, TypeAlias, Union, cast, get_args, get_origin
from urllib.parse import quote, urlencode, urlsplit

import pydantic_core
from pydantic import BaseModel, ConfigDict, TypeAdapter
from typing_extensions import NoDefault, TypeAliasType, TypeVar

from ._auth import AuthSetting
from ._exceptions import ErrorClasses, HTTPStatusError
from ._models import DEFAULT, Default, PreparedRequest, Response, TimeoutSetting
from ._params import Location, Param
from ._retry import RetrySetting

ResponseT = TypeVar("ResponseT", default=Response)
RequestT = TypeVar("RequestT", bound="BaseRequest[Any]")
T = TypeVar("T")

# A `type` statement creates `typing.TypeAliasType` (3.12+); `typing_extensions` has its own class on every version.
TYPE_ALIAS_TYPES: tuple[type, ...] = tuple({TypeAliasType, getattr(typing, "TypeAliasType", TypeAliasType)})

BODYLESS_METHODS = frozenset({"GET", "HEAD", "DELETE", "OPTIONS"})

BodyEncoding: TypeAlias = Literal["json", "form"]


class _ResponseModel:
    """
    `BaseRequest.__response_model__`, resolved from `__response_type__` on each read. A type variable left unsolved
    resolves to its default, which Python 3.13+ evaluates lazily and which may name a class defined later in the
    module, so it is read only when a request actually needs it.
    """

    def __get__(self, instance: object, owner: type[Any]) -> Any:
        response_type = owner.__response_type__
        if isinstance(response_type, typing.TypeVar):
            default = getattr(response_type, "__default__", NoDefault)
            return Response if default is NoDefault else default
        # A forward reference (`BaseRequest["Item"]`) names a class in the module that parametrized the request, which
        # may define it after the request class.
        holder = types.SimpleNamespace(__annotations__={"response": response_type})
        namespace = vars(sys.modules[owner.__response_module__])
        return typing.get_type_hints(holder, globalns=namespace, include_extras=True)["response"]


class BaseRequest(BaseModel, Generic[ResponseT]):
    """
    A request described as a model: its fields are the request's parameters, and `T` is the type the response body
    validates into. A route decorator (`@get`, `@post`, ...) sets the HTTP method and URL template. Without `T`,
    sending the request returns the raw `Response`.

    Fields named in the URL template fill the path. The remaining fields go in the query string for GET and DELETE,
    and in a JSON body for POST, PUT and PATCH (form-encoded with `body="form"` on the decorator). A `None` value is
    left out wherever the field goes. `Annotated` markers (`Path()`, `Query()`, `Header()`, `Body()`, `Form()`) place a
    field explicitly.

    Each stage checks what it can:

    - Defining the class: the route decorator raises `TypeError` for fields it can't place (see `get`).
    - Constructing a request: Pydantic raises `ValidationError` for invalid values and for unknown fields, so a
      misspelled parameter, or a setting such as `auth=None` passed to an endpoint call instead of to `send`, isn't
      silently dropped.
    - Preparing or sending it: `TypeError` for a structured value, such as a dict, in a query, form or header field,
      and `ValueError` for a path field that is `None`.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    __method__: ClassVar[str]
    __url__: ClassVar[str]
    __response_model__: ClassVar[_ResponseModel]
    """What `T` resolves to at runtime: the type the response body validates into."""
    __response_type__: ClassVar[Any]
    """`T` as declared, possibly still a type variable."""
    __response_module__: ClassVar[str]
    """The module that declared `T`, whose namespace resolves its forward references."""
    __base_url__: ClassVar[str | Default] = DEFAULT
    __auth__: ClassVar[AuthSetting] = DEFAULT
    __headers__: ClassVar[Mapping[str, str]] = {}
    __retry__: ClassVar[RetrySetting] = DEFAULT
    __timeout__: ClassVar[TimeoutSetting] = DEFAULT
    __follow_redirects__: ClassVar[bool | Default] = DEFAULT
    __body__: ClassVar[BodyEncoding | None] = None
    __errors__: ClassVar[ErrorClasses] = ()

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        """
        Records `T` at class creation so the client knows the response type at runtime, not only statically. A
        parametrized class (`BaseRequest[Product]`, `Paged[ProductPage]`) substitutes its arguments into its origin's
        response type; other subclasses inherit theirs. `T` is kept as a type variable until it is substituted, since
        Pydantic returns `Base[T]` as `Base` itself when `T` is `Base`'s own parameter.
        """
        super().__pydantic_init_subclass__(**kwargs)
        metadata = cls.__pydantic_generic_metadata__
        origin = metadata["origin"]
        if origin is None or not metadata["args"]:
            return
        generic = cast(type[BaseRequest[Any]], origin)
        parameters = generic.__pydantic_generic_metadata__["parameters"]
        cls.__response_type__ = _substitute(generic.__response_type__, dict(zip(parameters, metadata["args"], strict=True)))
        cls.__response_module__ = cls.__module__


# `BaseRequest`'s own type parameter, read back from Pydantic because type checkers reject a type variable as a value.
BaseRequest.__response_type__ = BaseRequest.__pydantic_generic_metadata__["parameters"][0]
BaseRequest.__response_module__ = BaseRequest.__module__
BaseRequest.__response_model__ = _ResponseModel()


class PaginatedRequest(BaseRequest[ResponseT]):
    """
    A request whose response is one page of several. Subclasses implement `next_request`, and `ApiClient.paginate`, or
    an endpoint's `.paginate(...)`, sends each request it returns. Share pagination logic through a generic subclass:
    `class Paged(PaginatedRequest[PageT])`, with `PageT` a type variable bound to the API's page model.
    """

    @abstractmethod
    def next_request(self, page: ResponseT, response: Response) -> Self | None:
        """
        The request for the page after `page`, usually `self.model_copy(update=...)`, or `None` to stop.

        `response` is the raw response `page` was parsed from, for APIs that say where the next page is in a header.
        Return `None` after the last page, and also when a page makes no progress, such as a zero page size, or
        iteration repeats the same request forever. An exception raised here comes out of the pagination loop.
        """


def _substitute(annotation: Any, mapping: Mapping[Any, Any]) -> Any:
    """`annotation` with the type variables in `mapping` replaced, including inside generic Pydantic models."""
    if isinstance(annotation, typing.TypeVar):
        return mapping.get(annotation, annotation)
    generic: Any = annotation  # Left un-narrowed: a model class is subscripted below, which `type[BaseModel]` isn't.
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        # A partially parametrized model (`Page[T]`) records its open parameters here, not in `__parameters__`.
        parameters = generic.__pydantic_generic_metadata__["parameters"]
        return generic[tuple(mapping.get(parameter, parameter) for parameter in parameters)] if parameters else generic
    origin, args = get_origin(generic), get_args(generic)
    if origin is None or not args:
        return generic
    substituted = tuple(_substitute(arg, mapping) for arg in args)
    if substituted == args:
        return generic
    if origin in (Union, types.UnionType):
        union = substituted[0]
        for member in substituted[1:]:
            union = union | member
        return union
    if origin is Annotated:
        return Annotated[substituted]
    return origin[substituted]


def _route(
    cls: type[RequestT],
    method: str,
    url: str,
    base_url: str | Default,
    auth: AuthSetting,
    headers: Mapping[str, str] | None,
    retry: RetrySetting,
    timeout: TimeoutSetting,
    follow_redirects: bool | Default,
    body: BodyEncoding | None,
    errors: ErrorClasses | None,
) -> type[RequestT]:
    placements(cls, method, url, body if body is not None else cls.__body__)
    cls.__method__ = method
    cls.__url__ = url
    if base_url is not DEFAULT:
        cls.__base_url__ = base_url
    if auth is not DEFAULT:
        cls.__auth__ = auth
    if headers:
        cls.__headers__ = {**cls.__headers__, **headers}
    if retry is not DEFAULT:
        cls.__retry__ = retry
    if timeout is not DEFAULT:
        cls.__timeout__ = timeout
    if follow_redirects is not DEFAULT:
        cls.__follow_redirects__ = follow_redirects
    if body is not None:
        cls.__body__ = body
    if errors:
        cls.__errors__ = (*errors, *cls.__errors__)
    return cls


def get(
    url: str,
    *,
    base_url: str | Default = DEFAULT,
    auth: AuthSetting = DEFAULT,
    headers: Mapping[str, str] | None = None,
    retry: RetrySetting = DEFAULT,
    timeout: TimeoutSetting = DEFAULT,
    follow_redirects: bool | Default = DEFAULT,
    body: BodyEncoding | None = None,
    errors: ErrorClasses | None = None,
) -> Callable[[type[RequestT]], type[RequestT]]:
    """
    Returns a decorator that makes a `BaseRequest` subclass a GET of `url`.

    `url` is a path joined to the client's `base_url`, or an absolute URL that ignores it, and its `{name}` parameters
    are filled by path fields: `@get("/products/{id}")`. The keyword arguments are this request class's level of the
    client's settings (see `ApiClient`): `base_url`, `auth`, `retry`, `timeout` and `follow_redirects` replace the
    client's, `headers` merge over the client's, and `errors` are tried before the client's. Left out, or passed as
    `DEFAULT`, a setting comes from the client; `auth=None` and `retry=None` turn auth or retries off for this class.
    `body="form"` form-encodes the body fields instead of sending JSON.

    Raises:
        TypeError: When the decorator is applied to a class, so when the class is defined, if its fields can't be
            placed: a URL template parameter with no path field, a path field the template doesn't use, JSON and
            form fields together, a field whose markers disagree, or two fields with the same wire name in one
            location. Header names are compared case-insensitively.
    """
    return lambda cls: _route(cls, "GET", url, base_url, auth, headers, retry, timeout, follow_redirects, body, errors)


def post(
    url: str,
    *,
    base_url: str | Default = DEFAULT,
    auth: AuthSetting = DEFAULT,
    headers: Mapping[str, str] | None = None,
    retry: RetrySetting = DEFAULT,
    timeout: TimeoutSetting = DEFAULT,
    follow_redirects: bool | Default = DEFAULT,
    body: BodyEncoding | None = None,
    errors: ErrorClasses | None = None,
) -> Callable[[type[RequestT]], type[RequestT]]:
    """
    Returns a decorator that makes a `BaseRequest` subclass a POST of `url`, with the options of `get`.

    Raises:
        TypeError: When the decorator is applied to a class whose fields can't be placed, as for `get`.
    """
    return lambda cls: _route(cls, "POST", url, base_url, auth, headers, retry, timeout, follow_redirects, body, errors)


def put(
    url: str,
    *,
    base_url: str | Default = DEFAULT,
    auth: AuthSetting = DEFAULT,
    headers: Mapping[str, str] | None = None,
    retry: RetrySetting = DEFAULT,
    timeout: TimeoutSetting = DEFAULT,
    follow_redirects: bool | Default = DEFAULT,
    body: BodyEncoding | None = None,
    errors: ErrorClasses | None = None,
) -> Callable[[type[RequestT]], type[RequestT]]:
    """
    Returns a decorator that makes a `BaseRequest` subclass a PUT of `url`, with the options of `get`.

    Raises:
        TypeError: When the decorator is applied to a class whose fields can't be placed, as for `get`.
    """
    return lambda cls: _route(cls, "PUT", url, base_url, auth, headers, retry, timeout, follow_redirects, body, errors)


def patch(
    url: str,
    *,
    base_url: str | Default = DEFAULT,
    auth: AuthSetting = DEFAULT,
    headers: Mapping[str, str] | None = None,
    retry: RetrySetting = DEFAULT,
    timeout: TimeoutSetting = DEFAULT,
    follow_redirects: bool | Default = DEFAULT,
    body: BodyEncoding | None = None,
    errors: ErrorClasses | None = None,
) -> Callable[[type[RequestT]], type[RequestT]]:
    """
    Returns a decorator that makes a `BaseRequest` subclass a PATCH of `url`, with the options of `get`.

    Raises:
        TypeError: When the decorator is applied to a class whose fields can't be placed, as for `get`.
    """
    return lambda cls: _route(cls, "PATCH", url, base_url, auth, headers, retry, timeout, follow_redirects, body, errors)


def delete(
    url: str,
    *,
    base_url: str | Default = DEFAULT,
    auth: AuthSetting = DEFAULT,
    headers: Mapping[str, str] | None = None,
    retry: RetrySetting = DEFAULT,
    timeout: TimeoutSetting = DEFAULT,
    follow_redirects: bool | Default = DEFAULT,
    body: BodyEncoding | None = None,
    errors: ErrorClasses | None = None,
) -> Callable[[type[RequestT]], type[RequestT]]:
    """
    Returns a decorator that makes a `BaseRequest` subclass a DELETE of `url`, with the options of `get`.

    Raises:
        TypeError: When the decorator is applied to a class whose fields can't be placed, as for `get`.
    """
    return lambda cls: _route(cls, "DELETE", url, base_url, auth, headers, retry, timeout, follow_redirects, body, errors)


def _form_value(value: Any) -> Any:
    if isinstance(value, bool):
        return "true" if value else "false"
    return value


def placements(cls: type[BaseRequest[Any]], method: str, url: str, body: BodyEncoding | None) -> dict[str, tuple[Location, str]]:
    """
    Where each field of `cls` goes and its name on the wire, raising `TypeError` for placements that can't be sent: a
    URL template parameter without a path field, a path field outside the template, JSON and form fields together, a
    field with markers that disagree, or two fields with one wire name in the same place (headers case-insensitively).
    Body fields are JSON unless `body="form"` or a `Form()` field makes them form-encoded.
    """
    template_names = _template_names(url)
    result: dict[str, tuple[Location, str]] = {}
    marked: dict[Location, list[str]] = {"body": [], "form": []}
    for name, info in cls.model_fields.items():
        params = [item for item in info.metadata if isinstance(item, Param)] + _nested_params(info.annotation)
        if len({(item.location, item.alias) for item in params}) > 1:
            raise TypeError(f"{cls.__name__}.{name} has markers that place it differently")
        param = next(iter(params), None)
        wire_name = (param.alias if param else None) or info.serialization_alias or name
        if param:
            location = param.location
            marked.get(location, []).append(name)
        elif name in template_names or wire_name in template_names:
            # A URL template names its parameters in Python, so the field name fills it even when an alias is set.
            location = "path"
            wire_name = name if name in template_names else wire_name
        else:
            location = "query" if method in BODYLESS_METHODS else "body"
        explicit_alias = (param.alias if param else None) or info.serialization_alias
        if location == "header" and not explicit_alias:
            wire_name = name.replace("_", "-")
        result[name] = (location, wire_name)
    path_names = {wire for location, wire in result.values() if location == "path"}
    if missing := template_names - path_names:
        raise TypeError(f"{cls.__name__} has no path fields for URL template parameters {sorted(missing)}")
    if extra := path_names - template_names:
        raise TypeError(f"{cls.__name__} has path fields {sorted(extra)} that the URL template {url!r} doesn't use")
    encoding: BodyEncoding = body or ("form" if marked["form"] else "json")
    body_location: Location = "form" if encoding == "form" else "body"
    if conflicting := marked["body" if encoding == "form" else "form"]:
        marker = "Body()" if encoding == "form" else "Form()"
        raise TypeError(
            f"{cls.__name__} has {marker} fields {sorted(conflicting)} in a {encoding} body; a body is one or the other"
        )
    placed: dict[str, tuple[Location, str]] = {
        name: (body_location, wire) if location in ("body", "form") else (location, wire)
        for name, (location, wire) in result.items()
    }
    seen: dict[tuple[Location, str], str] = {}
    for name, (location, wire) in placed.items():
        key = (location, wire.lower() if location == "header" else wire)
        if (other := seen.setdefault(key, name)) != name:
            raise TypeError(f"{cls.__name__}.{other} and {cls.__name__}.{name} are both the {location} parameter {wire!r}")
    return placed


def _nested_params(annotation: Any) -> list[Param]:
    """
    The markers Pydantic doesn't lift into `FieldInfo.metadata`: inside a type alias (`type Token = Annotated[str,
    Header()]`, or a generic one such as `Tagged[str]`), a nested `Annotated`, or a union member (`Annotated[str,
    Header()] | None`). All of them are returned, so the caller can reject markers that disagree.
    """
    if isinstance(annotation, TYPE_ALIAS_TYPES):
        return _nested_params(getattr(annotation, "__value__"))
    origin = get_origin(annotation)
    if isinstance(origin, TYPE_ALIAS_TYPES):
        # A parametrized generic alias: which marker applies doesn't depend on the type arguments.
        return _nested_params(getattr(origin, "__value__"))
    if origin is Annotated:
        markers = [item for item in annotation.__metadata__ if isinstance(item, Param)]
        return markers + _nested_params(get_args(annotation)[0])
    if origin in (Union, types.UnionType):
        return [marker for arg in get_args(annotation) for marker in _nested_params(arg)]
    return []


def _template_names(url: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(url) if name}


def build(request: BaseRequest[Any], base_url: str) -> PreparedRequest:
    """The request to send for `request`, before any client or call headers are added."""
    grouped: dict[Location, dict[str, Any]] = {"path": {}, "query": {}, "header": {}, "body": {}, "form": {}}
    request_class = type(request)
    for name, (location, wire_name) in placements(
        request_class, request.__method__, request.__url__, request_class.__body__
    ).items():
        # One field at a time, so two fields can't collide on a serialization alias; by alias, so nested models use the
        # API's names too. An excluded field dumps to nothing.
        dumped = request.model_dump(mode="json", by_alias=True, include={name})
        if not dumped:
            continue
        (value,) = dumped.values()
        if location in ("query", "form", "header") and _structured(value):
            raise TypeError(
                f"{request_class.__name__}.{name} is a {location} parameter, which takes a value or a list of values, "
                f"not {type(value).__name__} {value!r}"
            )
        grouped[location][wire_name] = value
    path_values = grouped["path"]
    if missing := sorted(name for name in _template_names(request.__url__) if path_values.get(name) is None):
        raise ValueError(f"{request_class.__name__} has no value for URL template parameters {missing}")
    path = request.__url__.format(**{name: _quote_path_value(value) for name, value in path_values.items()})
    url = path if path.startswith(("http://", "https://")) else base_url.rstrip("/") + "/" + path.lstrip("/")
    # A fragment only means something to a browser, and the query has to come before it.
    url = urlsplit(url)._replace(fragment="").geturl()
    if query := _urlencode(grouped["query"]):
        url += ("&" if "?" in url else "?") + query
    headers = [(name, _header_value(value)) for name, value in grouped["header"].items() if value is not None]
    content_type: str | None = None
    body = None
    if grouped["form"]:
        content_type, body = "application/x-www-form-urlencoded", _urlencode(grouped["form"]).encode()
    elif json_body := {name: value for name, value in grouped["body"].items() if value is not None}:
        # As `model_dump_json` does: NaN and infinity are `null` unless the model's `ser_json_inf_nan` says otherwise,
        # since JSON has no such numbers.
        inf_nan = request.model_config.get("ser_json_inf_nan", "null")
        content_type, body = "application/json", pydantic_core.to_json(json_body, inf_nan_mode=inf_nan)
    # A `Content-Type` header field (`application/merge-patch+json`, say) names the body's type more precisely.
    if content_type and not any(name.lower() == "content-type" for name, _ in headers):
        headers.append(("Content-Type", content_type))
    return PreparedRequest(request.__method__, url, tuple(headers), body)


def _structured(value: Any) -> bool:
    """Whether `value` is more than a scalar or a list of scalars, so it has no query, form or header encoding."""
    return isinstance(value, dict) or (isinstance(value, list) and any(isinstance(item, (dict, list)) for item in _items(value)))


def _items(value: Any) -> list[Any]:
    """`value` as a list of repeated values: itself if it is a list, else alone."""
    checked: object = value  # Narrowing `value` itself would type the items as unknown to pyright.
    return cast(list[Any], value) if isinstance(checked, list) else [value]


def _header_value(value: Any) -> str:
    if isinstance(value, list):
        return ", ".join(str(_form_value(item)) for item in _items(value) if item is not None)
    return str(_form_value(value))


def _urlencode(data: Mapping[str, Any]) -> str:
    pairs: list[tuple[str, Any]] = []
    for key, value in data.items():
        for item in _items(value):
            if item is not None:
                pairs.append((key, _form_value(item)))
    return urlencode(pairs)


def parse_response(request: BaseRequest[T], response: Response) -> T:
    """Validates `response` into the request's response type, raising `HTTPStatusError` unless the status is 2xx."""
    if not 200 <= response.status_code < 300:
        raise HTTPStatusError(request, response)
    # `__response_model__` is the runtime record of `T` (see `BaseRequest.__pydantic_init_subclass__`), which a type
    # checker can't connect to the type parameter.
    response_model = cast(type[T], request.__response_model__)
    if response_model is Response:
        return cast(T, response)
    if response_model is bytes:
        return cast(T, response.body)
    adapter = TypeAdapter(response_model)
    if response_model is str:
        return adapter.validate_python(response.body)
    if not response.body:
        # No body, as with a 204, is `None` for a `None` or optional response type; other types reject it.
        return adapter.validate_python(None)
    return adapter.validate_json(response.body)


def fetch(request: BaseRequest[T]) -> Generator[BaseRequest[Any], Response, T]:
    """
    Sends a request model from inside an `Auth.flow` and returns its validated response:
    `token = yield from fetch(GetToken(client_id=..., client_secret=...))`.

    The client prepares the request with its `base_url` and headers and the request class's own route settings, and
    runs only the route's `auth`, never the client's default auth, which would need the credentials being fetched. The
    request has no retries of its own: a failure is retried, or not, by the policy of the call the flow is for.

    Raises:
        HTTPStatusError: The response is not 2xx: the first matching error class from the request class's, then the
            client's `errors`, raised here so the flow can catch it. A failure with no usable response, such as a
            timeout, is not raised here: it ends the whole exchange, and `send` raises it.
        pydantic.ValidationError: The response body doesn't validate as the response type. The flow can catch it too.
    """
    response = yield request
    return parse_response(request, response)


def _quote_path_value(value: object) -> str:
    """
    Percent-encodes a path field's value, `/` included, so it stays within its segment. Dots are encoded too when they
    are the whole value: servers and proxies resolve a `.` or `..` segment, which would send the request elsewhere.
    """
    quoted = quote(str(_form_value(value)), safe="")
    return quoted.replace(".", "%2E") if quoted and set(quoted) == {"."} else quoted
