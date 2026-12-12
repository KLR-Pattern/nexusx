"""Standard query generators for SQLModel entities.

This module provides automatic generation of standard queries (by_id, by_filter)
for SQLModel entities. Queries only load scalar fields; relationships are
resolved separately via DataLoader.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from pydantic import Field, create_model
from sqlmodel import SQLModel, select

from nexusx.annotation_utils import unwrap_func, unwrap_optional_strict
from nexusx.decorator import query
from nexusx.loader.ordering import (
    BatchPageConfig,
    Direction,
    OrderTerm,
    PageOrder,
    _apply_direction,
    _build_order_expressions,
    _column_name_from_term,
    _resolve_page_orders,
    _ResolvedOrderTerm,
    _ResolvedPageOrder,
)
from nexusx.loader.pagination import (
    BatchPageCapability,
    KeyedPaginatedPackage,
    PageOrderDescriptor,
)
from nexusx.utils.naming import pascal_case
from nexusx.utils.type_utils import get_fk_fields

__all__ = [
    "AutoQueryConfig",
    "BatchPageConfig",
    "Direction",
    "OrderTerm",
    "PageOrder",
    "PaginationRootMeta",
    "add_dto_batch_roots",
    "add_standard_queries",
    "_apply_direction",
    "_build_order_expressions",
    "_column_name_from_term",
    "_resolve_page_orders",
    "_ResolvedOrderTerm",
    "_ResolvedPageOrder",
]


@dataclass(frozen=True)
class PaginationRootMeta:
    """Runtime metadata attached to a generated ``page_by_<key>_in`` root.

    Written by ``_create_page_by_keys_in_query`` onto the function object as
    ``func._pagination_root``; read by sdl_generator / introspection /
    query_executor for SDL rendering, ``__schema`` introspection, and
    pagination-root routing. A frozen dataclass (not a bare dict) so the
    contract is typed and key typos surface at import rather than as a
    runtime ``KeyError`` at a consumer.
    """

    entity: type
    fk_field: str
    fk_type: type
    package_name: str
    order_enum: type
    page_capability: BatchPageCapability


@dataclass(frozen=True)
class _OperationParam:
    name: str
    annotation: Any
    default: Any = inspect.Parameter.empty


@dataclass(frozen=True)
class _OperationMeta:
    name: str
    params: tuple[_OperationParam, ...]
    return_annotation: Any
    filter_input_type: type | None = None
    federation_batch_root: bool = False
    pagination_root: PaginationRootMeta | None = None
    extra_attrs: dict[str, Any] = field(default_factory=dict)


def _install_operation(method: Any, meta: _OperationMeta) -> Any:
    """Apply uniform ``__name__`` / ``__annotations__`` / ``__signature__`` metadata (#168 E1)."""
    func = unwrap_func(method)
    func.__name__ = meta.name
    annotations: dict[str, Any] = {
        p.name: p.annotation for p in meta.params
    }
    annotations["return"] = meta.return_annotation
    func.__annotations__ = annotations

    parameters = [
        inspect.Parameter("cls", inspect.Parameter.POSITIONAL_OR_KEYWORD),
        *(
            inspect.Parameter(
                p.name,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default=p.default,
                annotation=p.annotation,
            )
            for p in meta.params
        ),
    ]
    func.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
        parameters=parameters,
        return_annotation=meta.return_annotation,
    )
    func._nexusx_standard_query = True  # type: ignore[attr-defined]
    if meta.filter_input_type is not None:
        func._filter_input_type = meta.filter_input_type  # type: ignore[attr-defined]
    if meta.federation_batch_root:
        func._nexusx_federation_batch_root = True  # type: ignore[attr-defined]
    if meta.pagination_root is not None:
        func._pagination_root = meta.pagination_root  # type: ignore[attr-defined]
    for k, v in meta.extra_attrs.items():
        setattr(func, k, v)
    return method


