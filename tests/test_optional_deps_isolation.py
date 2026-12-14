"""Optional dependency isolation: `import nexusx` must work with zero extras.

fastmcp (and the `mcp` package that rides with it) is an **optional** dependency
(`nexusx[fastmcp]`). A module-level import anywhere on the `nexusx` import path
makes `pip install nexusx` unusable, so the import graph is verified in a fresh
interpreter with those modules blocked.

The blocker is an ``importlib.abc.MetaPathFinder`` that raises on ``find_spec``.
The legacy ``find_module`` / ``load_module`` hooks are silently ignored on
Python 3.12+, which would let a regression through as a false green.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]

BLOCKED_MODULES = ("fastmcp", "mcp", "typer", "httpx")

_CHILD_SCRIPT = r'''
import importlib.abc as ia
import json
import sys

BLOCKED = set(json.loads(sys.argv[1]))


class Blocker(ia.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in BLOCKED:
            raise ImportError(f"blocked optional dependency: {fullname}")
        return None


sys.meta_path.insert(0, Blocker())

result = {}

import nexusx  # noqa: E402  — must survive without any extra

result["import_nexusx"] = True
result["public_names"] = sorted(
    name
    for name in (
        "create_use_case_graphql_mcp_server",
        "create_use_case_cli",
        "create_use_case_jsonrpc_router",
        "create_use_case_voyager",
        "LoaderDep",
    )
    if hasattr(nexusx, name)
)

import nexusx.mcp  # noqa: E402
import nexusx.mcp.annotations  # noqa: E402
import nexusx.use_case  # noqa: E402

result["submodules_imported"] = True
result["leaked_optional_modules"] = sorted(m for m in BLOCKED if m in sys.modules)

try:
    nexusx.mcp.annotations.read_only()
except ImportError as exc:
    result["annotations_error"] = str(exc)
else:
    result["annotations_error"] = None

try:
    nexusx.create_use_case_graphql_mcp_server([], name="isolated")
except ImportError as exc:
    result["builder_error"] = str(exc)
else:
    result["builder_error"] = None

print("<<<RESULT>>>" + json.dumps(result))
'''


def _run_isolated_blind() -> dict:
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD_SCRIPT, json.dumps(list(BLOCKED_MODULES))],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, (
        "a module-level import of an optional dependency is back on the nexusx "
        f"import path.\n--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}"
    )
    marker = "<<<RESULT>>>"
    assert marker in proc.stdout, f"child produced no result: {proc.stdout!r}"
    payload = proc.stdout.split(marker, 1)[1].strip().splitlines()[0]
    return json.loads(payload)


@pytest.fixture(scope="module")
def isolated() -> dict:
    return _run_isolated_blind()


def test_import_nexusx_without_extras(isolated):
    """`import nexusx` succeeds with fastmcp / mcp / typer / httpx blocked."""
    assert isolated["import_nexusx"] is True


def test_no_optional_module_is_imported_eagerly(isolated):
    """Nothing from the optional extras may land in sys.modules as a side effect."""
    assert isolated["leaked_optional_modules"] == [], (
        "importing nexusx eagerly imported optional dependencies: "
        f"{isolated['leaked_optional_modules']}"
    )


def test_public_entry_points_exist_without_extras(isolated):
    """The builder/CLI/JSON-RPC/Voyager entry names are still reachable."""
    assert isolated["public_names"] == [
        "LoaderDep",
        "create_use_case_cli",
        "create_use_case_graphql_mcp_server",
        "create_use_case_jsonrpc_router",
        "create_use_case_voyager",
    ]


def test_submodules_import_without_extras(isolated):
    assert isolated["submodules_imported"] is True


def test_missing_extra_error_is_actionable(isolated):
    """The failure surfaces at call time, naming the extra to install."""
    for key in ("annotations_error", "builder_error"):
        message = isolated[key]
        assert message is not None, f"{key} should raise ImportError without fastmcp"
        assert "nexusx[fastmcp]" in message, (
            f"{key} must name the extra so the fix is obvious; got: {message!r}"
        )
