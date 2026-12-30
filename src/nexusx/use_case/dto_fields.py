"""Pydantic DTO field-surface helpers shared by compose schema and projection.

Output DTOs are described by ``model_fields`` plus ``model_computed_fields``
(``@computed_field`` properties are serialized by ``model_dump()`` / FastAPI
``response_model`` but absent from ``model_fields``). Fields marked
``Field(exclude=True)`` are omitted from that serialized surface.

Port of pydantic-resolve ``use_case/dto_fields.py`` (#333).
"""

from __future__ import annotations

import inspect
from typing import Any

from pydantic import BaseModel

__all__ = [
    "computed_field_type",
    "dto_computed_fields",
    "output_field_excluded",
]


def computed_field_type(computed: Any) -> Any:
    """Return the annotation for a pydantic ``ComputedFieldInfo``.

    Pydantic 2.x exposes ``return_type``; fall back to the wrapped
    property's return hint if the attribute is missing or unresolved.
    """
    annotation = getattr(computed, "return_type", None)
    if annotation is not None:
        return annotation
    fget = getattr(getattr(computed, "wrapped_property", None), "fget", None)
    if fget is not None:
        hint = _function_return_hint(fget)
        if hint is not None:
            return hint
    return str


def dto_computed_fields(dto_type: type[BaseModel]) -> dict[str, Any]:
    """``model_computed_fields`` if present (pydantic v2), else empty."""
    return getattr(dto_type, "model_computed_fields", None) or {}


def output_field_excluded(field_info: Any) -> bool:
    """True when a pydantic ``FieldInfo`` is excluded from serialized output.

    ``None`` (annotation-only fields with no ``model_fields`` entry) counts
    as not excluded — the mapper feeds ``model_fields.get(name)`` here.
    """
    return bool(getattr(field_info, "exclude", False))


def _function_return_hint(fget: Any) -> Any:
    try:
        hints = inspect.get_type_hints(fget)
    except Exception:  # noqa: BLE001 — unresolvable hints fall back to str
        return None
    return hints.get("return")
