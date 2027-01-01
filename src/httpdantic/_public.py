from collections.abc import Iterable, Mapping


def publish(module: str, names: Iterable[str], namespace: Mapping[str, object]) -> None:
    """
    Sets `__module__` on the classes and functions a public module exports, so tracebacks, reprs and docs show
    `httpdantic.HTTPStatusError` rather than the private module that defines it. Names from other packages keep theirs.
    """
    for name in names:
        value = namespace[name]
        if callable(value) and getattr(value, "__module__", "").startswith("httpdantic._"):
            value.__module__ = module
