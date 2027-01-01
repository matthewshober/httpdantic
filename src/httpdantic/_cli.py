import dataclasses
import inspect
import json
import math
import sys
import types
from collections.abc import Callable, Collection, Mapping
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Literal, TypeAlias, Union, cast, get_args, get_origin, is_typeddict
from uuid import UUID

from httpcore2 import ConnectionPool
from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic.fields import FieldInfo

from ._api_client import ApiClient, Endpoint
from ._exceptions import HTTPError
from ._models import Response
from ._request import BaseRequest, placements

try:
    import typer
    from rich.console import Console
except ModuleNotFoundError as error:  # pragma: no cover
    raise ModuleNotFoundError(
        "httpdantic.cli needs the optional cli dependencies: install `httpdantic[cli]`", name=error.name
    ) from error

InputFormat: TypeAlias = Literal["text", "json", "json or text"]
"""How a command reads an option's value: as Typer parsed it, as JSON, or as JSON when it parses and text otherwise."""

ClientFactory: TypeAlias = Callable[[ConnectionPool], ApiClient[ConnectionPool]]

TYPER_SCALARS: tuple[type, ...] = (str, int, float, bool, Path, UUID, datetime)
"""Types Typer parses itself. Other scalars (dates, decimals, literals) arrive as strings for Pydantic to validate."""

FAILURES = (HTTPError, ValidationError)
"""
Errors reported as a message on stderr and exit code 1 rather than a traceback. A `ValidationError` here is always the
response's: the arguments are validated before the request is sent.
"""


def cli(client_class: type[ApiClient[ConnectionPool]], *, client: ClientFactory | None = None) -> typer.Typer:
    """
    A Typer app with one command per `Endpoint` of `client_class`, inherited ones included, named after the attribute
    with dashes (`get_product` becomes `get-product`). Path fields become positional arguments and every other field an
    option, with `Field(description=...)` as its help. Fields Typer can't parse, such as models and dicts, take JSON.
    The client class's docstring is the app's help, and each request class's docstring its command's.

    Each command opens a new `ConnectionPool`, builds its client with `client(pool)`, sends one request and closes the
    pool. `client` defaults to `client_class`, so pass a factory to set auth or other constructor arguments; it is
    called once per command, so state such as a fetched token lasts one command. Global `--base-url` and `--timeout`
    options set the client instance's, so a request class's own settings still win.

    A structured response prints as JSON with only the fields the API sent, highlighted when stdout is a terminal; a
    `str` response prints as text, and a `bytes` or `Response` one writes its body to stdout unchanged. An `HTTPError`,
    or a response that doesn't validate as its response type, prints its message to stderr and exits with code 1, and
    an invalid argument exits with code 2.
    """
    make_client: ClientFactory = client or client_class
    settings: dict[str, Any] = {}
    app = typer.Typer(no_args_is_help=True, help=_client_doc(client_class))

    @app.callback()
    def options(
        base_url: str | None = typer.Option(None, help=f"Override the base URL ({client_class.base_url or 'none set'})."),
        timeout: float | None = typer.Option(
            None, help="Seconds each phase of a request may wait (connect, read, write), overriding the client's."
        ),
    ) -> None:
        if timeout is not None and not (math.isfinite(timeout) and timeout >= 0):
            raise typer.BadParameter(f"{timeout} is not a number of seconds", param_hint="--timeout")
        settings["base_url"] = base_url
        settings["timeout"] = timeout

    for name, endpoint in _endpoints(client_class).items():
        command = _command(cast(type[BaseRequest[Any]], endpoint.request_class), make_client, settings)
        app.command(name.replace("_", "-"))(command)
    return app


def _client_doc(client_class: type[Any]) -> str | None:
    """The nearest docstring above `ApiClient`, whose own describes the library rather than the API."""
    for cls in client_class.__mro__:
        if cls is ApiClient:
            return None
        if doc := cls.__dict__.get("__doc__"):
            return inspect.cleandoc(doc)
    return None


def _endpoints(client_class: type[Any]) -> dict[str, Endpoint[..., Any]]:
    found: dict[str, Endpoint[..., Any]] = {}
    for cls in reversed(client_class.__mro__):
        for name, value in vars(cls).items():
            if isinstance(value, Endpoint):
                found[name] = value
            else:
                found.pop(name, None)
    return found


