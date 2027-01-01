"""
Command-line interfaces built from `ApiClient` subclasses. Needs the `cli` extra: `pip install 'httpdantic[cli]'`.
"""

from ._cli import ClientFactory, cli
from ._public import publish as _publish

__all__ = ["ClientFactory", "cli"]

_publish(__name__, __all__, globals())
