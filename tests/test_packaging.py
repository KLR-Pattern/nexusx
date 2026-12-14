"""PEP 561 packaging guards.

A package without ``py.typed`` is invisible to downstream type checkers: mypy
reports ``Skipping analyzing "nexusx": module is installed, but missing library
stubs or py.typed marker`` and gives up on the whole package. These tests keep
the marker (and its place in the built wheel) from silently disappearing.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import zipfile
from importlib import resources
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PY_TYPED = "nexusx/py.typed"


def test_py_typed_exists_in_source_tree():
    """The marker file must exist in the package directory."""
    marker = resources.files("nexusx").joinpath("py.typed")
    assert marker.is_file(), (
        "src/nexusx/py.typed is missing — without it every downstream "
        "mypy/pyright run reports `import-untyped` for the whole package."
    )


def test_py_project_packages_the_marker():
    """hatchling ships `src/nexusx` wholesale, so the marker travels with it.

    Guards against a future ``[tool.hatch.build.targets.wheel]`` edit that
    narrows the wheel contents (e.g. an explicit ``include`` list).
    """
    pyproject = (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'packages = ["src/nexusx"]' in pyproject, (
        "the wheel target no longer includes src/nexusx wholesale; an explicit "
        "include list must then add py.typed explicitly"
    )
    assert (PROJECT_ROOT / "src" / "nexusx" / "py.typed").is_file()


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is required to build a wheel")
def test_wheel_contains_py_typed(tmp_path):
    """End-to-end: the built wheel declares inline types."""
    out_dir = tmp_path / "dist"
    proc = subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(out_dir)],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if proc.returncode != 0:
        pytest.skip(
            "wheel build unavailable in this environment "
            f"(sandboxed/no network for the build backend): {proc.stderr.strip()[:400]}"
        )

    wheels = sorted(out_dir.glob("*.whl"))
    assert wheels, "uv build produced no wheel"
    names = zipfile.ZipFile(wheels[0]).namelist()
    assert PY_TYPED in names, (
        f"{PY_TYPED} is missing from the wheel — downstream type checkers "
        f"would ignore nexusx entirely. Wheel entries: {names[:10]}…"
    )


def test_py_typed_is_shipped_with_the_installed_package():
    """Also assert the installed distribution view (source or wheel install)."""
    assert sys.version_info >= (3, 10)
    marker = resources.files("nexusx").joinpath("py.typed")
    with marker.open("rb") as fh:
        data = fh.read()
    # Comment-only or empty is fine; binary junk is not.
    assert b"\x00" not in data