def _is_generated_standard_query(entity: type, name: str) -> bool:
    """True when ``entity.<name>`` was installed by ``add_standard_queries`` on ``entity``."""
    raw = entity.__dict__.get(name)
    if raw is None:
        raw = getattr(entity, name, None)
    if raw is None:
        return False
    return bool(getattr(unwrap_func(raw), "_nexusx_standard_query", False))


class AutoQueryConfig:
    """Configuration for auto-generated standard queries.

    Pure policy: holds toggles and limits only. The async ``session_factory``
    used to execute ``by_id``/``by_filter`` is owned by the container
    (``Application`` / ``GraphQLHandler`` / MCP builder) and passed to
    :func:`add_standard_queries` separately — the config deliberately does not
    own a database connection. This lets one config be reused across apps that
    point at different databases.
    """

    def __init__(
        self,
        default_limit: int = 10,
        generate_by_id: bool = True,
        generate_by_filter: bool = True,
        enabled: bool = True,
    ):
        self.default_limit = default_limit
        self.generate_by_id = generate_by_id
        self.generate_by_filter = generate_by_filter
        self.enabled = enabled


async def _create_session_context(session_factory: Any) -> Any:
    """Create a session context, supporting sync and async factories."""
    session_context = session_factory()
    if inspect.isawaitable(session_context):
        session_context = await session_context
    return session_context


def _get_primary_key_fields(entity: type[SQLModel]) -> list[tuple[str, Any]]:
    """Get primary key fields from an entity."""
    primary_keys: list[tuple[str, Any]] = []
    table = getattr(entity, "__table__", None)
    table_primary_keys = (
        {column.name for column in table.primary_key.columns}
        if table is not None and getattr(table, "primary_key", None) is not None
        else set()
    )
    fk_fields = get_fk_fields(entity)

    for field_name, field_info in entity.model_fields.items():
        has_primary_key = field_name in table_primary_keys
        has_foreign_key = field_name in fk_fields

        if hasattr(field_info, "primary_key"):
            if field_info.primary_key is True:
                has_primary_key = True

        if not has_primary_key and hasattr(field_info, "metadata"):
            for meta in field_info.metadata:
                if hasattr(meta, "primary_key") and meta.primary_key is True:
                    has_primary_key = True
                    break

        if has_primary_key and not has_foreign_key:
            primary_keys.append((field_name, unwrap_optional_strict(field_info.annotation)))

    return primary_keys


def _create_filter_input_type(entity: type[SQLModel]) -> type:
    """Create a filter input type from entity fields."""
    field_definitions: dict[str, Any] = {}

    for field_name, field_info in entity.model_fields.items():
        if field_name.startswith("_") or field_name == "metadata":
            continue

        original_type: Any = field_info.annotation
        field_type = original_type | None
        field_definitions[field_name] = (field_type, Field(default=None))

    return create_model(f"{entity.__name__}FilterInput", **field_definitions)


def _create_by_id_query(entity: type[SQLModel], session_factory: Any) -> Any:
    """Create by_id query method (no query_meta, DataLoader handles relationships)."""
    primary_keys = _get_primary_key_fields(entity)
    if len(primary_keys) != 1:
        return None

    primary_key_name, primary_key_type = primary_keys[0]

    @query
    async def by_id(cls: Any, **kwargs: Any) -> Any:
        """Get entity by ID."""
        if primary_key_name not in kwargs:
            msg = f"Missing required primary key argument: {primary_key_name}"
            raise TypeError(msg)

        session_context = await _create_session_context(session_factory)
        async with session_context as session:
            stmt = select(cls).where(
                getattr(cls, primary_key_name) == kwargs[primary_key_name]
            )
            result = await session.exec(stmt)
            return result.first()

    return _install_operation(
        by_id,
        _OperationMeta(
            name="by_id",
            params=(_OperationParam(primary_key_name, primary_key_type),),
            return_annotation=entity | None,
        ),
    )


