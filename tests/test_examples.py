"""
Runs the examples against the real APIs they call. They need network access, so they only run when
`HTTPDANTIC_LIVE_TESTS=1` is set; CI type-checks the examples on every run instead.
"""

import asyncio
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import ModuleType

import pytest
from typer.testing import CliRunner

EXAMPLES = Path(__file__).parent.parent / "examples"

pytestmark = pytest.mark.skipif(os.environ.get("HTTPDANTIC_LIVE_TESTS") != "1", reason="set HTTPDANTIC_LIVE_TESTS=1")


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, EXAMPLES / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # Pydantic resolves the module's models through `sys.modules`.
    spec.loader.exec_module(module)
    return module


def test_dummyjson_example_runs() -> None:
    example = load("dummyjson")
    example.run_sync()
    asyncio.run(example.run_async())


def test_dummyjson_cli_example_runs() -> None:
    load("dummyjson")
    app = load("dummyjson_cli").app
    product = CliRunner().invoke(app, ["get-product", "1"])
    assert product.exit_code == 0, product.output
    assert json.loads(product.output)["id"] == 1
    me = CliRunner().invoke(app, ["get-me"])
    assert json.loads(me.output)["username"] == "emilys"
    missing = CliRunner().invoke(app, ["get-product", "999999"])
    assert missing.exit_code == 1
