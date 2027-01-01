import inspect
import typing

from pydantic import TypeAdapter

import httpdantic
import httpdantic.auth
import httpdantic.cli
import httpdantic.concurrent
import httpdantic.retry
import httpdantic.testing

PUBLIC_MODULES = [httpdantic, httpdantic.auth, httpdantic.cli, httpdantic.concurrent, httpdantic.retry, httpdantic.testing]


def test_every_name_has_one_public_home() -> None:
    homes: dict[str, list[str]] = {}
    for module in PUBLIC_MODULES:
        for name in module.__all__:
            assert hasattr(module, name), f"{module.__name__}.__all__ lists missing {name}"
            homes.setdefault(name, []).append(module.__name__)
    assert {name: modules for name, modules in homes.items() if len(modules) > 1} == {}


def test_exported_names_report_their_public_module() -> None:
    for module in PUBLIC_MODULES:
        for name in module.__all__:
            value = getattr(module, name)
            if callable(value) and value.__module__.startswith("httpdantic"):
                assert value.__module__ == module.__name__, f"{module.__name__}.{name}"
    assert httpdantic.ConnectionPool.__module__ == "httpcore2"


def test_exported_annotations_resolve_at_runtime() -> None:
    for module in PUBLIC_MODULES:
        for name in module.__all__:
            value = getattr(module, name)
            if inspect.isclass(value) or inspect.isfunction(value):
                typing.get_type_hints(value)
    typing.get_type_hints(httpdantic.auth.Auth.flow)
    assert TypeAdapter(httpdantic.Param).validate_python({"location": "path"}) == httpdantic.Param(location="path")


def test_public_modules_expose_only_their_all() -> None:
    for module in PUBLIC_MODULES:
        extra = {name for name in dir(module) if not name.startswith("_")} - set(module.__all__)
        assert extra <= {"auth", "cli", "concurrent", "retry", "testing"}, f"{module.__name__} exposes {extra}"


def _is_ours(value: object) -> bool:
    return getattr(value, "__module__", "").startswith("httpdantic")


def _own_doc(member: object) -> str | None:
    function = member.fget if isinstance(member, property) else getattr(member, "__func__", member)
    return getattr(function, "__doc__", None)


def _documented_in_package(cls: type, name: str) -> bool:
    # A builtin or third-party base's docstring, such as `object.__call__`'s, doesn't describe the override.
    return any(name in vars(base) and _own_doc(vars(base)[name]) for base in cls.__mro__ if _is_ours(base))


def test_public_api_is_documented() -> None:
    undocumented: list[str] = []
    for module in PUBLIC_MODULES:
        for name in module.__all__:
            value = getattr(module, name)
            if not _is_ours(value) or not (inspect.isclass(value) or inspect.isfunction(value)):
                continue
            if not (vars(value).get("__doc__") if inspect.isclass(value) else value.__doc__):
                undocumented.append(f"{module.__name__}.{name}")
            if not inspect.isclass(value):
                continue
            for attribute in dir(value):
                if attribute.startswith("_") and attribute != "__call__":
                    continue
                owner = next(base for base in value.__mro__ if attribute in vars(base))
                member = vars(owner)[attribute]
                is_method = inspect.isfunction(member) or isinstance(member, (property, classmethod, staticmethod))
                if _is_ours(owner) and is_method and not _documented_in_package(value, attribute):
                    undocumented.append(f"{module.__name__}.{name}.{attribute}")
    assert undocumented == []
