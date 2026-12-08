"""ErManager — inspects ORM metadata, creates DataLoaders, produces Resolvers.

Central hub for entity-relationship management. Accepts a SQLModel base class
or explicit entity list, auto-discovers relationships, and provides
``create_resolver()`` for building request-scoped Resolver instances.
"""

from __future__ import annotations

import logging
import warnings
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol, cast, runtime_checkable

from aiodataloader import DataLoader
from pydantic import BaseModel
from sqlmodel import SQLModel

from nexusx.federation.relationship import RemoteRelationship, parse_qualified_name
from nexusx.federation.transport import FederationTransport
from nexusx.loader.factories import (
    create_many_to_many_loader,
    create_many_to_one_loader,
    create_one_to_many_loader,
    create_page_many_to_many_loader,
    create_page_one_to_many_loader,
)
from nexusx.loader.pagination import BatchPageCapability, PageOrderDescriptor
from nexusx.relationship import Relationship, get_custom_relationships

logger = logging.getLogger(__name__)

# The direction is a closed set; ``Literal`` (spec 026 / issue #160 DESIGN_5)
# replaces the free ``str`` with the same runtime values, so equality checks
# and the ER diagram keep working while mypy can flag typos.
RelationshipDirection = Literal[
    "MANYTOONE",  # FK on the source side points at the target
    "ONETOMANY",  # list: target rows carry a FK back to the source
    "ONETOMANY_SCALAR",  # reverse one-to-one (uselist=False)
    "MANYTOMANY",  # list through a secondary table
    "CUSTOM",  # user-declared ``__relationships__`` entry (non-ORM)
]


@dataclass(kw_only=True, frozen=True)
class RelationshipInfo(ABC):
    """Base: the orthogonal facts every relationship variant shares.

    2026-11 variants refactor (relationship-variants plan §三): the flat
    kind-tagged record became four typed variants — the kind discriminator
    IS the type now, and illegal states are unrepresentable at construction
    (e.g. a coalesced relationship cannot carry a loader: the field does not
    exist on ``RemoteCoalescedRelationship``).

    2026-11 / spec 026: an explicit ``ABC`` (instantiating the base raises
    ``TypeError``), a ``Literal`` direction, and — on the three variants that
    load — a **required** ``loader``. Consumers branch via ``isinstance`` or
    the polymorphic ``can_paginate`` (static capability) / ``is_paginated``
    (active pagination shape) and read loaders through ``loader_classes()``,
    :func:`plain_loader_of` or :func:`page_capability_of` instead of
    ``getattr(rel, "loader", None)`` — which the type system could not see
    and which silently returned ``None`` for a mis-wired variant.
    """

    name: str  # relationship field name on the entity
    direction: RelationshipDirection
    fk_field: str  # FK field on the *source* entity used as loader key
    target_entity: type[SQLModel]  # target entity class
    is_list: bool  # True for one-to-many / many-to-many lists
    description: str | None = None  # surfaced in voyager/ER diagram

    @property
    @abstractmethod
    def can_paginate(self) -> bool:
        """Static capability: can this relationship's source window at all?"""

    @property
    @abstractmethod
    def is_paginated(self) -> bool:
        """Active pagination shape ({items, pagination} in the schema)."""

    def loader_classes(self) -> tuple[type[DataLoader[Any, Any]], ...]:
        """Every DataLoader[Any, Any] class this variant carries (empty for coalesced)."""
        return ()


@dataclass(kw_only=True, frozen=True)
class LocalRelationship(RelationshipInfo):
    """Local SQL-backed relationship — capability is constant (SQL slices
    anytime); ``page_loader`` expresses ASSEMBLY (declared ``order_by``),
    not capability. The two are orthogonal (plan §三, scenario 4)."""

    loader: type[DataLoader[Any, Any]]  # every local rel is built with a loader
    page_loader: type[DataLoader[Any, Any]] | None = None  # assembled iff order_by declared
    sort_field: str | None = None  # sort column for pagination
    page_capability: BatchPageCapability | None = None  # local order profiles
    max_page_size: int = 100

    @property
    def can_paginate(self) -> bool:
        return True

    @property
    def is_paginated(self) -> bool:
        return self.is_list and self.page_loader is not None

    def loader_classes(self) -> tuple[type[DataLoader[Any, Any]], ...]:
        return (self.loader, self.page_loader) if self.page_loader else (self.loader,)


@dataclass(kw_only=True, frozen=True)
class RemotePlainRelationship(RelationshipInfo):
    """Remote, un-paged: the member exposes only ``by_<key>_in`` — there is
    no pagination channel on the wire. Plain fetch via fetch_remote_subtree()."""

    loader: type[DataLoader[Any, Any]]
    target_service: str | None = None

    @property
    def can_paginate(self) -> bool:
        return False

    @property
    def is_paginated(self) -> bool:
        return False

    def loader_classes(self) -> tuple[type[DataLoader[Any, Any]], ...]:
        return (self.loader,)


@dataclass(kw_only=True, frozen=True)
class RemotePagedRelationship(RelationshipInfo):
    """Remote paged: the member exposes ``page_by_<key>_in`` (auto-detected
    from ``__pagination_orders__``, specs/021). ``page_loader`` /
    ``page_capability`` have NO defaults — construction IS the commitment;
    a "declared paged remote without a loader" is unconstructible."""

    loader: type[DataLoader[Any, Any]]
    page_loader: type[DataLoader[Any, Any]]
    page_capability: BatchPageCapability  # specs/014
    target_service: str | None = None
    max_page_size: int = 100

    @property
    def can_paginate(self) -> bool:
        return True

    @property
    def is_paginated(self) -> bool:
        return True

    def loader_classes(self) -> tuple[type[DataLoader[Any, Any]], ...]:
        return (self.loader, self.page_loader)


@dataclass(kw_only=True, frozen=True)
class RemoteCoalescedRelationship(RelationshipInfo):
    """Coalesced (β): resolved inside the owning service's nested fetch and
    read off the instance attribute — NOT loaded per-edge. There are no
    loader fields on this type, so "coalesced with a page loader" is
    unconstructible (TypeError at construction). ``paginated`` mirrors the
    member's declared response shape for the nested payload."""

    target_service: str | None = None
    paginated: bool = False

    @property
    def can_paginate(self) -> bool:
        return self.paginated

    @property
    def is_paginated(self) -> bool:
        return self.is_list and self.paginated


