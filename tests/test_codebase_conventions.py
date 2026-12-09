"""Codebase-level conventions that reviews kept finding by hand.

Source / AST checks over ``src/nexusx`` so they run as tests:

* ``__func__`` unwrapping lives in one place (``annotation_utils.unwrap_func``);
* the loader layer does not reach into private helpers of sibling modules
  (``loader.registry`` → ``loader.factories._iter_condition_columns``) or up
  into ``standard_queries`` for ordering helpers — both are edges of the latent
  module cycle (#160 ARCH_1);
* function-level ``from nexusx.`` imports — the symptom of that cycle — stay
  under a budget that only goes down.
"""

import ast
import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "nexusx"

# Lower this as ARCH_1 is paid down; never raise it.
LAZY_NEXUSX_IMPORT_BUDGET = 101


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


@pytest.mark.xfail(strict=True, reason="#168 C2 — 8 inline __func__ unwraps remain")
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


@pytest.mark.xfail(strict=True, reason="#168 A5 — registry.py imports a private factories helper")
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


@pytest.mark.xfail(
    strict=True, reason="#168 A5 — loader/factories imports ordering helpers from standard_queries"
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
    pattern = re.compile(r"^[ \t]+from nexusx\.", re.M)
    count = sum(len(pattern.findall(p.read_text())) for p in _python_files())
    assert count <= LAZY_NEXUSX_IMPORT_BUDGET, (
        f"{count} function-level `from nexusx.` imports "
        f"(budget {LAZY_NEXUSX_IMPORT_BUDGET}); the latent import cycle grew"
    )
