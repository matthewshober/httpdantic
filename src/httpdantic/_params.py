from dataclasses import dataclass
from typing import Literal, TypeAlias

Location: TypeAlias = Literal["path", "query", "header", "body", "form"]


@dataclass(frozen=True, kw_only=True)
class Param:
    """
    Where a request field goes, given as `Annotated` metadata: `token: Annotated[str, Header()]`. `alias` is the name
    sent on the wire when it differs from the field name.
    """

    location: Location
    alias: str | None = None


def Path(*, alias: str | None = None) -> Param:
    """A field that fills the URL template parameter of the same name (or `alias`)."""
    return Param(location="path", alias=alias)


def Query(*, alias: str | None = None) -> Param:
    """A field sent in the query string, whatever the method."""
    return Param(location="query", alias=alias)


def Header(*, alias: str | None = None) -> Param:
    """A field sent as a header, named `alias` or the field name with underscores as hyphens."""
    return Param(location="header", alias=alias)


def Body(*, alias: str | None = None) -> Param:
    """A field sent in a JSON body, whatever the method."""
    return Param(location="body", alias=alias)


def Form(*, alias: str | None = None) -> Param:
    """A field sent in a form-encoded body. The request's other body fields are form-encoded with it."""
    return Param(location="form", alias=alias)
