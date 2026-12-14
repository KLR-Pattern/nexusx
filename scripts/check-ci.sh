#!/usr/bin/env bash
set -euo pipefail

uv sync --all-extras
uv run ruff check src/ tests/
./scripts/check-mypy.sh
uv run pytest tests/ -v

# Public-API contract guards (fast, but spelled out so a single-file run of
# pytest does not quietly skip them).
#   - optional-dependency isolation: `import nexusx` must work with no extras
#   - decorator typing: @query / @mutation keep the decorated signature
uv run pytest tests/test_optional_deps_isolation.py tests/test_public_typing.py -q

# PEP 561 guard: the built wheel must carry the py.typed marker, otherwise
# downstream type checkers ignore the whole package.
wheel_dir="$(mktemp -d)"
uv build --wheel --out-dir "$wheel_dir" >/dev/null
uv run python - "$wheel_dir" <<'PY'
import sys
import zipfile
from pathlib import Path

wheels = sorted(Path(sys.argv[1]).glob("*.whl"))
assert wheels, "uv build produced no wheel"
names = zipfile.ZipFile(wheels[0]).namelist()
assert "nexusx/py.typed" in names, f"py.typed missing from {wheels[0].name}"
print(f"py.typed: shipped in {wheels[0].name}")
PY
rm -rf "$wheel_dir"

# Template guard: verify the skill's reference template still imports against
# the working-copy framework (catches API drift between framework and skill).
uv run python -m compileall -q skills/nexusx-4phase/template/src
uv run python -c "import sys; sys.path.insert(0, 'skills/nexusx-4phase/template'); import src.main"