def _create_by_filter_query(
    entity: type[SQLModel],
    session_factory: Any,
    default_limit: int,
    filter_input_type: Any,
) -> Any:
    """Create by_filter query method (no query_meta)."""

    @query
    async def by_filter(
        cls: Any,
        filter: Any | None = None,
        limit: int = default_limit,
    ) -> Any:
        """Get entities by filter."""
        session_context = await _create_session_context(session_factory)
        async with session_context as session:
            stmt = select(cls)
            if filter is not None:
                if hasattr(filter, "model_dump"):
                    filter_values = filter.model_dump(exclude_none=True)
                elif isinstance(filter, dict):
                    filter_values = {
                        field_name: value
                        for field_name, value in filter.items()
                        if value is not None
                    }
                else:
                    filter_values = {
                        field_name: getattr(filter, field_name, None)
                        for field_name in filter_input_type.model_fields
                        if getattr(filter, field_name, None) is not None
                    }

                for field_name, value in filter_values.items():
                    if value is not None:
                        stmt = stmt.where(getattr(cls, field_name) == value)
            stmt = stmt.limit(limit)
            result = await session.exec(stmt)
            return list(result.all())

    return _install_operation(
        by_filter,
        _OperationMeta(
            name="by_filter",
            params=(
                _OperationParam("filter", filter_input_type | None, default=None),
                _OperationParam("limit", int, default=default_limit),
            ),
            return_annotation=list[entity],  # type: ignore[valid-type]
            filter_input_type=filter_input_type,
        ),
    )


def _create_by_keys_in_query(
    entity: type[SQLModel],
    session_factory: Any,
    field_name: str,
    field_type: Any,
) -> Any:
    """Create a ``by_<field>_in`` batch query root (``where field.in_(values)``)."""
    arg_name = f"{field_name}_list"
    method_name = f"by_{field_name}_in"

    @query
    async def by_field_in(cls: Any, **kwargs: Any) -> Any:
        """Batch-fetch entities where ``field`` is in the provided list."""
        if arg_name not in kwargs:
            msg = f"Missing required argument: {arg_name}"
            raise TypeError(msg)
        values = kwargs[arg_name]
        session_context = await _create_session_context(session_factory)
        async with session_context as session:
            stmt = select(cls).where(getattr(cls, field_name).in_(values))
            result = await session.exec(stmt)
            return list(result.all())

    return _install_operation(
        by_field_in,
        _OperationMeta(
            name=method_name,
            params=(_OperationParam(arg_name, list[field_type]),),
            return_annotation=list[entity],  # type: ignore[valid-type]
            federation_batch_root=True,
        ),
    )


