"""Type-checks the examples in the README and guides with ty, pyright and mypy. They are never executed: they call real APIs."""

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
CODE_BLOCK = re.compile(r"```python\n(.*?)```", re.DOTALL)
# `name = expression  # Type` claims the type of `name`; other comments are prose.
TYPE_COMMENT = re.compile(r"^(?P<indent>\s*)(?P<name>\w+) = .*#\s*(?P<type>[\w\[\], |]+?)\s*$")

DOCS = [
    "README.md",
    "docs/client.md",
    "docs/parameters.md",
    "docs/errors.md",
    "docs/testing.md",
    "docs/auth.md",
    "docs/timeouts-and-retries.md",
    "docs/pagination.md",
    "docs/streaming.md",
    "docs/redirects-and-compression.md",
    "docs/concurrency.md",
    "docs/cli.md",
    "docs/compatibility.md",
    "docs/README.md",
]
"""Every doc, in reading order: a guide's examples build on the README's and on earlier guides'."""

CHECKERS = {
    "ty": ["ty", "check", "--project", str(ROOT)],
    "pyright": ["pyright", "--project", str(ROOT / "pyproject.toml")],
    "mypy": ["mypy", "--config-file", str(ROOT / "pyproject.toml")],
}


def docs_module() -> str:
    """The Python blocks of every doc as one module, with each type comment turned into an `assert_type`."""
    lines = ["# pyright: reportUnusedVariable=false", "from typing import assert_type"]
    blocks = [block for doc in DOCS for block in CODE_BLOCK.findall((ROOT / doc).read_text())]
    for block in blocks:
        for line in block.splitlines():
            lines.append(line)
            if claim := TYPE_COMMENT.match(line):
                lines.append(f"{claim['indent']}assert_type({claim['name']}, {claim['type']})")
    return "\n".join(lines) + "\n"


def test_every_doc_is_checked() -> None:
    assert {str(path.relative_to(ROOT)) for path in (ROOT / "docs").glob("*.md")} | {"README.md"} == set(DOCS)


def test_type_comments_are_checked() -> None:
    claims = [line for line in docs_module().splitlines() if line.lstrip().startswith("assert_type(")]
    assert len(claims) >= 3


@pytest.mark.parametrize("checker", CHECKERS)
def test_examples_type_check(checker: str, tmp_path: Path) -> None:
    module = tmp_path / "docs_examples.py"
    module.write_text(docs_module())
    result = subprocess.run([*CHECKERS[checker], str(module)], cwd=ROOT, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