# The three loading variants — the only ones with a ``loader`` field.
_LoadingRelationship = (LocalRelationship, RemotePlainRelationship, RemotePagedRelationship)


def plain_loader_of(rel: RelationshipInfo) -> type[DataLoader[Any, Any]] | None:
    """The variant's non-paged loader class; ``None`` for coalesced.

    The one place that knows which variants carry a loader, so lookups stop
    reading ``rel.loader`` off the base type (an ``attr-defined`` mypy could
    not see through and an ``AttributeError`` at runtime for coalesced).
    """
    if isinstance(rel, _LoadingRelationship):
        return rel.loader
    return None


def page_capability_of(rel: RelationshipInfo) -> BatchPageCapability | None:
    """The declared order profiles, for the variants that can have them."""
    if isinstance(rel, (LocalRelationship, RemotePagedRelationship)):
        return rel.page_capability
    return None


def _expect_single_pair(pairs: Any, message: str) -> tuple[Any, Any]:
    pair_list = list(pairs)
    if len(pair_list) != 1:
        raise NotImplementedError(message)
    return cast(tuple[Any, Any], pair_list[0])


def _extract_sort_field(order_by: Any) -> str:
    """Extract column name from a SQLAlchemy order_by clause.

    Handles plain column references (Column.key), as well as
    desc(Column) / asc(Column) UnaryExpression wrappers.
    """
    if isinstance(order_by, (list, tuple)):
        if len(order_by) == 0:
            raise ValueError("order_by cannot be empty")
        if len(order_by) > 1:
            raise ValueError(
                f"Only single-column sorting is supported, got {len(order_by)} columns"
            )
        order_by = order_by[0]

    # Handle UnaryExpression: desc(Column), asc(Column)
    if hasattr(order_by, "element"):
        inner = order_by.element
        if hasattr(inner, "key"):
            return cast(str, inner.key)

    if hasattr(order_by, "key"):
        return cast(str, order_by.key)

    raise ValueError(
        f"Unable to extract sort field from order_by clause: {order_by}. "
        f"Please use a simple column reference like Post.id or desc(Post.id)"
    )


def _resolve_local_page_capability(
    target_entity: type[SQLModel],
) -> tuple[Any, Any]:
    """Build a ``BatchPageCapability`` for a local paginated relationship.

    specs/020: the order profile belongs to the SORTED object — the
    relationship's TARGET (e.g. Comment), not the owner (Review). Comment's sort
    is declared once on Comment.__pagination_orders__ and reused by every owner
    that references it, so we read target_entity.__pagination_orders__ here.
    Profiles are validated with federation's ``_resolve_page_orders`` (enum-safe
    names, single-column, SQL column, direction, nullable nulls, default∈keys) —
    fail-fast at startup.

    Returns ``(capability, resolved_orders)`` — ``capability`` is the descriptor
    (names only) used for schema rendering; ``resolved_orders`` carries the
    physical ``OrderTerm``s the page_loader needs to build ORDER BY. Both None
    when the target has no profile (falls back to sort_field). specs/015.
    """
    cfg = getattr(target_entity, "__pagination_orders__", None)
    if cfg is None:
        return None, None
    from nexusx.standard_queries import _resolve_page_orders

    resolved = _resolve_page_orders(target_entity, cfg)
    capability = BatchPageCapability(
        default_order=cfg.default_order,
        orders=[
            PageOrderDescriptor(name=n, description=o.description)
            for n, o in resolved.items()
        ],
    )
    return capability, resolved


def _is_backref_created(rel: Any, source_kls: type[SQLModel]) -> bool:
    """True if ``rel`` was auto-created by SQLAlchemy's ``backref``.

    backref propagates the forward side's conditional primaryjoin to the
    reverse relationship verbatim; from the reverse side those conditions
    reference its *source* table and would raise at ErManager construction.
    The user never wrote the reverse relationship, so extraction is skipped
    (with a warning) and it keeps plain-FK semantics; the forward side's
    declared conditions still apply there.

    Detected via ``__sqlmodel_relationships__`` — the class's declared
    ``Relationship()`` fields; a backref-created relationship never appears
    in it. When the attribute is absent we report False: never silently
    skip conditions, only skip relationships we can prove undeclared.
    """
    declared = getattr(source_kls, "__sqlmodel_relationships__", None)
    return isinstance(declared, dict) and rel.key not in declared