def _create_page_by_keys_in_query(
    entity: type[SQLModel],
    session_factory: Any,
    field_name: str,
    field_type: Any,
    page_config: BatchPageConfig,
) -> Any:
    """Create a ``page_by_<field>_in`` paginated batch root for federation."""
    arg_name = f"{field_name}_list"
    method_name = f"page_by_{field_name}_in"
    resolved_orders = _resolve_page_orders(entity, page_config)
    enum_name = f"{entity.__name__}{pascal_case(field_name)}PageOrder"
    order_enum = Enum(enum_name, {name: name for name in resolved_orders})  # type: ignore[misc]
    capability = BatchPageCapability(
        default_order=page_config.default_order,
        orders=[
            PageOrderDescriptor(name=name, description=order.description)
            for name, order in resolved_orders.items()
        ],
    )

    @query
    async def page_by_field_in(cls: Any, **kwargs: Any) -> list[KeyedPaginatedPackage]:
        """Per-key paginated batch fetch (federation pagination root)."""
        from collections import defaultdict

        from sqlalchemy import func, select

        from nexusx.loader.pagination import PageArgs, Pagination

        if arg_name not in kwargs:
            msg = f"Missing required argument: {arg_name}"
            raise TypeError(msg)
        values = list(kwargs[arg_name])
        raw_fetch_all = kwargs.get("fetchAll")
        if raw_fetch_all is None:
            raw_fetch_all = kwargs.get("fetch_all")
        fetch_all = bool(raw_fetch_all) if raw_fetch_all is not None else False
        page_args = PageArgs(
            limit=None if fetch_all else kwargs.get("limit"),
            offset=kwargs.get("offset", 0),
            fetch_all=fetch_all,
        )
        raw_order = kwargs.get("order")
        if raw_order is None:
            raw_order = page_config.default_order
        order_name = raw_order.value if isinstance(raw_order, Enum) else raw_order
        if order_name not in resolved_orders:
            msg = (
                f"Unknown order profile {order_name!r} for "
                f"{cls.__name__}.{method_name}"
            )
            raise ValueError(msg)
        resolved_order = resolved_orders[order_name]
        effective_terms = _apply_direction(
            resolved_order.terms, kwargs.get("direction")
        )
        pagination_selection = kwargs.get("__nexusx_pagination_selection")
        want_total_count = (
            pagination_selection is None
            or "total_count" in pagination_selection
        )
        compute_totals = want_total_count or fetch_all
        effective_limit = page_args.effective_limit

        if not values:
            return []

        session_context = await _create_session_context(session_factory)
        async with session_context as session:
            fk_col = getattr(cls, field_name)
            window_order = _build_order_expressions(cls, effective_terms)

            rn_label = "_nx_rn"
            tc_label = "_nx_tc"
            row_num_col = func.row_number().over(
                partition_by=fk_col,
                order_by=window_order,
            ).label(rn_label)
            inner_columns: list[Any] = [cls, row_num_col]
            if compute_totals:
                inner_columns.append(
                    func.count().over(partition_by=fk_col).label(tc_label)
                )
            inner = select(*inner_columns).where(fk_col.in_(values))
            subq = inner.subquery()

            rn_col = subq.c[rn_label]
            fk_col_sub = subq.c[field_name]
            outer_order = _build_order_expressions(subq.c, effective_terms)

            if fetch_all:
                outer = select(subq).order_by(fk_col_sub, *outer_order)
            else:
                assert effective_limit is not None
                start = page_args.offset + 1
                end = page_args.offset + effective_limit + 1  # peek-by-1
                outer = (
                    select(subq)
                    .where(rn_col.between(start, end))
                    .order_by(fk_col_sub, *outer_order)
                )
            rows = (await session.exec(outer)).all()

            grouped: dict[Any, list[Any]] = defaultdict(list)
            total_counts: dict[Any, int] = {}
            entity_fields = set(cls.model_fields.keys())
            for row in rows:
                mapping = row._mapping
                fk_val = mapping[field_name]
                grouped[fk_val].append(mapping)
                if compute_totals:
                    total_counts[fk_val] = mapping[tc_label]

            missing = (
                [v for v in values if v not in total_counts]
                if compute_totals
                else []
            )
            if missing:
                count_q = (
                    select(fk_col, func.count().label(tc_label))
                    .where(fk_col.in_(missing))
                    .group_by(fk_col)
                )
                for row in (await session.exec(count_q)).all():
                    total_counts[row[0]] = row[1]

            if fetch_all:
                cap = page_args.max_fetch_all
                over = [v for v, tc in total_counts.items() if tc > cap]
                if over:
                    raise ValueError(
                        f"fetchAll exceeded max_fetch_all={cap} for "
                        f"{len(over)} key(s) (e.g. {over[0]!r} with "
                        f"total_count={total_counts[over[0]]}); use windowed "
                        "pagination (limit/offset) instead"
                    )

            packages: list[KeyedPaginatedPackage] = []
            for v in values:
                page_rows = grouped.get(v, [])[:effective_limit]
                items = [
                    cls(**{k: r[k] for k in entity_fields if k in r})
                    for r in page_rows
                ]
                has_more = (
                    not fetch_all
                    and effective_limit is not None
                    and effective_limit > 0
                    and len(grouped.get(v, [])) > effective_limit
                )
                pagination = Pagination(has_more=has_more)
                if want_total_count:
                    pagination.total_count = total_counts.get(v, 0)
                packages.append(KeyedPaginatedPackage(
                    items=items,
                    pagination=pagination,
                    fk_field=field_name,
                    fk_value=v,
                ))
            return packages

    package_name = f"{entity.__name__}{pascal_case(field_name)}PagePackage"
    return _install_operation(
        page_by_field_in,
        _OperationMeta(
            name=method_name,
            params=(
                _OperationParam(arg_name, list[field_type]),
                _OperationParam("order", order_enum, default=page_config.default_order),
                _OperationParam("direction", Direction, default=None),
                _OperationParam("limit", int | None, default=None),
                _OperationParam("offset", int, default=0),
                _OperationParam("fetchAll", bool | None, default=None),
            ),
            return_annotation=list[KeyedPaginatedPackage],
            pagination_root=PaginationRootMeta(
                entity=entity,
                fk_field=field_name,
                fk_type=field_type,
                package_name=package_name,
                order_enum=order_enum,
                page_capability=capability,
            ),
        ),
    )


