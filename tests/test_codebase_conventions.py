"""Codebase-level conventions that reviews kept finding by hand.

Source / AST checks over ``src/nexusx`` so they run as tests:

* ``__func__`` unwrapping lives in one place (``annotation_utils.unwrap_func``);
* the loader layer does not reach into private helpers of sibling modules
  (``loader.registry`` → ``loader.factories._iter_condition_columns``) or up
  into ``standard_queries`` for ordering helpers — both are edges of the latent
  module cycle (#160 ARCH_1);
* function-level ``nexusx`` imports — the symptom of that cycle — stay under an
  AST-counted budget that only goes down.
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "nexusx"

# Lower this as ARCH_1 is paid down; never raise it.
LAZY_NEXUSX_IMPORT_BUDGET = 67


def _python_files():
    for path in sorted(SRC.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        yield path


def _imports(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                yield node, alias
        elif isinstance(node, ast.Import):
            for alias in node.names:
                yield node, alias


def _lazy_nexusx_imports(tree: ast.Module) -> list[tuple[int, str]]:
    """Return ``(lineno, module)`` for every non-top-level ``nexusx`` import."""
    top_level_ids: set[int] = set()
    for stmt in tree.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            top_level_ids.add(id(stmt))
        elif isinstance(stmt, ast.If):
            # Top-level guards (e.g. ``if TYPE_CHECKING:``) are module-level, not lazy.
            for child in ast.walk(stmt):
                if isinstance(child, (ast.Import, ast.ImportFrom)):
                    top_level_ids.add(id(child))

    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if id(node) in top_level_ids:
            continue
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("nexusx"):
            found.append((node.lineno, node.module or "nexusx"))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "nexusx" or alias.name.startswith("nexusx."):
                    found.append((node.lineno, alias.name))
    return found


def test_func_unwrapping_lives_only_in_annotation_utils():
    offenders = []
    for path in _python_files():
        if path.name == "annotation_utils.py":
            continue
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            is_attr = isinstance(node, ast.Attribute) and node.attr == "__func__"
            is_const = isinstance(node, ast.Constant) and node.value == "__func__"
            if is_attr or is_const:
                offenders.append(f"{path.relative_to(SRC)}:{node.lineno}")
    assert not offenders, (
        "inline __func__ unwrapping — use annotation_utils.unwrap_func: "
        + ", ".join(offenders)
    )


def test_loader_registry_imports_no_private_factory_helpers():
    tree = ast.parse((SRC / "loader" / "registry.py").read_text())
    private = [
        f"{node.module}.{alias.name}"
        for node, alias in _imports(tree)
        if isinstance(node, ast.ImportFrom)
        and (node.module or "").startswith("nexusx.loader.factories")
        and alias.name.startswith("_")
    ]
    assert not private, (
        "join-condition analysis belongs in its own module; the registry must not "
        f"import private factory helpers: {private}"
    )


def test_loader_factories_do_not_import_standard_queries():
    tree = ast.parse((SRC / "loader" / "factories.py").read_text())
    upward = sorted(
        alias.name
        for node, alias in _imports(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "nexusx.standard_queries"
    )
    assert not upward, (
        "ordering helpers (_apply_direction / _build_order_expressions) belong in "
        f"the loader layer, not in standard_queries: {upward}"
    )


def test_lazy_nexusx_imports_stay_under_budget():
    count = sum(
        len(_lazy_nexusx_imports(ast.parse(p.read_text())))
        for p in _python_files()
    )
    assert count <= LAZY_NEXUSX_IMPORT_BUDGET, (
        f"{count} function-level `nexusx` imports "
        f"(budget {LAZY_NEXUSX_IMPORT_BUDGET}); the latent import cycle grew"
    )