def _extract_extra_filters(
    rel: Any,
    source_kls: type[SQLModel],
    target_kls: type[SQLModel],
    *,
    use_secondaryjoin: bool = False,
) -> list[Any] | None:
    """Extract non-FK extra conditions from a relationship's join declaration.

    Supports soft-delete-style constraints declared via SQLAlchemy's native
    mechanism (specs/025)::

        Relationship(sa_relationship_kwargs={
            "primaryjoin": "and_(User.id==Comment.owner_id, "
            "Comment.status=='active')",
            "viewonly": True,   # recommended (write-side semantics), not required
        })

    Extraction walks the join expression **as a tree** (specs/025 research D1):
    top-level ``and_`` clauses are examined individually; ``or_`` / ``not_``
    boolean combinations are kept **whole** as a single condition (flattening
    them would silently rewrite OR into AND). Column-vs-column equalities that
    match the relationship's FK pair (``local_remote_pairs`` — or
    ``secondary_synchronize_pairs`` for M2M) are skipped: the loaders' ``IN``
    queries already implement them; a **non-equality** operator on the FK pair
    raises instead of being silently treated as equality. For M2M, both join
    sides are examined (conditions on link/target columns are executable
    regardless of which side declares them — the loader routes by column
    table). Backref-created reverse relationships are skipped entirely (see
    ``_is_backref_created``).

    Loader SQL only reads the target table (+ secondary for M2M), so all of
    these raise ValueError at loader-build time (fail-fast, like
    ``__pagination_orders__``):

    - extra conditions referencing any other table's columns (e.g. source-
      entity columns, on either join side);
    - for M2M, a single condition spanning **both** the target and the
      secondary table — the loader runs separate per-table queries;
    - non-equality comparisons on the FK pair;
    - function expressions / subqueries inside extra conditions.

    Returns None when the relationship declares no extra conditions (pure FK
    join) — existing behavior is completely unchanged for such relationships.
    """
    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy.sql import operators
    from sqlalchemy.sql.elements import BinaryExpression, BooleanClauseList, ColumnClause
    from sqlalchemy.sql.functions import Function
    from sqlalchemy.sql.selectable import Selectable
    from sqlalchemy.sql.visitors import iterate

    from nexusx.loader.factories import _iter_condition_columns

    if _is_backref_created(rel, source_kls):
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
    # Target-side readable tables — includes parent tables for joined-table
    # inheritance; plus the secondary table for M2M.
    mapper = sa_inspect(target_kls)
    assert mapper is not None
    target_tables: set[Any] = set(mapper.tables)
    allowed_tables: set[Any] = set(target_tables)
    if use_secondaryjoin:
        if rel.secondary is not None:
            allowed_tables.add(rel.secondary)

    def _is_column(x: Any) -> bool:
        return isinstance(x, ColumnClause)

    def _col_sig(col: Any) -> tuple[Any, ...]:
        # schema-qualified: same table name in two schemas must not collide
        return (col.table.schema, col.table.name, col.key)

    def _pair_keys(pairs: Any) -> set[tuple[Any, ...]]:
        keys: set[tuple[Any, ...]] = set()
        for left_col, right_col in pairs:
            keys.add((*_col_sig(left_col), *_col_sig(right_col)))
            keys.add((*_col_sig(right_col), *_col_sig(left_col)))
        return keys

    def _top_level_clauses(expr: Any) -> list[Any]:
        """Split top-level ``and_``; keep ``or_`` / ``not_`` / atoms whole."""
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
                        continue  # FK equality pair — handled by the IN query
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
            cols = _iter_condition_columns(extra)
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


def _inspect_relationships(
    entity_kls: type[SQLModel],
    all_entities: set[type[SQLModel]],
    session_factory: Callable[..., Any],
) -> list[RelationshipInfo]:
    """Inspect a single entity's ORM relationships and create loaders."""
    from sqlalchemy import inspect
    from sqlalchemy.orm import MANYTOMANY, MANYTOONE, ONETOMANY

    try:
        mapper = inspect(entity_kls)
    except Exception:
        # Not a mapped entity (no table=True)
        return []
    if mapper is None or not hasattr(mapper, "relationships"):
        return []

    results: list[RelationshipInfo] = []

    for rel in mapper.relationships:
        target_entity = rel.mapper.class_

        # Only process relationships to known entities
        if target_entity not in all_entities:
            logger.debug(
                "Skipping %s.%s: target %s not in entity list",
                entity_kls.__name__,
                rel.key,
                target_entity.__name__,
            )
            continue

        direction = rel.direction
        rel_name = rel.key

        if direction is MANYTOONE:
            local_col, remote_col = _expect_single_pair(
                rel.local_remote_pairs,
                f"Composite FK not supported for MANYTOONE: {entity_kls.__name__}.{rel_name}",
            )
            fk_field = local_col.key
            loader = create_many_to_one_loader(
                source_kls=entity_kls,
                rel_name=rel_name,
                target_kls=target_entity,
                target_remote_col_name=remote_col.key,
                session_factory=session_factory,
                filters=_extract_extra_filters(rel, entity_kls, target_entity),
            )
            results.append(
                LocalRelationship(
                    name=rel_name,
                    direction="MANYTOONE",
                    fk_field=fk_field,
                    target_entity=target_entity,
                    is_list=False,
                    loader=loader,
                )
            )

        elif direction is ONETOMANY:
            local_col, remote_col = _expect_single_pair(
                rel.local_remote_pairs,
                f"Composite FK not supported for ONETOMANY: {entity_kls.__name__}.{rel_name}",
            )
            fk_field = local_col.key

            if rel.uselist is False:
                # Reverse one-to-one (treated as scalar)
                from nexusx.loader.factories import (
                    create_many_to_one_loader as _m2o,
                )

                loader = _m2o(
                    source_kls=entity_kls,
                    rel_name=rel_name,
                    target_kls=target_entity,
                    target_remote_col_name=remote_col.key,
                    session_factory=session_factory,
                    filters=_extract_extra_filters(rel, entity_kls, target_entity),
                )
                results.append(
                    LocalRelationship(
                        name=rel_name,
                        direction="ONETOMANY_SCALAR",
                        fk_field=fk_field,
                        target_entity=target_entity,
                        is_list=False,
                        loader=loader,
                    )
                )
            else:
                # List relationship — create regular + optional paginated loader
                page_capability, page_orders_resolved = _resolve_local_page_capability(
                    target_entity
                )
                sort_field = None
                page_loader = None
                o2m_filters = _extract_extra_filters(rel, entity_kls, target_entity)

                order_by = rel.order_by
                if order_by and order_by is not False:
                    sort_field = _extract_sort_field(order_by)
                    target_mapper = inspect(target_entity)
                    pk_col_name = target_mapper.primary_key[0].name

                    page_loader = create_page_one_to_many_loader(
                        source_kls=entity_kls,
                        rel_name=rel_name,
                        target_kls=target_entity,
                        target_fk_col_name=remote_col.key,
                        sort_field=sort_field,
                        pk_col_name=pk_col_name,
                        session_factory=session_factory,
                        filters=o2m_filters,
                        page_orders_resolved=page_orders_resolved,
                        default_order=(
                            page_capability.default_order
                            if page_capability is not None
                            else None
                        ),
                    )

                loader = create_one_to_many_loader(
                    source_kls=entity_kls,
                    rel_name=rel_name,
                    target_kls=target_entity,
                    target_fk_col_name=remote_col.key,
                    session_factory=session_factory,
                    filters=o2m_filters,
                )

                results.append(
                    LocalRelationship(
                        name=rel_name,
                        direction="ONETOMANY",
                        fk_field=fk_field,
                        target_entity=target_entity,
                        is_list=True,
                        loader=loader,
                        page_loader=page_loader,
                        sort_field=sort_field,
                        page_capability=page_capability,
                    )
                )

        elif direction is MANYTOMANY:
            secondary = rel.secondary
            if secondary is None:
                raise NotImplementedError(
                    f"MANYTOMANY without secondary table: {entity_kls.__name__}.{rel_name}"
                )

            source_col, secondary_local_col = _expect_single_pair(
                rel.synchronize_pairs,
                f"Composite source pair not supported: {entity_kls.__name__}.{rel_name}",
            )
            target_col, secondary_remote_col = _expect_single_pair(
                rel.secondary_synchronize_pairs,
                f"Composite target pair not supported: {entity_kls.__name__}.{rel_name}",
            )
            fk_field = source_col.key

            page_capability, m2m_orders_resolved = _resolve_local_page_capability(
                target_entity
            )
            sort_field = None
            page_loader = None
            # Extra conditions may sit on either join side (primaryjoin or
            # secondaryjoin); extraction validates the referenced columns.
            m2m_filters = _extract_extra_filters(
                rel, entity_kls, target_entity, use_secondaryjoin=True
            )

            order_by = rel.order_by
            if order_by and order_by is not False:
                sort_field = _extract_sort_field(order_by)
                target_mapper = inspect(target_entity)
                pk_col_name = target_mapper.primary_key[0].name

                page_loader = create_page_many_to_many_loader(
                    source_kls=entity_kls,
                    rel_name=rel_name,
                    target_kls=target_entity,
                    secondary_table=secondary,
                    secondary_local_col_name=secondary_local_col.key,
                    secondary_remote_col_name=secondary_remote_col.key,
                    target_match_col_name=target_col.key,
                    sort_field=sort_field,
                    pk_col_name=pk_col_name,
                    session_factory=session_factory,
                    filters=m2m_filters,
                    page_orders_resolved=m2m_orders_resolved,
                    default_order=(
                        page_capability.default_order
                        if page_capability is not None
                        else None
                    ),
                )

            loader = create_many_to_many_loader(
                source_kls=entity_kls,
                rel_name=rel_name,
                target_kls=target_entity,
                secondary_table=secondary,
                secondary_local_col_name=secondary_local_col.key,
                secondary_remote_col_name=secondary_remote_col.key,
                target_match_col_name=target_col.key,
                session_factory=session_factory,
                filters=m2m_filters,
            )

            results.append(
                LocalRelationship(
                    name=rel_name,
                    direction="MANYTOMANY",
                    fk_field=fk_field,
                    target_entity=target_entity,
                    is_list=True,
                    loader=loader,
                    page_loader=page_loader,
                    sort_field=sort_field,
                    page_capability=page_capability,
                )
            )

    return results