def build_standard_queries_for_entities(
    entities: list[type[SQLModel]],
    config: AutoQueryConfig,
    session_factory: Any,
) -> dict[type[SQLModel], dict[str, Any]]:
    """Build per-handler standard query methods without relying on shared class state.

    Returns ``{entity: {method_name: descriptor}}`` for every generated root
    that is not overridden by a user-written method on ``entity``.
    """
    if not config.enabled:
        return {}

    per_entity: dict[type[SQLModel], dict[str, Any]] = {}
    for entity in entities:
        generated: dict[str, Any] = {}
        if config.generate_by_id and (
            not hasattr(entity, "by_id") or _is_generated_standard_query(entity, "by_id")
        ):
            by_id_method = _create_by_id_query(entity, session_factory)
            if by_id_method is not None:
                generated["by_id"] = by_id_method

        if config.generate_by_filter and (
            not hasattr(entity, "by_filter")
            or _is_generated_standard_query(entity, "by_filter")
        ):
            filter_input_type = _create_filter_input_type(entity)
            generated["by_filter"] = _create_by_filter_query(
                entity,
                session_factory,
                config.default_limit,
                filter_input_type,
            )

        fed_keys = getattr(entity, "__federation_keys__", []) or []
        page_config = getattr(entity, "__pagination_orders__", None)
        for field_name in fed_keys:
            if field_name not in entity.model_fields:
                msg = (
                    f"{entity.__name__}.__federation_keys__ field {field_name!r} "
                    f"is not a column on {entity.__name__}"
                )
                raise ValueError(msg)
            field_type = unwrap_optional_strict(
                entity.model_fields[field_name].annotation
            )
            method_name = f"by_{field_name}_in"
            if not hasattr(entity, method_name) or _is_generated_standard_query(
                entity, method_name
            ):
                generated[method_name] = _create_by_keys_in_query(
                    entity, session_factory, field_name, field_type,
                )
            if page_config is not None:
                page_method_name = f"page_by_{field_name}_in"
                if not hasattr(entity, page_method_name) or _is_generated_standard_query(
                    entity, page_method_name
                ):
                    generated[page_method_name] = _create_page_by_keys_in_query(
                        entity, session_factory, field_name, field_type, page_config,
                    )
        if generated:
            per_entity[entity] = generated
    return per_entity


