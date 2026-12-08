"""DataLoader[Any, Any] factory functions for SQLModel relationships.

Adapted from pydantic-resolve's integration.sqlalchemy.loader module.
Simplified for nexusx where SQLModel serves as both ORM and DTO.

All factory functions use closure captures for configuration parameters,
keeping the DataLoader[Any, Any] classes clean. Only ``_query_meta`` is set on
instances dynamically (by query_meta.py) for SQL column pruning.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from aiodataloader import DataLoader
from pydantic import BaseModel
from sqlmodel import SQLModel

if TYPE_CHECKING:
    from nexusx.loader.pagination import PageArgs, PaginatedPackage


def _normalize_identifier(value: str) -> str:
    """Convert arbitrary names to valid class-name fragments."""
    normalized = re.sub(r"[^0-9a-zA-Z_]", "_", value)
    normalized = re.sub(r"_+", "_", normalized).strip("_")
    return normalized or "anonymous"


def _build_loader_identity(source_kls: type, rel_name: str, suffix: str) -> str:
    source_name = _normalize_identifier(getattr(source_kls, "__name__", "source"))
    rel_part = _normalize_identifier(rel_name)
    return f"{source_name}_{rel_part}_{suffix}"


def _finalize_loader_class(
    cls: type[DataLoader[Any, Any]], identity: str
) -> type[DataLoader[Any, Any]]:
    class_name = f"SG_{identity}"
    cls.__name__ = class_name
    cls.__qualname__ = class_name
    cls.__module__ = __name__
    return cls


def _row_get(row: Any, key: str) -> Any:
    mapping = getattr(row, "_mapping", None)
    if mapping is not None and key in mapping:
        return mapping[key]
    return getattr(row, key)


def _apply_filters(stmt: Any, filters: list[Any] | None) -> Any:
    if filters:
        return stmt.where(*filters)
    return stmt


def _iter_condition_columns(expr: Any) -> list[Any]:
    """ColumnClause nodes of an extra-condition expression tree.

    Shared with registry's build-time validation so both classify a
    condition's referenced columns identically.
    """
    from sqlalchemy.sql.elements import ColumnClause
    from sqlalchemy.sql.visitors import iterate

    return [n for n in iterate(expr) if isinstance(n, ColumnClause)]


def _split_by_table(
    filters: list[Any] | None, table: Any
) -> tuple[list[Any], list[Any]]:
    """Split extra conditions into (all-columns-on-`table`, rest).

    Used by the two-step M2M loader (specs/025): the secondary-table query and
    the target query run separately, so a condition may only be applied to the
    statement whose FROM actually contains its columns — otherwise SQLAlchemy
    derives an implicit cross join and the condition silently matches
    everything. Build-time validation (registry) guarantees every condition
    sits entirely on one side, so this partition is exhaustive.
    """
    if not filters:
        return [], []
    table_cols = set(table.c)
    on_table: list[Any] = []
    rest: list[Any] = []
    for f in filters:
        cols = _iter_condition_columns(f)
        if cols and all(c in table_cols for c in cols):
            on_table.append(f)
        else:
            rest.append(f)
    return on_table, rest


def _dedupe_fields(fields: list[str]) -> list[str]:
    """Deduplicate fields while preserving order."""
    seen: set[str] = set()
    result: list[str] = []
    for f in fields:
        if f not in seen:
            seen.add(f)
            result.append(f)
    return result


def _get_default_fields(target_kls: type[BaseModel]) -> list[str]:
    """Get all model fields as fallback when _query_meta is not set."""
    return list(target_kls.model_fields.keys())


def _get_effective_query_fields(
    loader: Any,
    target_kls: type[SQLModel],
    extra_fields: list[str] | None = None,
) -> list[str] | None:
    """Determine which SQL columns to SELECT based on _query_meta.

    Returns None when _query_meta is not set, indicating that load_only
    should not be applied (the loader will SELECT * as before).
    This avoids DetachedInstanceError when ORM instances are accessed
    outside the session context.
    """
    query_meta = getattr(loader, "_query_meta", None)
    if not query_meta or "fields" not in query_meta:
        return None
    return _dedupe_fields([*query_meta["fields"], *(extra_fields or [])])


def _apply_load_only(stmt: Any, target_kls: type[BaseModel], fields: list[str]) -> Any:
    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy.orm import load_only

    mapper: Any = sa_inspect(target_kls)
    rel_keys = {rel.key for rel in mapper.relationships}
    attrs = [
        getattr(target_kls, field)
        for field in fields
        if hasattr(target_kls, field) and field not in rel_keys
    ]
    if attrs:
        return stmt.options(load_only(*attrs))
    return stmt


# ---------------------------------------------------------------------------
# Many-to-one loader
# ---------------------------------------------------------------------------


def create_many_to_one_loader(
    *,
    source_kls: type,
    rel_name: str,
    target_kls: type[SQLModel],
    target_remote_col_name: str,
    session_factory: Callable[..., Any],
    filters: list[Any] | None = None,
) -> type[DataLoader[Any, Any]]:
    """Create a DataLoader[Any, Any] for many-to-one relationships.

    Batch-loads target entities by their primary key (remote column).
    """

    class _Loader(DataLoader[Any, Any]):
        async def batch_load_fn(self, keys: list[Any]) -> list[Any]:
            from sqlmodel import select

            effective_fields = _get_effective_query_fields(
                self, target_kls,
                extra_fields=[target_remote_col_name],
            )

            async with session_factory() as session:
                stmt: Any = select(target_kls)
                if effective_fields is not None:
                    stmt = _apply_load_only(stmt, target_kls, effective_fields)
                stmt = stmt.where(
                    getattr(target_kls, target_remote_col_name).in_(keys)
                )
                stmt = _apply_filters(stmt, filters)
                rows = (await session.exec(stmt)).all()

            lookup: dict[Any, Any] = {getattr(row, target_remote_col_name): row for row in rows}
            return [lookup.get(k) for k in keys]

    return _finalize_loader_class(
        _Loader,
        _build_loader_identity(source_kls, rel_name, "M2O"),
    )


# ---------------------------------------------------------------------------
# One-to-many loader
# ---------------------------------------------------------------------------


def create_one_to_many_loader(
    *,
    source_kls: type,
    rel_name: str,
    target_kls: type[SQLModel],
    target_fk_col_name: str,
    session_factory: Callable[..., Any],
    filters: list[Any] | None = None,
) -> type[DataLoader[Any, Any]]:
    """Create a DataLoader[Any, Any] for one-to-many relationships.

    Batch-loads lists of target entities by the FK column on the target side.
    """

    class _Loader(DataLoader[Any, Any]):
        async def batch_load_fn(self, keys: list[Any]) -> list[Any]:
            from sqlmodel import select

            effective_fields = _get_effective_query_fields(
                self, target_kls,
                extra_fields=[target_fk_col_name],
            )

            async with session_factory() as session:
                stmt: Any = select(target_kls)
                if effective_fields is not None:
                    stmt = _apply_load_only(stmt, target_kls, effective_fields)
                stmt = stmt.where(
                    getattr(target_kls, target_fk_col_name).in_(keys)
                )
                stmt = _apply_filters(stmt, filters)
                rows = (await session.exec(stmt)).all()

            grouped = defaultdict(list)
            for row in rows:
                grouped[getattr(row, target_fk_col_name)].append(row)

            return [grouped.get(k, []) for k in keys]

    return _finalize_loader_class(
        _Loader,
        _build_loader_identity(source_kls, rel_name, "O2M"),
    )


# ---------------------------------------------------------------------------
# Many-to-many loader
# ---------------------------------------------------------------------------


def create_many_to_many_loader(
    *,
    source_kls: type,
    rel_name: str,
    target_kls: type[SQLModel],
    secondary_table: Any,
    secondary_local_col_name: str,
    secondary_remote_col_name: str,
    target_match_col_name: str,
    session_factory: Callable[..., Any],
    filters: list[Any] | None = None,
) -> type[DataLoader[Any, Any]]:
    """Create a DataLoader[Any, Any] for many-to-many relationships through a secondary table."""

    # specs/025: split once at build time — link-table columns constrain the
    # link query, target columns the target query (see _split_by_table).
    join_filters, target_filters = _split_by_table(filters, secondary_table)

    class _Loader(DataLoader[Any, Any]):
        async def batch_load_fn(self, keys: list[Any]) -> list[Any]:
            from sqlmodel import select

            effective_fields = _get_effective_query_fields(
                self, target_kls,
                extra_fields=[target_match_col_name],
            )

            async with session_factory() as session:
                join_stmt: Any = select(secondary_table).where(
                    getattr(secondary_table.c, secondary_local_col_name).in_(keys)
                )
                join_stmt = _apply_filters(join_stmt, join_filters)
                # Use session.execute() (not exec()) for raw Table queries.
                # SQLModel's exec() unwraps multi-column rows into scalars,
                # but we need proper Row objects to access columns by name.
                join_rows = (await session.execute(join_stmt)).all()

                target_keys = list(
                    {_row_get(row, secondary_remote_col_name) for row in join_rows}
                )
                if not target_keys:
                    return [[] for _ in keys]

                target_stmt: Any = select(target_kls)
                if effective_fields is not None:
                    target_stmt = _apply_load_only(target_stmt, target_kls, effective_fields)
                target_stmt = target_stmt.where(
                    getattr(target_kls, target_match_col_name).in_(target_keys)
                )
                target_stmt = _apply_filters(target_stmt, target_filters)
                target_rows = (await session.exec(target_stmt)).all()

            target_map = {
                getattr(row, target_match_col_name): row for row in target_rows
            }

            grouped = defaultdict(list)
            for join_row in join_rows:
                target_obj = target_map.get(_row_get(join_row, secondary_remote_col_name))
                if target_obj is not None:
                    grouped[_row_get(join_row, secondary_local_col_name)].append(target_obj)

            return [grouped.get(k, []) for k in keys]

    return _finalize_loader_class(
        _Loader,
        _build_loader_identity(source_kls, rel_name, "M2M"),
    )


# ---------------------------------------------------------------------------
# Paginated one-to-many loader
# ---------------------------------------------------------------------------


def _build_page_result(
    rows: list[Any],
    page_args: PageArgs,
    total_count: int | None,
    has_next_page: bool,
    entity_kls: type[BaseModel] | None = None,
) -> PaginatedPackage:
    """Build a Page result (PaginatedPackage) from queried rows.

    If entity_kls is provided, RowMapping objects are converted to entity instances.
    """
    from nexusx.loader.pagination import PaginatedPackage, Pagination

    effective_limit = page_args.effective_limit
    page_rows = rows[:effective_limit]

    # Convert RowMapping objects to entity instances if needed
    if entity_kls is not None:
        converted: list[Any] = []
        entity_fields = set(entity_kls.model_fields.keys())
        for row in page_rows:
            if hasattr(row, "_mapping"):
                # SQLAlchemy RowMapping - extract entity fields
                mapping = row._mapping
                data = {k: mapping[k] for k in entity_fields if k in mapping}
                converted.append(entity_kls(**data))
            elif isinstance(row, dict):
                data = {k: row[k] for k in entity_fields if k in row}
                converted.append(entity_kls(**data))
            else:
                converted.append(row)
        page_rows = converted

    pagination = Pagination(
        has_more=has_next_page,
        total_count=total_count,
    )

    return PaginatedPackage(items=page_rows, pagination=pagination)


def _enforce_fetch_all_cap(
    total_counts: dict[Any, int], page_args: PageArgs
) -> None:
    """fetchAll seatbelt: error (never truncate) past ``max_fetch_all``.

    Totals come from the window query's ``COUNT(*) OVER (PARTITION BY fk)``
    (plus the missing-fk count fallback), so the check runs before results
    are returned. Errors beat truncation: a silent cap would let a caller
    believe it saw "everything".
    """
    cap = page_args.max_fetch_all
    over = [fk for fk, tc in total_counts.items() if tc > cap]
    if over:
        raise ValueError(
            f"fetchAll exceeded max_fetch_all={cap} for {len(over)} key(s) "
            f"(e.g. {over[0]!r} with total_count={total_counts[over[0]]}); "
            "narrow the query or use windowed pagination (limit/offset) instead"
        )


def create_page_one_to_many_loader(
    *,
    source_kls: type,
    rel_name: str,
    target_kls: type[SQLModel],
    target_fk_col_name: str,
    sort_field: str = "id",
    pk_col_name: str = "id",
    session_factory: Callable[..., Any],
    filters: list[Any] | None = None,
    page_orders_resolved: dict[str, Any] | None = None,
    default_order: str | None = None,
) -> type[DataLoader[Any, Any]]:
    """Create a loader that paginates per-parent using ROW_NUMBER().

    SQL strategy:
        SELECT * FROM (
            SELECT *,
                   ROW_NUMBER() OVER (PARTITION BY fk_col ORDER BY sort_field) AS __rn,
                   COUNT(*) OVER (PARTITION BY fk_col) AS __tc
            FROM target_table
            WHERE fk_col IN (:fk_values)
        ) sub WHERE __rn BETWEEN :start AND :end
    """

    class _Loader(DataLoader[Any, Any]):
        async def batch_load_fn(self, keys: list[Any]) -> list[Any]:
            from sqlalchemy import func, select

            from nexusx.standard_queries import (
                _apply_direction as _apply_dir,
            )
            from nexusx.standard_queries import (
                _build_order_expressions as _build_order,
            )

            if not keys:
                return []

            first_cmd = keys[0]
            # Defence in depth (issue #164): one batch = one window. The
            # request scope keys page-loader instances by page params, so
            # production paths cannot mix — raise instead of silently
            # applying the first command's window to the whole batch.
            for _other in keys[1:]:
                if (_other.page_args, _other.order, _other.direction) != (
                    first_cmd.page_args, first_cmd.order, first_cmd.direction
                ):
                    raise ValueError(
                        "mixed page parameters in one batch — a paginated DataLoader"
                        " instance must be dedicated to one page; fetch it per"
                        " page params (ResolveScope.paged)"
                    )
            page_args: PageArgs = first_cmd.page_args
            fk_values = [cmd.fk_value for cmd in keys]

            # 2026-11 contract: fetchAll = degenerate window [1, ∞) — limit/
            # offset are overridden (literal wins); has_more is structurally
            # False; the max_fetch_all seatbelt is checked against the
            # COUNT(*) OVER totals below.
            fetch_all = page_args.fetch_all
            effective_limit: int | None = None
            start = end = 0
            if not fetch_all:
                effective_limit = page_args.effective_limit or 0
                start = page_args.offset + 1
                end = start + effective_limit

            # specs/015: profile + direction 排序(page_orders_resolved 来自
            # __pagination_orders__); order 缺省用 default_order; None → 固定
            # sort_field 兜底(向后兼容)。
            order_terms = None
            if page_orders_resolved is not None:
                order_name = first_cmd.order or default_order
                if order_name and order_name in page_orders_resolved:
                    order_terms = _apply_dir(
                        page_orders_resolved[order_name].terms,
                        first_cmd.direction,
                    )

            extra_fields = [target_fk_col_name, sort_field, pk_col_name]
            if order_terms is not None:
                extra_fields = [
                    target_fk_col_name, *[t.field_name for t in order_terms]
                ]
            effective_fields = _get_effective_query_fields(
                self, target_kls, extra_fields=extra_fields,
            )

            async with session_factory() as session:
                fk_col = getattr(target_kls, target_fk_col_name)
                sort_col = getattr(target_kls, sort_field)
                pk_col = getattr(target_kls, pk_col_name)

                rn_label = "_sg_rn"
                tc_label = "_sg_tc"

                inner_order = (
                    _build_order(target_kls, order_terms)
                    if order_terms is not None
                    else [sort_col, pk_col]
                )
                row_num_col = func.row_number().over(
                    partition_by=fk_col,
                    order_by=inner_order,
                ).label(rn_label)

                total_count_col = func.count().over(
                    partition_by=fk_col,
                ).label(tc_label)

                inner = select(
                    target_kls,
                    row_num_col,
                    total_count_col,
                )
                if effective_fields is not None:
                    inner = _apply_load_only(inner, target_kls, effective_fields)
                inner = inner.where(fk_col.in_(fk_values))
                inner = _apply_filters(inner, filters)
                subq = inner.subquery()

                rn_col = subq.c[rn_label]
                fk_col_sub = subq.c[target_fk_col_name]

                outer_order = (
                    [fk_col_sub, *_build_order(subq.c, order_terms)]
                    if order_terms is not None
                    else [fk_col_sub, subq.c[sort_field], subq.c[pk_col_name]]
                )
                outer = select(subq).order_by(*outer_order)
                if not fetch_all:
                    outer = outer.where(rn_col.between(start, end))
                rows = (await session.exec(outer)).all()

                grouped: dict[Any, list[Any]] = defaultdict(list)
                total_counts: dict[Any, int] = {}
                for row in rows:
                    row_dict = row._mapping
                    fk_val = row_dict[target_fk_col_name]
                    rn = row_dict[rn_label]
                    tc = row_dict[tc_label]
                    grouped[fk_val].append((row_dict, rn))
                    total_counts[fk_val] = tc

                # Fallback for parents with offset > total
                missing_fks = [cmd.fk_value for cmd in keys if cmd.fk_value not in total_counts]
                if missing_fks:
                    count_q = (
                        select(fk_col, func.count().label(tc_label))
                        .where(fk_col.in_(missing_fks))
                    )
                    count_q = _apply_filters(count_q, filters)
                    count_q = count_q.group_by(fk_col)
                    for row in (await session.exec(count_q)).all():
                        total_counts[row[0]] = row[1]

                if fetch_all:
                    _enforce_fetch_all_cap(total_counts, page_args)

                # ``peek_limit`` is only read on the non-fetchAll branch; 0
                # there (fetchAll) is unreachable because of the short-circuit.
                peek_limit: int = effective_limit if effective_limit is not None else 0
                return [
                    _build_page_result(
                        rows=[r for r, _ in grouped.get(cmd.fk_value, [])],
                        page_args=page_args,
                        total_count=total_counts.get(cmd.fk_value, 0),
                        # The peek-by-1 SQL fetches effective_limit+1 rows (rn
                        # BETWEEN start AND end is inclusive). If we got more
                        # than effective_limit back, there's a next page.
                        # ``effective_limit > 0`` guards ``limit=0``: the window
                        # still peeks rn=offset+1, which would otherwise claim
                        # a next page for an empty one (issue #160 BUG_1 —
                        # same rule as the member-side page_by_<key>_in root,
                        # specs/021 GAP E). fetchAll: has_more is structurally
                        # False.
                        has_next_page=(
                            False
                            if fetch_all
                            else peek_limit > 0
                            and len(grouped.get(cmd.fk_value, [])) > peek_limit
                        ),
                        entity_kls=target_kls,
                    )
                    for cmd in keys
                ]

    return _finalize_loader_class(
        _Loader,
        _build_loader_identity(source_kls, rel_name, "PO2M"),
    )


# ---------------------------------------------------------------------------
# Paginated many-to-many loader
# ---------------------------------------------------------------------------


def create_page_many_to_many_loader(
    *,
    source_kls: type,
    rel_name: str,
    target_kls: type[SQLModel],
    secondary_table: Any,
    secondary_local_col_name: str,
    secondary_remote_col_name: str,
    target_match_col_name: str,
    sort_field: str = "id",
    pk_col_name: str = "id",
    session_factory: Callable[..., Any],
    filters: list[Any] | None = None,
    page_orders_resolved: dict[str, Any] | None = None,
    default_order: str | None = None,
) -> type[DataLoader[Any, Any]]:
    """Create a loader that paginates per-parent for M2M using ROW_NUMBER().

    Like create_page_one_to_many_loader but works through a secondary
    (association) table.
    """

    # specs/025: the window query joins both tables, so ALL filters apply to
    # it; only the fallback count query needs the per-table split.
    _join_filters, _target_filters = _split_by_table(filters, secondary_table)

    class _Loader(DataLoader[Any, Any]):
        async def batch_load_fn(self, keys: list[Any]) -> list[Any]:
            from sqlalchemy import func, select

            from nexusx.standard_queries import (
                _apply_direction as _apply_dir,
            )
            from nexusx.standard_queries import (
                _build_order_expressions as _build_order,
            )

            if not keys:
                return []

            first_cmd = keys[0]
            # Defence in depth (issue #164): one batch = one window. The
            # request scope keys page-loader instances by page params, so
            # production paths cannot mix — raise instead of silently
            # applying the first command's window to the whole batch.
            for _other in keys[1:]:
                if (_other.page_args, _other.order, _other.direction) != (
                    first_cmd.page_args, first_cmd.order, first_cmd.direction
                ):
                    raise ValueError(
                        "mixed page parameters in one batch — a paginated DataLoader"
                        " instance must be dedicated to one page; fetch it per"
                        " page params (ResolveScope.paged)"
                    )
            page_args: PageArgs = first_cmd.page_args
            fk_values = [cmd.fk_value for cmd in keys]

            # 2026-11 contract: fetchAll = degenerate window [1, ∞) — same
            # semantics as the O2M paged loader (literal wins; has_more
            # structurally False; seatbelt on the COUNT(*) OVER totals).
            fetch_all = page_args.fetch_all
            effective_limit: int | None = None
            start = end = 0
            if not fetch_all:
                effective_limit = page_args.effective_limit or 0
                start = page_args.offset + 1
                end = start + effective_limit

            order_terms = None
            if page_orders_resolved is not None:
                order_name = first_cmd.order or default_order
                if order_name and order_name in page_orders_resolved:
                    order_terms = _apply_dir(
                        page_orders_resolved[order_name].terms,
                        first_cmd.direction,
                    )

            extra_fields = [target_match_col_name, sort_field, pk_col_name]
            if order_terms is not None:
                extra_fields = [
                    target_match_col_name, *[t.field_name for t in order_terms]
                ]
            effective_fields = _get_effective_query_fields(
                self, target_kls, extra_fields=extra_fields,
            )

            async with session_factory() as session:
                sec_local_col = getattr(secondary_table.c, secondary_local_col_name)
                sec_remote_col = getattr(secondary_table.c, secondary_remote_col_name)
                target_match_col = getattr(target_kls, target_match_col_name)
                sort_col = getattr(target_kls, sort_field)
                pk_col = getattr(target_kls, pk_col_name)

                rn_label = "_sg_rn"
                tc_label = "_sg_tc"

                inner_order = (
                    _build_order(target_kls, order_terms)
                    if order_terms is not None
                    else [sort_col, pk_col]
                )
                inner = select(
                    target_kls,
                    sec_local_col.label(secondary_local_col_name),
                    func.row_number().over(
                        partition_by=sec_local_col,
                        order_by=inner_order,
                    ).label(rn_label),
                    func.count().over(
                        partition_by=sec_local_col,
                    ).label(tc_label),
                ).join(
                    secondary_table,
                    target_match_col == sec_remote_col,
                ).where(
                    sec_local_col.in_(fk_values),
                )
                if effective_fields is not None:
                    inner = _apply_load_only(inner, target_kls, effective_fields)
                inner = _apply_filters(inner, filters)
                subq = inner.subquery()

                rn_col = subq.c[rn_label]
                sec_local_sub = subq.c[secondary_local_col_name]

                outer_order = (
                    [sec_local_sub, *_build_order(subq.c, order_terms)]
                    if order_terms is not None
                    else [sec_local_sub, subq.c[sort_field], subq.c[pk_col_name]]
                )
                outer = select(subq).order_by(*outer_order)
                if not fetch_all:
                    outer = outer.where(rn_col.between(start, end))
                # Use session.execute() for subquery/aggregate queries.
                rows = (await session.execute(outer)).all()

                grouped: dict[Any, list[Any]] = defaultdict(list)
                total_counts: dict[Any, int] = {}
                for row in rows:
                    row_dict = row._mapping
                    fk_val = row_dict[secondary_local_col_name]
                    rn = row_dict[rn_label]
                    tc = row_dict[tc_label]
                    grouped[fk_val].append((row_dict, rn))
                    total_counts[fk_val] = tc

                missing_fks = [cmd.fk_value for cmd in keys if cmd.fk_value not in total_counts]
                if missing_fks:
                    count_q = (
                        select(sec_local_col, func.count().label(tc_label))
                        .where(sec_local_col.in_(missing_fks))
                    )
                    # specs/025: join the target only when a target-column
                    # condition needs it (a secondary-only FROM would
                    # cross-join it silently); unconditional relationships
                    # keep the plain link-row count, dangling links included
                    # (FR-005).
                    if _target_filters:
                        count_q = count_q.join(
                            target_kls, target_match_col == sec_remote_col
                        )
                    count_q = _apply_filters(count_q, filters)
                    count_q = count_q.group_by(sec_local_col)
                    for row in (await session.execute(count_q)).all():
                        total_counts[row[0]] = row[1]

                if fetch_all:
                    _enforce_fetch_all_cap(total_counts, page_args)

                # ``peek_limit`` is only read on the non-fetchAll branch; 0
                # there (fetchAll) is unreachable because of the short-circuit.
                peek_limit: int = effective_limit if effective_limit is not None else 0
                return [
                    _build_page_result(
                        rows=[r for r, _ in grouped.get(cmd.fk_value, [])],
                        page_args=page_args,
                        total_count=total_counts.get(cmd.fk_value, 0),
                        # The peek-by-1 SQL fetches effective_limit+1 rows (rn
                        # BETWEEN start AND end is inclusive). If we got more
                        # than effective_limit back, there's a next page.
                        # ``effective_limit > 0`` guards ``limit=0`` (issue #160
                        # BUG_1, specs/021 GAP E). fetchAll: has_more is
                        # structurally False.
                        has_next_page=(
                            False
                            if fetch_all
                            else peek_limit > 0
                            and len(grouped.get(cmd.fk_value, [])) > peek_limit
                        ),
                        entity_kls=target_kls,
                    )
                    for cmd in keys
                ]

    return _finalize_loader_class(
        _Loader,
        _build_loader_identity(source_kls, rel_name, "PM2M"),
    )