def _command(
    request_class: type[BaseRequest[Any]], make_client: ClientFactory, settings: Mapping[str, Any]
) -> Callable[..., None]:
    locations = placements(request_class, request_class.__method__, request_class.__url__, request_class.__body__)
    parameters: list[inspect.Parameter] = []
    formats: dict[str, InputFormat] = {}
    for name, info in request_class.model_fields.items():
        annotation, formats[name] = _cli_type(info.annotation)
        takes_json = formats[name] != "text"
        parameters.append(
            inspect.Parameter(
                name,
                inspect.Parameter.KEYWORD_ONLY,
                default=_typer_default(info, positional=locations[name][0] == "path", takes_json=takes_json),
                annotation=annotation,
            )
        )

    def command(**values: Any) -> None:
        # Typer passes `None` for an option left out. A JSON option given as `null` decodes to `None` and is still sent.
        fields = {name: _parse(name, value, formats[name]) for name, value in values.items() if value is not None}
        try:
            request = request_class.model_validate(fields, by_name=True)
        except ValidationError as error:
            raise typer.BadParameter(_describe(error)) from error
        with ConnectionPool() as pool:
            try:
                client = make_client(pool)
                if base_url := settings.get("base_url"):
                    # On the client rather than the call, so requests its auth flow fetches go to the same place.
                    client.base_url = base_url
                if (timeout := settings.get("timeout")) is not None:
                    client.timeout = timeout
                result = client.send(request)
            except FAILURES as error:
                typer.echo(str(error) or type(error).__name__, err=True)
                raise typer.Exit(1) from error
        _print(request_class.__response_model__, result)

    setattr(command, "__signature__", inspect.Signature(parameters))
    command.__doc__ = request_class.__dict__.get("__doc__") or f"{request_class.__method__} {request_class.__url__}"
    return command


def _cli_type(annotation: Any) -> tuple[Any, InputFormat]:
    """The type Typer parses a field as, and how the command reads the value Typer passes on."""
    inner = _strip_none(annotation)
    if inner in TYPER_SCALARS or (isinstance(inner, type) and issubclass(inner, Enum)):
        return inner, "text"
    origin = get_origin(inner)
    if origin is Literal:
        # Typer parses the literal's value type (`Literal[1, 2]` as int), and Pydantic checks the value itself.
        value_types: set[type[Any]] = {type(value) for value in get_args(inner)}
        return (value_types.pop() if len(value_types) == 1 and value_types <= set(TYPER_SCALARS) else str), "text"
    if origin in (list, set, frozenset):
        (item,) = get_args(inner) or (str,)
        if _strip_none(item) in TYPER_SCALARS:
            return types.GenericAlias(list, (_strip_none(item),)), "text"  # A repeatable option: `--tag a --tag b`.
    if origin in (Union, types.UnionType):
        # A union with a structured member (`str | dict[str, str]`) takes JSON, or text that isn't JSON.
        structured = any(_structured(_strip_none(arg)) for arg in get_args(inner))
        return str, "json or text" if structured else "text"
    return str, "json" if _structured(inner) else "text"


def _structured(annotation: Any) -> bool:
    """Whether a value of this type is written as JSON on the command line."""
    origin = get_origin(annotation)
    return (
        (isinstance(origin, type) and issubclass(origin, Collection) and not issubclass(origin, (str, bytes)))
        or is_typeddict(annotation)
        or (isinstance(annotation, type) and issubclass(annotation, (BaseModel, Mapping)))
        or dataclasses.is_dataclass(cast(object, annotation))
    )


def _strip_none(annotation: Any) -> Any:
    if get_origin(annotation) in (Union, types.UnionType):
        args = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(args) == 1:
            return args[0]
    return annotation


def _typer_default(info: FieldInfo, *, positional: bool, takes_json: bool) -> Any:
    kind = typer.Argument if positional else typer.Option
    help_text = info.description
    if takes_json:
        help_text = f"{help_text} (JSON)" if help_text else "JSON"
    if info.is_required():
        return kind(..., help=help_text, show_default=False)
    # Left out, the option is `None`, so Pydantic applies the field's default as declared rather than as Typer would
    # parse it; the help only shows it.
    default = info.default.value if isinstance(info.default, Enum) else info.default
    shown = info.default_factory is None and not takes_json and default is not None
    return kind(None, help=help_text, show_default=str(default) if shown else False)


def _parse(name: str, value: Any, input_format: InputFormat) -> Any:
    if input_format == "text":
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError as error:
        if input_format == "json or text":
            return value
        raise typer.BadParameter(f"{name} expects JSON: {error}") from error


def _describe(error: ValidationError) -> str:
    return "; ".join(f"{'.'.join(str(part) for part in item['loc']) or 'request'}: {item['msg']}" for item in error.errors())


def _print(response_model: Any, result: Any) -> None:
    if isinstance(result, Response):
        sys.stdout.buffer.write(result.body)
        sys.stdout.flush()
    elif isinstance(result, bytes):
        sys.stdout.buffer.write(result)
        sys.stdout.flush()
    elif isinstance(result, str):
        typer.echo(result)
    else:
        text = TypeAdapter[Any](response_model).dump_json(result, indent=2, exclude_unset=True).decode()
        if sys.stdout.isatty():
            Console().print_json(text)
        else:
            typer.echo(text)