def add_standard_queries(
    entities: list[type[SQLModel]],
    config: AutoQueryConfig,
    session_factory: Any,
) -> dict[type[SQLModel], dict[str, Any]]:
    """Add standard queries (by_id, by_filter, federation batch roots) to entities.

    User-defined methods are preserved; previously generated standard-query
    roots are rebound to ``session_factory`` so calling ``add_standard_queries``
    with a new session factory never leaves stale closures behind (#168 E1).
    """
    generated = build_standard_queries_for_entities(entities, config, session_factory)
    for entity, methods in generated.items():
        for name, method in methods.items():
            setattr(entity, name, method)
    return generated


# ──────────────────────────────────────────────────────────────────────
# specs/016 — DTO batch roots (γ-path member public DTO 取数入口)
# ──────────────────────────────────────────────────────────────────────


def _create_dto_by_keys_in_query(
    dto_cls: type,
    base_entity: type[SQLModel],
    join_key: str,
    er_manager: Any,
    session_factory: Any,
    page_orders_resolved: dict[str, Any] | None = None,
    default_order: str | None = None,
) -> Any:
    """Create a ``by_<join_key>_in(values) -> list[dict]`` DTO batch root."""
    subset_fields = list(getattr(dto_cls, "__subset_fields__", []) or [])
    # Built on FIRST USE and reused. ``ErManager.create_resolver()`` freezes the
    # registry by contract, and this function runs inside ``GraphQLHandler``
    # construction (``add_dto_batch_roots``) — creating the class there froze
    # the manager at construction time and made the previously legal
    # ``handler = GraphQLHandler(...); handler.er.add_virtual_entities(...)``
    # raise (#169 review). Lazy creation keeps "frozen after first request".
    resolver_cls: type | None = None

    async def by_key_in(
        values: list[Any],
        order: str | None = None,
        direction: Any = None,
        limit: int | None = None,
        offset: int = 0,
        fetch_all: bool = False,
    ) -> list[dict[str, Any]]:
        if not values:
            return []
        if limit == 0 and not fetch_all:
            return []
        from sqlalchemy import func

        from nexusx.loader.pagination import PageArgs

        if limit is not None and limit < 0:
            raise ValueError("limit must be greater than or equal to 0")
        if offset < 0:
            raise ValueError("offset must be greater than or equal to 0")
        if direction is not None and direction not in ("asc", "desc"):
            raise ValueError(
                f"Invalid direction {direction!r} for "
                f"{dto_cls.__name__}.{join_key}"
            )

        order_terms = None
        if page_orders_resolved is not None:
            order_name = order or default_order
            if order_name is not None:
                if order_name not in page_orders_resolved:
                    raise ValueError(
                        f"Unknown order profile {order_name!r} for "
                        f"DTO {dto_cls.__name__}.{join_key}"
                    )
                order_terms = _apply_direction(
                    page_orders_resolved[order_name].terms, direction,
                )

        session_context = await _create_session_context(session_factory)
        async with session_context as session:
            fk_col = getattr(base_entity, join_key)
            if order_terms is not None:
                page_args = PageArgs(
                    limit=None if fetch_all else limit,
                    offset=offset,
                    fetch_all=fetch_all,
                )
                effective_limit = page_args.effective_limit
                rn_label = "_nx_rn"
                inner_order = _build_order_expressions(base_entity, order_terms)
                row_num_col = func.row_number().over(
                    partition_by=fk_col, order_by=inner_order,
                ).label(rn_label)
                inner = select(base_entity, row_num_col).where(fk_col.in_(values))
                subq = inner.subquery()
                rn_col = subq.c[rn_label]
                fk_col_sub = subq.c[join_key]
                if fetch_all:
                    outer = select(subq).order_by(
                        fk_col_sub, *_build_order_expressions(subq.c, order_terms)
                    )
                else:
                    assert effective_limit is not None
                    start = offset + 1
                    end = offset + effective_limit
                    outer = (
                        select(subq)
                        .where(rn_col.between(start, end))
                        .order_by(fk_col_sub, *_build_order_expressions(subq.c, order_terms))
                    )
                import warnings as _warnings

                with _warnings.catch_warnings():
                    _warnings.simplefilter("ignore", DeprecationWarning)
                    sql_rows = (await session.execute(outer)).all()
                entity_fields = set(base_entity.model_fields.keys())
                entities = [
                    base_entity(**{
                        k: r._mapping[k] for k in entity_fields if k in r._mapping
                    })
                    for r in sql_rows
                ]
            else:
                stmt = select(base_entity).where(fk_col.in_(values))
                entities = list((await session.exec(stmt)).all())
        if fetch_all:
            from collections import Counter

            from nexusx.loader.pagination import MAX_FETCH_ALL

            per_key = Counter(getattr(e, join_key, None) for e in entities)
            over = [k for k, c in per_key.items() if c > MAX_FETCH_ALL]
            if over:
                raise ValueError(
                    f"fetchAll exceeded max_fetch_all={MAX_FETCH_ALL} for "
                    f"{len(over)} key(s) (e.g. {over[0]!r} with "
                    f"{per_key[over[0]]} rows); use windowed pagination "
                    "(limit/offset) instead"
                )
        if not entities:
            return []
        dtos = [
            dto_cls(**{f: getattr(e, f, None) for f in subset_fields})
            for e in entities
        ]
        nonlocal resolver_cls
        if resolver_cls is None:
            resolver_cls = er_manager.create_resolver()
        resolved = await resolver_cls().resolve(dtos)
        payload: list[dict[str, Any]] = []
        for dto in resolved:
            row = dto.model_dump(mode="json")
            row[join_key] = getattr(dto, join_key)
            payload.append(row)
        return payload

    by_key_in.__name__ = f"by_{join_key}_in"
    return by_key_in


