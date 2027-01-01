# Contributing

## Setup

```sh
scripts/install   # installs uv if missing, syncs the environment, installs the git hooks
```

The project uses [uv](https://docs.astral.sh/uv/). It supports Python 3.11 and newer, and development uses Python 3.14 (`.python-version`). Change dependencies with `uv add` / `uv remove`; don't hand-edit `uv.lock`.

## Supporting Python 3.11

All code, including tests, examples and the docs, runs on Python 3.11, so it can't use newer syntax:

- Generics use `TypeVar` and `ParamSpec` from `typing_extensions`, not `class Name[T]` or `type` statements; type aliases use `TypeAlias`. mypy doesn't support `infer_variance=True`, so class type variables are invariant.
- `override` and other newer typing helpers come from `typing_extensions`.
- Modules in `src` don't use `from __future__ import annotations`: `publish()` moves each exported class to its public module, where string annotations would not resolve at runtime (`test_public_api.py` checks this). Quote a forward reference instead, and keep quoted names importable from the public module. Ruff's `TC004` flags a type-checking-only import used in an annotation, which runs on import before Python 3.14.

The type checkers target Python 3.11 (`pyproject.toml`), so they flag standard-library APIs added later. CI also runs the tests and each checker against every version from 3.11 to 3.15. To run the tests on another version locally, give it its own environment:

```sh
UV_PROJECT_ENVIRONMENT=.scratch/venv-3.11 uv run --python 3.11 pytest
```

When Python 3.11 reaches end of life (October 2027), raise the floor to 3.12 and switch to the `class Name[T]` syntax, except for type parameter defaults, which need 3.13.

## Checks

```sh
uv run --frozen prek run --all-files                  # every pre-commit hook
uv run --frozen pytest                                # runtime tests
uv run --frozen pytest tests/test_api_client.py::test_auth_precedence
```

The hooks run the `uv.lock` check, ruff (lint and format), ty, pyright (strict), mypy (strict), and `pyright --verifytypes`. CI runs the same checks plus pytest on every supported Python, actionlint, shellcheck and Checkov.

## Public API

Implementation lives in the `_`-prefixed modules, which are private. Users import from `httpdantic`, which holds the core API (the client, request models and parameter markers), or from one of its public submodules: `httpdantic.auth`, `httpdantic.retry`, `httpdantic.concurrent`, `httpdantic.cli` and `httpdantic.testing`. Each public module only re-exports names and lists them in `__all__`. `httpdantic.cli` needs the optional `cli` extra (Typer and Rich). The dev group installs it through `httpdantic[cli]`, so the checks and tests cover it.

- Every name has exactly one public home, so docs and autocomplete agree on where it lives. [`tests/test_public_api.py`](tests/test_public_api.py) fails if a name is exported twice.
- Tests import from the public modules too. Ruff bans imports of the private modules outside the package, so add any new private module to `[tool.ruff.lint.flake8-tidy-imports.banned-api]` in `pyproject.toml`.
- `pyright --verifytypes httpdantic` fails unless every exported symbol is fully typed.
- Every exported class and function, and each of their public methods, has a docstring, on itself or on an httpdantic base class it overrides; `tests/test_public_api.py` checks this. Docstrings are mostly prose, with a first sentence that works as an editor tooltip. The signature already gives the parameters and types, so add a Google-style `Args`, `Returns` or `Yields` section only for what it can't say. Methods that send requests or read responses end with a `Raises:` section naming each exception a caller can see and when it's raised, such as on `await`, on entering a `with` block or once iteration starts. A method that only delegates points to the method it delegates to rather than repeating its list.
- The package ships `py.typed`. Without it, type checkers treat the installed package as untyped.

## Runtime tests

The guides explain the library to its users; the tests are what keeps it working. Each test file covers one topic (`test_placement.py` for where fields go, `test_resending.py` for when a request is sent again), and within a file the tests for one rule sit together, with the plain case first. Split a file by topic once it grows past about 400 lines.

A test earns its place by catching a regression that no other test would:

- **It fails without the change it comes with.** Check by reverting the source and running it before you commit.
- **Its name states the behavior it protects**, such as `test_a_post_whose_auth_changes_its_url_is_not_resent`, so a failure says what broke.
- **One rule per test.** The same rule with other inputs is a `pytest.mark.parametrize` case of the existing test, not a new one. A test that checks several unrelated rules should be split.
- **One test for both clients.** When the async client has its own code for a rule, the test is `@pytest.mark.anyio async def` and checks the sync client, then the async one.
- **Nothing Pydantic or the type checkers already guarantee.** The [typing tests](#typing-tests) cover types.
- **Properties for input-heavy logic.** Where many inputs should behave alike, such as how a body is split into chunks or what a path value may contain, write a [Hypothesis](https://hypothesis.readthedocs.io) property instead of a list of hand-picked cases, with `@example` for the cases worth naming. Skip properties whose reference would be the implementation itself, such as comparing redirect URLs with `urljoin`.

Property tests run the same examples every time, so a failure in CI reproduces locally. To search harder after changing the code they cover, set `HYPOTHESIS_PROFILE=explore`:

```sh
HYPOTHESIS_PROFILE=explore uv run --frozen pytest tests/test_streaming.py
```

To find code no test protects, run mutation testing now and then: mutmut makes small changes to the source and reports each one ("mutant") the tests still pass. Most survivors are harmless, such as a changed error message, but some are missing cases. It is slow, so it isn't part of the checks; name a module to test one at a time:

```sh
uv run --frozen --with mutmut mutmut run "httpdantic._redirects*"
uv run --frozen --with mutmut mutmut results          # the mutants that survived
uv run --frozen --with mutmut mutmut show <mutant>    # the change one of them made
```

## Typing tests

The typed API is the point of this library, so its types are tested directly, not only through runtime behavior. The files in [`tests/typing/`](tests/typing/) are never executed: pytest only collects `test_*.py`. ty, pyright and mypy all check them, because users run different checkers and the checkers don't always agree.

- **Positive cases** use `assert_type(expr, Expected)`. A ParamSpec with named or keyword-only parameters can't be written in `assert_type`, so check those signatures through calls, or by assigning to an annotated variable.
- **Negative cases** are calls that must be rejected. Each carries one ignore per checker, naming that checker's specific rule:

  ```python
  client.get_repo(1, "hello")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
  ```

  Each checker honors only its own syntax and fails on unused ignores. If a change makes a bad call type-check, that checker reports its ignore as unused.
- **A known gap in one checker** gets an ignore for that checker only, with a comment saying why. When the checker is fixed, the ignore becomes unused and fails, signalling that it can be removed. If one checker accepts a call the others reject, leave that checker's ignore off and say why in a comment.

When you change a typed API, confirm that the typing tests catch a regression: break the signature and check that all three checkers fail.

### Where documentation goes

Each explanation has one home, chosen by the reader's question, and other places link to it or summarize it in a sentence:

| Question | Home |
|---|---|
| Why try it? | The README: the pitch, installation, one sync and async quickstart, linked features and stability. |
| How do I do a task? | A guide in `docs/`: a concrete problem, the smallest useful example, what happens, and the decisions and hazards that affect the next step. A guide must work without opening the source. |
| How does a whole client fit together? | `examples/`, with comments only for the API's own quirks. Client and request class docstrings there are also the CLI's help. |
| What can I rely on when calling or overriding this? | The public docstring: behavior beyond the signature, defaults that matter, lifecycle, and exceptions with when they're raised. |
| Why is it built this way? | A private docstring or a comment: invariants, cleanup ownership and tradeoffs. |
| How do I maintain it? | This file, and `AGENTS.md` for architecture. |

Repeat a short warning wherever leaving it out could leak a credential, apply a write twice, lose data, or leave a task running or a stream open.

### Examples in the docs

The README is the pitch and a quickstart; each feature's details go in a guide in [`docs/`](docs/README.md), listed in the guides index. [`tests/test_docs.py`](tests/test_docs.py) joins the Python blocks of the README and then every guide, in the order of its `DOCS` list, into one module and type-checks it with all three checkers, and fails if a doc is missing from that list. It never runs the examples, because they call real APIs. A line like `repos = github.list_repos(user="octocat")  # list[Repo]` is a claim about a type: the test adds `assert_type(repos, list[Repo])` after it. A guide's blocks can use names from the README and from earlier guides; say where such a name comes from, so each guide still reads on its own. Since it is one module, a name keeps one type across every doc: give a variable a new name rather than reuse one with another type. Code that can't be type-checked, such as the httpx side of a comparison, goes in a `py` block, which the test skips.

## Examples

[`examples/`](examples/) holds complete clients for real APIs that need no key. They are type-checked with the rest of the code, and [`tests/test_examples.py`](tests/test_examples.py) runs them against the live APIs when `HTTPDANTIC_LIVE_TESTS=1` is set:

```sh
HTTPDANTIC_LIVE_TESTS=1 uv run pytest tests/test_examples.py
```

[`examples/dummyjson_cli.py`](examples/dummyjson_cli.py) is the same client as a command line; try it with `uv run examples/dummyjson_cli.py --help`.

Run the live test after changing an example or the docs, which shares the example's DummyJSON API. CI doesn't run it, so a third-party outage can't fail a build.

## Commit messages

Commits to `main` follow [Conventional Commits](https://www.conventionalcommits.org/): `feat: add streaming responses`, `fix: release the connection after a retry`, `docs: ...`, `test: ...`, `refactor: ...`, `chore: ...`. Mark a breaking change with `!` (`feat!: rename Endpoint.paginate`). Releases are versioned from these types, so a user-visible change needs `feat` or `fix`; until 1.0, a breaking change bumps the minor version.

Changes reach `main` as squash-merged pull requests. A pull request with one commit keeps that commit's message; with more, the pull request's title becomes the commit's title, so it follows the same format. The [release notes](https://github.com/matthewshober/httpdantic/releases) are built from these messages: each `feat` and `fix` subject becomes an entry, and a `BREAKING CHANGE:` footer is copied in full, so write the footer as upgrade instructions that say what users change (`BREAKING CHANGE: Proxy comes from httpcore2 instead of httpcore.`). To correct a merged commit's entry before it is released, put the replacement message between `BEGIN_COMMIT_OVERRIDE` and `END_COMMIT_OVERRIDE` lines in its pull request's description.

## Releases

[release-please](https://github.com/googleapis/release-please) keeps a release PR open that bumps the version in `pyproject.toml` and `uv.lock` to the next one those commits call for. Merging it tags the release, creates the GitHub release with notes from the commits, and publishes the package to PyPI through trusted publishing ([release.yml](.github/workflows/release.yml)). Only `feat`, `fix`, `perf`, `deps` and `revert` commits, or a breaking change of any type, start a release; a README change reaches PyPI with the next one. Don't change the version by hand.