def _build_custom_relationship_info(rel: Relationship) -> RelationshipInfo:
    """Convert a custom Relationship to a RelationshipInfo with a DataLoader[Any, Any] class."""
    loader_fn = rel.loader

    class _CustomLoader(DataLoader[Any, Any]):
        async def batch_load_fn(self, keys: list[Any]) -> list[Any]:
            return cast(list[Any], await loader_fn(keys))

    _CustomLoader.__name__ = f"CustomLoader_{rel.name}"
    _CustomLoader.__qualname__ = f"CustomLoader_{rel.name}"

    return LocalRelationship(
        name=rel.name,
        direction="CUSTOM",
        fk_field=rel.fk,
        target_entity=rel.target_entity,
        is_list=rel.is_list,
        loader=_CustomLoader,
        description=rel.description,
    )


class ErManager:
    """Entity-Relationship manager — the central hub for nexusx.

    Inspects SQLModel ORM metadata to auto-discover relationships,
    creates DataLoaders, and produces request-scoped Resolver instances.

    Usage::

        er = ErManager(base=SQLModel, session_factory=async_session)
        resolver = er.create_resolver(context={"user_id": 1})
        result = await resolver.resolve(dtos)
    """

    def __init__(
        self,
        session_factory: Callable[..., Any],
        base: type | None = None,
        entities: list[type[SQLModel]] | None = None,
        split_loader_by_type: bool = False,
        service_name: str | None = None,
        expose_mounted_endpoints: bool = False,
        dto_classes: list[type[BaseModel]] | None = None,
        color: str | None = None,
    ):
        if base is not None and entities is not None:
            raise ValueError("base and entities are mutually exclusive")
        if base is not None:
            from nexusx.discovery import EntityDiscovery
            resolved_entities = list(EntityDiscovery(base).discover(include_all=True))
        elif entities is not None:
            resolved_entities = list(entities)
        else:
            raise ValueError("Either base or entities must be provided")

        self._session_factory = session_factory
        self._split_mode = split_loader_by_type
        # Federation state (no-op when federation is unused).
        self.service_name: str | None = service_name
        # Voyager cluster color (specs/022) — opt-in visualization metadata.
        # Consumed only via ComposedErManager._member_styling (each member's
        # entities/DTOs cluster by service_name); a standalone ErManager never
        # reads it, so single-manager diagrams are byte-identical. No value
        # validation: passed through to graphviz as-is (#RRGGBB recommended).
        self._voyager_color: str | None = color
        # When True, this member advertises the endpoints of services it itself
        # has mounted in its ER-introspection payload (enables transitive
        # discovery). Defaults to False: internal URLs are suppressed (they leak
        # network topology); the mounter resolves such services from its own
        # services= map instead.
        self._expose_mounted_endpoints: bool = expose_mounted_endpoints
        # Federation-public DTOs owned by this member (γ-path composition source,
        # specs/016). Explicit list (symmetric to entities=) — avoids scanning the
        # global _subset_registry, which would leak other members' DTOs in a
        # multi-app process (demo catalog+reviews+users, or co-located tests).
        self._dto_classes: list[type[BaseModel]] = list(dto_classes) if dto_classes else []
        # specs/016 γ-path: member-side DTO batch roots (by_<join_key>_in async
        # fn, join_key) keyed by public DTO name. Populated by
        # add_dto_batch_roots at handler init; served by the /nexusx/dto-batch
        # endpoint. Empty for β-only members.
        self._dto_batch_roots: dict[str, tuple[Any, str]] = {}
        # specs/016 γ-path: mounter-side DTO RemoteLoaders keyed by owner DTO +
        # field name. The owner is required because unrelated DTOs may legally
        # use the same field name for different remote services.
        self._dto_loaders: dict[tuple[type, str], type[DataLoader[Any, Any]]] = {}
        self._mounted_services: dict[str, str] = {}
        self._pending_remote_rels: list[tuple[type, Any]] = []
        self._fed_registry: Any = None
        self._federation_transport: FederationTransport | None = None
        # Bumped whenever the entity/relationship set changes (add_virtual_entities,
        # initialize/federation). GraphQL views keyed on it to refresh lazily.
        self._version: int = 0
        # entity -> {rel_name -> RelationshipInfo}. Keys may be SQLModel
        # classes (registered via __init__) OR plain BaseModel classes
        # (registered via add_virtual_entities). The dict shape is uniform;
        # downstream code is source-type-agnostic.
        self._registry: dict[type, dict[str, RelationshipInfo]] = {}
        # Cache of instantiated loaders.
        # Default mode: {loader_cls: instance}
        # Split mode: {loader_cls: {type_key: instance}}
        self._loader_instances: dict[Any, Any] = {}
        # Frozen flag: set True on first create_resolver(). After that,
        # add_virtual_entities() raises RuntimeError — the registry and
        # loader wiring cannot be safely mutated once a Resolver exists.
        self._frozen: bool = False

        all_entities = set(resolved_entities)
        for entity in resolved_entities:
            rels = _inspect_relationships(entity, all_entities, session_factory)
            self._registry[entity] = {r.name: r for r in rels}

        # Register custom relationships from __relationships__
        for entity in resolved_entities:
            custom_rels = get_custom_relationships(entity)
            entity_rels = self._registry.setdefault(entity, {})
            declared_names = set(entity_rels)
            for rel in custom_rels:
                if rel.name in declared_names:
                    raise ValueError(
                        f"Custom relationship '{rel.name}' on {entity.__name__} "
                        f"conflicts with an existing relationship name"
                    )
                declared_names.add(rel.name)
                if isinstance(rel, RemoteRelationship):
                    # Federated relationship: defer wiring to federate().
                    self._pending_remote_rels.append((entity, rel))
                elif isinstance(rel, Relationship):
                    entity_rels[rel.name] = _build_custom_relationship_info(rel)
                else:  # pragma: no cover — only two RelationshipBase kinds exist
                    raise TypeError(f"Unsupported __relationships__ entry {type(rel).__name__}")

        self._validate_pagination()

    def add_virtual_entities(self, entities: list[type[BaseModel]]) -> None:
        """Register plain ``BaseModel`` subclasses as non-SQLModel virtual entities.

        Each entry becomes a first-class member of the ER graph: a valid
        Resolver root, a participant in custom relationships (declared via
        ``__relationships__``), and a virtual node in ER diagrams / Voyager.

        Must be called **before** the first ``create_resolver()`` — the
        registry is frozen at that point and subsequent calls raise
        ``RuntimeError``.

        Args:
            entities: A list of BaseModel subclasses. Each MUST NOT be a
                SQLModel subclass (those go in ``__init__``'s ``entities=``
                or via ``base=``).

        Raises:
            RuntimeError: If called after ``create_resolver()``.
            TypeError: If an entry is not a class, not a BaseModel subclass,
                or is a SQLModel subclass.
            ValueError: If an entry is already registered.
        """
        if self._frozen:
            raise RuntimeError(
                "ErManager registry is frozen after first create_resolver() "
                "call. Call add_virtual_entities() before any "
                "create_resolver()."
            )

        seen_in_this_call: set[type] = set()
        for entity in entities:
            if not isinstance(entity, type):
                raise TypeError(
                    f"add_virtual_entities entries must be classes; got "
                    f"{type(entity).__name__} value {entity!r}."
                )
            if issubclass(entity, SQLModel):
                raise TypeError(
                    f"{entity.__name__} is a SQLModel subclass; SQLModel "
                    f"entities must be passed to ErManager.__init__'s "
                    f"entities= or base=, not add_virtual_entities()."
                )
            if not issubclass(entity, BaseModel):
                raise TypeError(
                    f"{entity.__name__} must be a subclass of "
                    f"pydantic.BaseModel."
                )
            if entity in self._registry or entity in seen_in_this_call:
                raise ValueError(
                    f"{entity.__name__} is already registered."
                )
            seen_in_this_call.add(entity)

            # Wire relationships from __relationships__ (no _inspect_relationships
            # call — virtual entities have no SQLAlchemy mapper to inspect).
            custom_rels = get_custom_relationships(entity)
            entity_rels: dict[str, RelationshipInfo] = {}
            declared_names: set[str] = set()
            for rel in custom_rels:
                if rel.name in declared_names:
                    raise ValueError(
                        f"Custom relationship '{rel.name}' on "
                        f"{entity.__name__} conflicts with another "
                        f"relationship name on the same class."
                    )
                declared_names.add(rel.name)
                if isinstance(rel, RemoteRelationship):
                    self._pending_remote_rels.append((entity, rel))
                elif isinstance(rel, Relationship):
                    entity_rels[rel.name] = _build_custom_relationship_info(rel)
                else:  # pragma: no cover — only two RelationshipBase kinds exist
                    raise TypeError(f"Unsupported __relationships__ entry {type(rel).__name__}")
            self._registry[entity] = entity_rels
        self._version += 1  # entity set changed; invalidate GraphQL views

    @property
    def frozen(self) -> bool:
        """True after the first ``create_resolver()`` call."""
        return self._frozen

    def _validate_pagination(self) -> None:
        """Warn about list relationships that lack order_by (no page_loader).

        Relationships without ``order_by`` fall back to the regular (non-
        paginated) loader at runtime — downstream SDL/introspection/executor
        already treat ``page_loader is None`` per-relationship, so skipping
        is safe. We log a WARNING once at startup so the omission is visible
        without blocking app startup. Custom relationships are skipped — they
        always use the regular loader.
        """
        skipped = []
        for entity_kls, rels in self._registry.items():
            for rel in rels.values():
                if not isinstance(rel, LocalRelationship):
                    continue  # assembly warnings are a local-relationship concern
                if not rel.is_list:
                    continue
                if rel.page_loader is not None:
                    continue
                if rel.direction == "CUSTOM":
                    continue
                skipped.append(f"  {entity_kls.__name__}.{rel.name}")
        if skipped:
            logger.warning(
                "The following list relationships have no order_by — they "
                "will fall back to non-paginated loaders:\n%s\nSet "
                "order_by on the SQLModel Relationship to enable pagination "
                "for these lists.",
                "\n".join(skipped),
            )

    def get_relationships(self, entity: type[BaseModel]) -> dict[str, RelationshipInfo]:
        """Get all registered relationships for an entity.

        Accepts any registered class — SQLModel (registered via ``__init__``)
        or plain BaseModel (registered via ``add_virtual_entities()``).
        Returns ``{}`` for unknown entities.
        """
        return self._registry.get(entity, {})

    def has_entity(self, entity: type) -> bool:
        """Return True if ``entity`` is registered in this ErManager.

        Covers both SQLModel entities (registered via ``__init__``'s
        ``base=`` / ``entities=``) and plain BaseModel virtual entities
        (registered via ``add_virtual_entities()``). Used by the Resolver's
        unified source-resolution fallback to decide whether a plain
        BaseModel root should be treated as its own source.
        """
        return entity in self._registry

    def get_all_entities(self) -> list[type[BaseModel]]:
        """Get all registered entity classes (SQLModel + plain BaseModel)."""
        return list(self._registry.keys())

    def get_all_relationships(self) -> dict[type[SQLModel], dict[str, RelationshipInfo]]:
        """Get the complete relationship registry."""
        return dict(self._registry)

    def get_dto_classes(self) -> list[type[BaseModel]]:
        """All DefineSubset DTO classes this member declared (public + private)."""
        return list(self._dto_classes)

    def get_public_dtos(self) -> list[type[BaseModel]]:
        """Federation-public DTOs owned by this member (γ-path composition source).

        specs/022: auto-discovered from ``_public_dto_registry`` keyed by the
        source entity (``__subset__.kls``) — every entity this ErManager manages
        contributes its public DTOs automatically. Manually-passed
        ``dto_classes`` are merged in (backward compat / override). No need to
        pass ``dto_classes=[ReviewDTO]`` just to make a ``federation_public=True``
        DTO discoverable — the metaclass registers it on the source entity.
        """
        from nexusx.subset import _public_dto_registry

        dtos: list[type[BaseModel]] = []
        seen: set[type] = set()
        # Auto-discover: entities this ErManager manages → their public DTOs
        for entity in self._registry.keys():
            for dto in _public_dto_registry.get(entity, []):
                if dto not in seen:
                    seen.add(dto)
                    dtos.append(dto)
        # Merge manually-passed dto_classes (backward compat / override)
        for d in self._dto_classes:
            if getattr(d, "__federation_public__", False) and d not in seen:
                seen.add(d)
                dtos.append(d)
        return dtos

    @property
    def session_factory(self) -> Callable[..., Any]:
        """The async session factory loaders (and member batch roots) use."""
        return self._session_factory

    @property
    def dto_batch_roots(self) -> dict[str, tuple[Any, str]]:
        """γ-path member batch roots: DTO name → (by_<join_key>_in, join_key)."""
        return self._dto_batch_roots

    def register_dto_batch_roots(
        self, batch_roots: dict[str, tuple[Any, str]]
    ) -> None:
        """Set the member's γ-path DTO batch roots (``add_dto_batch_roots`` does
        the discovery; this is the write side so that function stops touching
        private attributes — issue #160 SIG_11). Replaces any previous set, so
        it is idempotent across repeated calls."""
        self._dto_batch_roots = batch_roots

    def register_dto_loader(
        self,
        owner_dto: type,
        field_name: str,
        loader_cls: type[DataLoader[Any, Any]],
    ) -> None:
        """Register a γ-path DTO RemoteLoader for one DTO field.

        Called by federate() for each member-public-DTO reference it discovers on
        the mounter's own DefineSubset DTOs. Owner-scoped keys prevent two DTOs
        with the same field name from overwriting each other's remote loader.
        """
        self._dto_loaders[(owner_dto, field_name)] = loader_cls

    def get_dto_loader(
        self,
        owner_dto: type | str,
        field_name: str | None = None,
    ) -> type[DataLoader[Any, Any]] | None:
        """Look up a γ DTO RemoteLoader.

        The two-argument form is the precise runtime API. The one-argument
        field-name form (``owner_dto`` given as a ``str``) is deprecated
        (issue #160 SIG_9): it succeeds only when the name is unambiguous
        across all owner DTOs and will be removed in 8.0.
        """
        if field_name is not None:
            # (a str owner_dto here is the deprecated one-arg form; the key
            # simply does not match, exactly as before)
            return self._dto_loaders.get((cast(type, owner_dto), field_name))
        warnings.warn(
            "ErManager.get_dto_loader(<field_name>) is deprecated; pass the owner "
            "DTO class and the field name — get_dto_loader(owner_dto, field_name). "
            "Removal in 8.0.",
            DeprecationWarning,
            stacklevel=2,
        )
        matches = [
            loader_cls
            for (_owner, name), loader_cls in self._dto_loaders.items()
            if name == owner_dto
        ]
        if len(matches) > 1:
            raise ValueError(
                f"Ambiguous DTO loader lookup for field {owner_dto!r}; "
                f"provide the owner DTO class."
            )
        return matches[0] if matches else None

    def get_relationship(
        self, entity: type[SQLModel], name: str
    ) -> RelationshipInfo | None:
        """Get a specific relationship by entity and name."""
        rels = self._registry.get(entity, {})
        return rels.get(name)

    def get_loader(
        self,
        loader_cls: type[DataLoader[Any, Any]],
        type_key: frozenset[str] | None = None,
        force_split: bool = False,
        params_key: tuple[Any, ...] | None = None,
    ) -> DataLoader[Any, Any]:
        """Get or create a DataLoader[Any, Any] instance (cached per request).

        Compatibility API — a **process-scoped** instance cache kept for
        callers that fetch loaders from the registry directly. The request
        paths (``Resolver``, ``QueryExecutor``) no longer use it: they create a
        :class:`nexusx.loader.scope.ResolveScope` per traversal and keep
        instances there, because a loader instance is request-scoped state and a
        shared one merges same-tick batches (issue #164).

        In split mode, creates separate instances per type_key so each
        can have its own _query_meta for column pruning.

        Args:
            force_split: If True, always creates per-type_key instances
                regardless of ``_split_mode``. Used by federation RemoteLoaders
                to isolate ``_remote_selection`` per distinct selection.
            params_key: Optional hashable key for per-params split — different
                page params (limit/order/direction) MUST get separate instances
                so aiodataloader batches don't mix slice specs (one batch holds
                one set of params). When set, forces split.
        """
        use_split = (self._split_mode or force_split) and type_key is not None
        if params_key is not None:
            use_split = True

        if not use_split:
            # Default mode / no type_key / no params: shared instance per loader_cls
            if loader_cls not in self._loader_instances:
                self._loader_instances[loader_cls] = loader_cls()
            return cast(DataLoader[Any, Any], self._loader_instances[loader_cls])

        # Split mode: per-(type_key, params_key) instances
        cache_key: tuple[Any, ...] = (type_key, params_key)
        if loader_cls not in self._loader_instances:
            self._loader_instances[loader_cls] = {}
        inner: dict[tuple[Any, ...], DataLoader[Any, Any]] = self._loader_instances[
            loader_cls
        ]
        if cache_key not in inner:
            inner[cache_key] = loader_cls()
        return inner[cache_key]

    def clear_cache(self) -> None:
        """Clear the compatibility instance cache (see :meth:`get_loader`).

        No production path calls this any more — request paths reset their own
        ``ResolveScope``. Kept for direct callers of the registry instance API.
        """
        self._loader_instances.clear()

    @property
    def split_mode(self) -> bool:
        """Column-pruning policy: one loader instance per ``(class, type_key)``.

        Public spelling of the historical ``_split_mode``; a
        :class:`~nexusx.loader.scope.ResolveScope` reads it at creation
        (``split_by_type=registry.split_mode``).
        """
        return self._split_mode

    def get_loader_by_name(
        self,
        name: str,
        type_key: frozenset[str] | None = None,
    ) -> DataLoader[Any, Any] | None:
        """Get a DataLoader[Any, Any] by relationship name.

        Searches all registered entities for a relationship with the given name.
        Returns the first match, or None if not found.
        Raises ValueError if multiple entities have the same relationship name.

        Used by callers of the registry instance API (compatibility — see
        :meth:`get_loader`); the Resolver resolves names through
        :meth:`find_relationship_by_name` + a ``ResolveScope``.
        Prefer get_loader_for_entity() when the source entity is known.
        """
        found = self.find_relationship_by_name(name)
        if found is None:
            return None
        _, rel_info = found
        loader_cls = plain_loader_of(rel_info)
        if loader_cls is None:
            return None  # coalesced: resolved inside the member's nested fetch
        return self.get_loader(loader_cls, type_key=type_key)

    def find_relationship_by_name(
        self, name: str
    ) -> tuple[type, RelationshipInfo] | None:
        """Locate a relationship by name across all entities: ``(entity, info)``.

        The class-level counterpart of :meth:`get_loader_by_name` — request
        paths use it together with a ``ResolveScope`` instead of the registry
        instance cache. Same-name relationships on several entities raise
        ``ValueError``.
        """
        matches: list[tuple[type, RelationshipInfo]] = []
        for entity_kls, entity_rels in self._registry.items():
            rel_info = entity_rels.get(name)
            if rel_info is not None:
                matches.append((entity_kls, rel_info))

        if not matches:
            return None

        if len(matches) > 1:
            entity_names = [e.__name__ for e, _ in matches]
            raise ValueError(
                f"Ambiguous loader lookup: relationship '{name}' found on "
                f"{entity_names}. Use a DefineSubset DTO or "
                f"get_loader_for_entity() for precision."
            )

        return matches[0]

    def get_loader_for_entity(
        self,
        entity: type[SQLModel],
        rel_name: str,
        type_key: frozenset[str] | None = None,
    ) -> DataLoader[Any, Any] | None:
        """Get a DataLoader[Any, Any] for a specific entity's relationship.

        Returns None if the entity or relationship is not registered.
        """
        entity_rels = self._registry.get(entity)
        if entity_rels is None:
            return None
        rel_info = entity_rels.get(rel_name)
        if rel_info is None:
            return None
        loader_cls = plain_loader_of(rel_info)
        if loader_cls is None:
            return None  # coalesced: no loader by type
        return self.get_loader(loader_cls, type_key=type_key)

    async def initialize(
        self,
        *,
        transport: FederationTransport | None = None,
        extra_types: dict[str, type] | None = None,
    ) -> None:
        """Bring up the ER diagram: run federation for declared remote relationships.

        The services to mount (and their endpoints) are **derived from the
        declarations** — each ``RemoteRelationship`` or DTO ``RemoteRef`` carries
        its service url via ``RemoteService(url=…)``. No ``services`` argument.
        Services without a direct URL may still be discovered transitively;
        otherwise initialization fails before serving.

        Call once at startup (app lifespan), before serving. Bumps ``_version``
        so any GraphQL view built off this ErManager (SDL / ``__schema``)
        refreshes to include the materialized remote types.

        Args:
            transport: Injectable HTTP transport (tests pass ASGITransport/fakes).
            extra_types: Extra type names to recognize when materializing remote
                scalar fields (shared enums / custom scalars). Unregistered names
                fall back to ``Any``.
        """
        # Endpoints and targets come from both β RemoteRelationships and γ DTO
        # RemoteRef fields. A DTO-only mounter must initialize federation without
        # declaring a synthetic ER relationship.
        services_map: dict[str, str] = {}
        for _src, rrel in self._pending_remote_rels:
            target_url = getattr(rrel, "target_url", None)
            if target_url:
                srv = parse_qualified_name(rrel.qualified_name)[0]
                services_map.setdefault(srv, target_url)

        from nexusx.federation.remote_ref import _remote_ref_cardinality

        dto_targets: set[str] = set()
        for dto_cls in self._dto_classes:
            refs = getattr(dto_cls, "__nexusx_remote_field_refs__", None) or {}
            for raw_annotation in refs.values():
                ref, _is_list = _remote_ref_cardinality(raw_annotation)
                if ref is None:
                    continue
                dto_targets.add(ref.qualified_name)
                if ref.url:
                    srv = parse_qualified_name(ref.qualified_name)[0]
                    services_map.setdefault(srv, ref.url)

        if self._pending_remote_rels or dto_targets:
            from nexusx.federation.manager import federate as _federate

            await _federate(
                self,
                services_map,
                transport=transport,
                extra_types=extra_types,
                dto_targets=dto_targets,
            )
        self._version += 1

    @property
    def version(self) -> int:
        """Generation counter for the entity/relationship set.

        Bumped on ``add_virtual_entities`` and ``initialize``/federation. GraphQL
        views (SDL/introspection) read this to refresh lazily; prefer it over
        touching the private ``_version`` from outside the manager.
        """
        return self._version

    async def aclose_federation(self) -> None:
        """Close the federation transport if one was created (call on shutdown).

        Idempotent: once the transport is cleared, subsequent calls are no-ops.
        """
        if self._federation_transport is not None:
            transport = self._federation_transport
            self._federation_transport = None
            await transport.close()

    def create_resolver(self) -> type:
        """Create a Resolver class pre-wired with this ErManager.

        Returns a Resolver **class** (not instance). Instantiate it
        per-request with an optional ``context`` dict::

            # App startup — once
            Resolver = er.create_resolver()

            # Per request
            resolver = Resolver(context={"user_id": current_user.id})
            result = await resolver.resolve(dtos)

        Each instance holds its own DataLoader[Any, Any] cache and contextvar state,
        so concurrent requests are isolated.

        The first call to ``create_resolver()`` **freezes** the registry —
        subsequent ``add_virtual_entities()`` calls raise ``RuntimeError``.
        This keeps loader wiring and relationship registry immutable at
        runtime, so all Resolvers built from this ErManager see a
        consistent entity set.

        Returns:
            A Resolver subclass bound to this ErManager.
        """
        self._frozen = True
        from nexusx.resolver import Resolver as _Resolver

        er_manager = self

        class BoundResolver(_Resolver):
            def __init__(
                self,
                context: dict[str, Any] | None = None,
                loader_instances: dict[type[DataLoader[Any, Any]], DataLoader[Any, Any]]
                | None = None,
            ):
                super().__init__(
                    loader_registry=er_manager,
                    context=context,
                    loader_instances=loader_instances,
                )

        BoundResolver.__name__ = "Resolver"
        BoundResolver.__qualname__ = "Resolver"
        return BoundResolver