def add_dto_batch_roots(er_manager: Any) -> None:
    """Register a DTO batch root for each federation-public DTO on the member."""
    from nexusx.federation.introspect import _type_expr
    from nexusx.federation.manager import _SUPPORTED_JOIN_TYPES, _normalize_join_type
    from nexusx.subset import get_subset_source

    public_dtos = er_manager.get_public_dtos()
    if not public_dtos:
        er_manager.register_dto_batch_roots({})
        return

    session_factory = er_manager.session_factory
    batch_roots: dict[str, tuple[Any, str]] = {}
    for dto_cls in public_dtos:
        join_key = getattr(dto_cls, "__federation_join_key__", None)
        if not join_key:
            continue
        base_entity = get_subset_source(dto_cls)
        if base_entity is None:
            raise ValueError(
                f"{dto_cls.__name__} is federation-public but has no subset "
                f"source entity; cannot generate a DTO batch root."
            )
        if join_key not in base_entity.model_fields:
            raise ValueError(
                f"{dto_cls.__name__} join_key {join_key!r} is not a column on "
                f"base entity {base_entity.__name__}; cannot batch-fetch by it."
            )
        join_type_name = _normalize_join_type(
            _type_expr(base_entity.model_fields[join_key].annotation)
        )
        if join_type_name is None or join_type_name not in _SUPPORTED_JOIN_TYPES:
            supported = ", ".join(sorted(_SUPPORTED_JOIN_TYPES))
            raise ValueError(
                f"{dto_cls.__name__} federation join key {join_key!r} has "
                f"unsupported type {join_type_name!r} on {base_entity.__name__}; "
                f"DTO federation serializes keys over JSON — supported join-key "
                f"types: {supported}."
            )
        cfg = getattr(base_entity, "__pagination_orders__", None)
        page_orders_resolved = None
        default_order = None
        if cfg is not None:
            page_orders_resolved = _resolve_page_orders(base_entity, cfg)
            default_order = cfg.default_order
        batch_roots[dto_cls.__name__] = (
            _create_dto_by_keys_in_query(
                dto_cls, base_entity, join_key, er_manager, session_factory,
                page_orders_resolved=page_orders_resolved,
                default_order=default_order,
            ),
            join_key,
        )
    er_manager.register_dto_batch_roots(batch_roots)
