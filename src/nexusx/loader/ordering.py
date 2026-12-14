"""Pagination ordering declarations, validation, and SQLAlchemy expression builders.

Shared by local paginated loaders (``loader.factories``), relationship
capability resolution (``loader.registry``), schema rendering
(``utils.pagination_schema``), and federation batch roots
(``standard_queries`` / ``federation.introspect``). Keeping them in the loader
layer avoids upward imports into ``standard_queries`` (#168 A5).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal

from sqlmodel import SQLModel

_ORDER_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")


class Direction(str, Enum):
    """Sort direction exposed to pagination callers (ASC|DESC).

    Overrides an order profile's default direction; ``nulls`` follow the flip
    (see :func:`_apply_direction`). specs/014.
    """

    ASC = "ASC"
    DESC = "DESC"


@dataclass(frozen=True)
class OrderTerm:
    """One physical member-side ordering term."""

    field: Any
    direction: Literal["asc", "desc"] = "asc"
    nulls: Literal["first", "last"] | None = None


@dataclass(frozen=True)
class PageOrder:
    """A named semantic ordering profile exposed through pagination capability."""

    terms: list[OrderTerm]
    description: str | None = None


@dataclass(frozen=True)
class BatchPageConfig:
    """Pagination capability for one entity."""

    default_order: str
    orders: dict[str, PageOrder]


@dataclass(frozen=True)
class _ResolvedOrderTerm:
    field_name: str
    direction: Literal["asc", "desc"]
    nulls: Literal["first", "last"] | None


@dataclass(frozen=True)
class _ResolvedPageOrder:
    terms: tuple[_ResolvedOrderTerm, ...]
    description: str | None


def _column_name_from_term(entity: type[SQLModel], field: Any) -> str:
    if isinstance(field, str):
        return field
    field_name = getattr(field, "key", None)
    owner = getattr(field, "class_", None)
    if not isinstance(field_name, str) or owner is not entity:
        raise ValueError(
            f"OrderTerm.field for {entity.__name__} must be a column name or "
            f"a direct {entity.__name__} column attribute"
        )
    return field_name


def _resolve_page_orders(
    entity: type[SQLModel],
    config: BatchPageConfig,
) -> dict[str, _ResolvedPageOrder]:
    from sqlalchemy import JSON, LargeBinary
    from sqlalchemy import inspect as sa_inspect

    if not config.orders:
        raise ValueError(
            f"BatchPageConfig for {entity.__name__} must define at least one order"
        )
    if config.default_order not in config.orders:
        raise ValueError(
            f"default_order {config.default_order!r} is not defined for "
            f"{entity.__name__}"
        )

    mapper: Any = sa_inspect(entity)
    columns = {column.key: column for column in mapper.columns}
    primary_keys: list[str] = [column.key for column in mapper.primary_key]
    resolved: dict[str, _ResolvedPageOrder] = {}
    for name, order in config.orders.items():
        if not _ORDER_NAME_RE.fullmatch(name) or name.startswith("__"):
            raise ValueError(
                f"Order profile {name!r} on {entity.__name__} must be a "
                "GraphQL enum-safe uppercase name"
            )
        if not isinstance(order, PageOrder):
            raise TypeError(
                f"Order profile {name!r} on {entity.__name__} must be PageOrder"
            )
        if not order.terms:
            raise ValueError(
                f"Order profile {name!r} on {entity.__name__} cannot be empty"
            )
        if len(order.terms) != 1:
            raise ValueError(
                f"Order profile {name!r} on {entity.__name__} must have exactly "
                f"one term (single-column sort, specs/014), "
                f"got {len(order.terms)}"
            )

        terms: list[_ResolvedOrderTerm] = []
        used_fields: set[str] = set()
        for term in order.terms:
            if not isinstance(term, OrderTerm):
                raise TypeError(
                    f"Order profile {name!r} on {entity.__name__} contains a "
                    "non-OrderTerm value"
                )
            field_name = _column_name_from_term(entity, term.field)
            column = columns.get(field_name)
            if column is None:
                raise ValueError(
                    f"Order field {field_name!r} is not a SQL column on "
                    f"{entity.__name__}"
                )
            if isinstance(column.type, (JSON, LargeBinary)):
                raise ValueError(
                    f"Order field {entity.__name__}.{field_name} uses unsupported "
                    f"column type {type(column.type).__name__}"
                )
            if term.direction not in ("asc", "desc"):
                raise ValueError(
                    f"Order direction for {entity.__name__}.{field_name} must be "
                    "'asc' or 'desc'"
                )
            if term.nulls not in (None, "first", "last"):
                raise ValueError(
                    f"Order nulls for {entity.__name__}.{field_name} must be "
                    "'first' or 'last'"
                )
            if column.nullable and term.nulls is None:
                raise ValueError(
                    f"Nullable order field {entity.__name__}.{field_name} must "
                    "declare nulls='first' or nulls='last'"
                )
            if field_name in used_fields:
                raise ValueError(
                    f"Order profile {name!r} repeats field {field_name!r}"
                )
            used_fields.add(field_name)
            terms.append(
                _ResolvedOrderTerm(field_name, term.direction, term.nulls)
            )

        tie_direction = terms[-1].direction
        for pk_name in primary_keys:
            if pk_name not in used_fields:
                terms.append(_ResolvedOrderTerm(pk_name, tie_direction, None))
        resolved[name] = _ResolvedPageOrder(tuple(terms), order.description)
    return resolved


def _build_order_expressions(
    source: Any,
    terms: tuple[_ResolvedOrderTerm, ...],
) -> list[Any]:
    expressions: list[Any] = []
    for term in terms:
        column = getattr(source, term.field_name)
        expression = (
            column.desc() if term.direction == "desc" else column.asc()
        )
        if term.nulls == "first":
            expression = expression.nulls_first()
        elif term.nulls == "last":
            expression = expression.nulls_last()
        expressions.append(expression)
    return expressions


def normalize_direction(raw_direction: Any) -> Literal["asc", "desc"] | None:
    """Validate and normalize a caller-supplied sort direction to ``'asc' | 'desc' | None``."""
    if raw_direction is None:
        return None
    val = raw_direction.value if isinstance(raw_direction, Enum) else raw_direction
    if isinstance(val, str):
        low = val.lower()
        if low == "asc":
            return "asc"
        if low == "desc":
            return "desc"
    raise ValueError(
        f"Invalid sort direction {raw_direction!r}; expected 'asc', 'desc', 'ASC', or 'DESC'"
    )


def _apply_direction(
    terms: tuple[_ResolvedOrderTerm, ...], raw_direction: Any
) -> tuple[_ResolvedOrderTerm, ...]:
    """Apply a caller-supplied direction to a profile's resolved terms.

    ``None`` direction ⇒ profile default (no flip). Otherwise override each
    term's direction; ``nulls`` flip (first↔last) only on terms whose direction
    actually changes; terms already matching the requested direction stay. The
    result feeds both the window inner and the outer order expressions so they
    remain consistent. specs/014.
    """
    direction = normalize_direction(raw_direction)
    if direction is None:
        return terms
    return tuple(
        t
        if direction == t.direction
        else _ResolvedOrderTerm(
            t.field_name,
            direction,
            None if t.nulls is None else ("first" if t.nulls == "last" else "last"),
        )
        for t in terms
    )
