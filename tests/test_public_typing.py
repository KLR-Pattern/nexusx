"""Type-contract guards for the public decorators (mypy-driven).

``@query`` / ``@mutation`` are the entry point of "typed methods -> GraphQL /
MCP / REST", so the decorated method must keep its real signature. Before the
ParamSpec rewrite both decorators were typed ``(Callable[..., Any]) ->
classmethod[Any, Any, Any]``: every parameter and the return type collapsed to
``Any``, and wrong arguments were accepted silently by type checkers.

These tests assert both directions:
- the bound method exposes the parameter names/types and the return type;
- a wrong argument is a type error (it was not, before the fix);
- ``nexusx`` is analysed rather than skipped (``import-untyped``), i.e. the
  shipped ``py.typed`` marker is effective.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]

FIXTURE = '''\
from __future__ import annotations

from sqlmodel import SQLModel

from nexusx import mutation, query


class User(SQLModel, table=False):
    id: int = 1
    name: str = "x"

    @query
    async def get_all(cls, limit: int = 10) -> list["User"]:
        return []

    @query
    async def get_by_id(cls, id: int) -> "User | None":
        return None

    @mutation
    async def create(cls, name: str) -> "User":
        raise NotImplementedError


async def main() -> None:
    reveal_type(User.get_all)
    reveal_type(User.get_by_id)
    await User.get_all(limit="not-an-int")
    await User.get_by_id("1")
'''


@pytest.fixture(scope="module")
def mypy_output(tmp_path_factory) -> str:
    """Run mypy --strict over the fixture and return its combined output."""
    pytest.importorskip("mypy", reason="mypy is required for the type-contract checks")
    tmp = tmp_path_factory.mktemp("typing")
    fixture = tmp / "decorator_fixture.py"
    fixture.write_text(FIXTURE, encoding="utf-8")

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--strict",
            # Analyse nexusx (types available) but don't report its own errors.
            "--follow-imports=silent",
            "--cache-dir",
            str(tmp / ".mypy_cache"),
            str(fixture),
        ],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )
    output = proc.stdout + proc.stderr
    assert output, "mypy produced no output"
    return output


def test_query_preserves_parameters_and_return_type(mypy_output):
    """`User.get_all` is `(limit: int = 10) -> Coroutine[..., list[User]]`."""
    assert "def (limit: int" in mypy_output, (
        "@query lost the parameter signature (expected `def (limit: int ...`)"
        f"\n{mypy_output}"
    )
    assert "def (limit: Any" not in mypy_output, (
        "@query still collapses parameters to Any"
    )
    assert "-> typing.Coroutine" in mypy_output, (
        "@query lost the return type"
    )
    assert "list[" in mypy_output, "@query lost the list element type"


def test_query_drops_cls_from_the_bound_signature(mypy_output):
    """`cls` is bound by the classmethod: callers must not pass it."""
    assert "def (id: int)" in mypy_output, (
        f"`User.get_by_id` should bind as `(id: int)`\n{mypy_output}"
    )
    assert "cls" not in mypy_output.split("Revealed type is", 1)[-1], (
        "`cls` leaked into the bound signature"
    )


def test_wrong_arguments_are_rejected(mypy_output):
    """Two intentional call-site errors, and no other errors."""
    assert 'Argument "limit" has incompatible type "str"; expected "int"' in mypy_output
    assert 'Argument 1 has incompatible type "str"; expected "int"' in mypy_output
    assert "Found 2 errors" in mypy_output, (
        "unexpected error set — the fixture should produce exactly the two "
        f"intentional arg-type errors\n{mypy_output}"
    )


def test_nexusx_is_analysed_not_skipped(mypy_output):
    """`py.typed` is effective: mypy does not fall back to `import-untyped`."""
    assert "import-untyped" not in mypy_output, (
        "mypy skipped nexusx entirely (missing py.typed?)"
        f"\n{mypy_output}"
    )