@runtime_checkable
class LoaderRegistry(Protocol):
    """``ErManager`` / ``ComposedErManager`` 共同满足的「registry 只读契约」。

    覆盖四类消费方的读取依赖面，逐条列出以便组合体实现不漏：

    - **Resolver**（auto-load）：实体/关系查询、loader 获取、生命周期、``_split_mode``
      /``_fed_registry``
    - **ER 图**（``ErDiagram.from_er_manager``）：``get_all_entities`` /
      ``get_all_relationships`` / ``_fed_registry``
    - **federation introspection**（``serialize_er_introspection`` /
      ``serialize_dto_introspection``）：``service_name`` /
      ``_expose_mounted_endpoints`` / ``get_dto_classes`` / ``get_public_dtos``
    - **GraphQLHandler 缓存**：``version``（SDL/introspection 的 cache key）

    ``ErManager`` 天然满足（其方法/属性是本 Protocol 的超集）；``ComposedErManager``
    按实体委托 + 聚合满足。本 Protocol 原为 ``= ErManager`` 的 internal 别名，此处
    升级为正式 Protocol（无 isinstance 实例化依赖，升级不 breaking）。

    注意：本 Protocol **只含只读查询面**。federation 的 mutating 管理（``federate`` /
    ``initialize`` / ``add_virtual_entities`` / ``aclose_federation`` / 写 ``service_name``）
    按 FR-013 不在组合体上实现，仍只在 ``ErManager`` 上。
    """

    # — 实体/关系查询（按 entity 路由）—
    def has_entity(self, entity: type) -> bool: ...
    def get_relationships(self, entity: type) -> dict[str, Any]: ...
    def get_relationship(self, entity: type, name: str) -> Any | None: ...
    def get_loader_for_entity(
        self, entity: type, rel_name: str, type_key: frozenset[str] | None = None
    ) -> DataLoader[Any, Any] | None: ...

    # — 按 name / 按 class 兜底 —
    def get_loader_by_name(
        self, name: str, type_key: frozenset[str] | None = None
    ) -> DataLoader[Any, Any] | None: ...
    def get_loader(
        self,
        loader_cls: type[DataLoader[Any, Any]],
        *,
        type_key: frozenset[str] | None = None,
        force_split: bool = False,
        params_key: tuple[Any, ...] | None = None,
    ) -> DataLoader[Any, Any]: ...

    # — federation γ（DTO loader；组合体返回中性/聚合）—
    def get_dto_loader(
        self, owner_dto: Any, field_name: str | None = None
    ) -> Any | None: ...

    # — 生命周期 / 缓存 —
    def clear_cache(self) -> None: ...
    def create_resolver(self) -> type: ...

    # — Resolver / ER 图 读取的属性 —
    @property
    def _split_mode(self) -> bool: ...
    @property
    def _fed_registry(self) -> Any: ...

    # — ER 图额外用 —
    def get_all_entities(self) -> list[type]: ...
    def get_all_relationships(self) -> dict[type, dict[str, Any]]: ...

    # — federation introspection / handler 缓存 读取面（specs/019 补全）—
    @property
    def service_name(self) -> str | None: ...
    @property
    def _expose_mounted_endpoints(self) -> bool: ...
    @property
    def version(self) -> int: ...
    def get_dto_classes(self) -> list[type]: ...
    def get_public_dtos(self) -> list[type]: ...

    # — ResolveScope（请求作用域实例表）读取面（issue #164）—
    @property
    def split_mode(self) -> bool: ...
    def find_relationship_by_name(self, name: str) -> Any | None: ...
