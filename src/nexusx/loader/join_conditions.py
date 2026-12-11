"""Join-condition inspection and per-table routing for relationship DataLoaders.

Extracts non-FK extra conditions from SQLAlchemy ``primaryjoin`` /
``secondaryjoin`` declarations (specs/025) and partitions them per table for
two-step many-to-many queries (#168 A5).
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BinaryExpression, BooleanClauseList, ColumnClause
from sqlalchemy.sql.functions import Function
from sqlalchemy.sql.selectable import Selectable
from sqlalchemy.sql.visitors import iterate
from sqlmodel import SQLModel

logger = logging.getLogger("nexusx.loader.registry")


def iter_condition_columns(expr: Any) -> list[Any]:
    """ColumnClause nodes of an extra-condition expression tree."""
    return [n for n in iterate(expr) if isinstance(n, ColumnClause)]


def split_by_table(
    filters: list[Any] | None, table: Any
) -> tuple[list[Any], list[Any]]:
    """Split extra conditions into ``(all-columns-on-table, rest)``.

    Used by the two-step M2M loader (specs/025): the secondary-table query and
    the target query run separately, so a condition may only be applied to the
    statement whose FROM actually contains its columns — otherwise SQLAlchemy
    derives an implicit cross join and the condition silently matches
    everything. Build-time validation guarantees every condition sits entirely
    on one side, so this partition is exhaustive.
    """
    if not filters:
        return [], []
    table_cols = set(table.c)
    on_table: list[Any] = []
    rest: list[Any] = []
    for f in filters:
        cols = iter_condition_columns(f)
        if cols and all(c in table_cols for c in cols):
            on_table.append(f)
        else:
            rest.append(f)
    return on_table, rest


def is_backref_created(rel: Any, source_kls: type[SQLModel]) -> bool:
    """True if ``rel`` was auto-created by SQLAlchemy's ``backref``."""
    declared = getattr(source_kls, "__sqlmodel_relationships__", None)
    return isinstance(declared, dict) and rel.key not in declared


def extract_extra_filters(
    rel: Any,
    source_kls: type[SQLModel],
    target_kls: type[SQLModel],
    *,
    use_secondaryjoin: bool = False,
) -> list[Any] | None:
    """Extract non-FK extra conditions from a relationship's join declaration."""
    if is_backref_created(rel, source_kls):
        logger.warning(
            "Skipping extra join conditions on %s.%s: relationship is the "
            "auto-created reverse of a backref (forward: %s). The reverse "
            "loads as a plain FK relationship; conditions declared on the "
            "forward side apply there.",
            source_kls.__name__,
            rel.key,
            rel.back_populates,
        )
        return None

    rel_desc = f"{source_kls.__name__}.{rel.key}"
    mapper: Any = sa_inspect(target_kls)
    assert mapper is not None
    target_tables: set[Any] = set(mapper.tables)
    allowed_tables: set[Any] = set(target_tables)
    if use_secondaryjoin and rel.secondary is not None:
        allowed_tables.add(rel.secondary)

    def _is_column(x: Any) -> bool:
        return isinstance(x, ColumnClause)

    def _col_sig(col: Any) -> tuple[Any, ...]:
        return (col.table.schema, col.table.name, col.key)

    def _pair_keys(pairs: Any) -> set[tuple[Any, ...]]:
        keys: set[tuple[Any, ...]] = set()
        for left_col, right_col in pairs:
            keys.add((*_col_sig(left_col), *_col_sig(right_col)))
            keys.add((*_col_sig(right_col), *_col_sig(left_col)))
        return keys

    def _top_level_clauses(expr: Any) -> list[Any]:
        if isinstance(expr, BooleanClauseList) and expr.operator is operators.and_:
            clauses: list[Any] = []
            for c in expr.clauses:
                clauses.extend(_top_level_clauses(c))
            return clauses
        return [expr]

    def _collect(join_expr: Any, pair_keys: set[Any], join_side: str) -> list[Any]:
        extras: list[Any] = []
        for clause in _top_level_clauses(join_expr):
            if (
                isinstance(clause, BinaryExpression)
                and _is_column(clause.left)
                and _is_column(clause.right)
            ):
                sig = (*_col_sig(clause.left), *_col_sig(clause.right))
                if sig in pair_keys:
                    if clause.operator is operators.eq:
                        continue
                    raise ValueError(
                        f"Non-equality operator between FK pair columns in "
                        f"{rel_desc} {join_side}: {clause}. The loader "
                        f"implements the FK pair as an equality IN query — a "
                        f"non-equality join would be silently rewritten, so "
                        f"it errors instead."
                    )
                raise ValueError(
                    f"Unsupported non-FK column comparison in {rel_desc} "
                    f"{join_side}: {clause}. Only the FK equality pair plus "
                    f"extra conditions on target-entity columns are supported."
                )
            extras.append(clause)
        return extras

    def _validate(extras: list[Any], join_side: str) -> None:
        for extra in extras:
            for node in iterate(extra):
                if isinstance(node, Function):
                    raise ValueError(
                        f"Extra condition in {rel_desc} {join_side} contains a "
                        f"function expression ({node}); only column-to-constant "
                        f"comparisons and boolean combinations are supported."
                    )
                if isinstance(node, Selectable):
                    raise ValueError(
                        f"Extra condition in {rel_desc} {join_side} contains a "
                        f"subquery; only column-to-constant comparisons and "
                        f"boolean combinations are supported."
                    )
            cols = iter_condition_columns(extra)
            for col in cols:
                if col.table not in allowed_tables:
                    raise ValueError(
                        f"Extra condition in {rel_desc} {join_side} references "
                        f"column {col!r} which is not on target "
                        f"{target_kls.__name__}"
                        + (" or the secondary table" if use_secondaryjoin else "")
                        + "; loader queries only read those tables."
                    )
            if use_secondaryjoin and rel.secondary is not None:
                tables = {c.table for c in cols}
                if tables and not (
                    tables <= target_tables or tables <= {rel.secondary}
                ):
                    raise ValueError(
                        f"Extra condition in {rel_desc} {join_side} spans "
                        f"columns of both the target {target_kls.__name__} and "
                        f"the secondary table '{rel.secondary.name}': "
                        f"many-to-many loading runs separate per-table queries, "
                        f"so the condition can be applied to neither — "
                        f"applying it to one side would silently cross-join "
                        f"the other table. Declare target-side and link-side "
                        f"conditions separately."
                    )

    if use_secondaryjoin:
        pj_extras: list[Any] = []
        sj_extras: list[Any] = []
        if rel.primaryjoin is not None:
            pj_extras = _collect(
                rel.primaryjoin, _pair_keys(rel.synchronize_pairs), "primaryjoin"
            )
        if rel.secondaryjoin is not None:
            sj_extras = _collect(
                rel.secondaryjoin,
                _pair_keys(rel.secondary_synchronize_pairs),
                "secondaryjoin",
            )
        if not pj_extras and not sj_extras:
            return None
        if pj_extras:
            _validate(pj_extras, "primaryjoin")
        if sj_extras:
            _validate(sj_extras, "secondaryjoin")
        return pj_extras + sj_extras

    if rel.primaryjoin is None:
        return None
    extras = _collect(rel.primaryjoin, _pair_keys(rel.local_remote_pairs), "primaryjoin")
    if not extras:
        return None
    _validate(extras, "primaryjoin")
    return extras
