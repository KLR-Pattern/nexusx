"""Pagination types for DataLoader-based relationship resolution.

Adapted from pydantic-resolve's graphql.pagination.types module.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, create_model

from nexusx.loader.ordering import normalize_direction


class Pagination(BaseModel):
    """Pagination metadata returned alongside items."""

    has_more: bool = False
    total_count: int | None = None


# ``__typename`` synthetic-field prefix (port of pydantic-resolve #334).
# Pydantic forbids model field names starting with ``_`` (they'd become
# private attributes), so each selected ``__typename`` response key gets an
# internal field name plus a ``serialization_alias`` of that response key;
# dumps must use ``by_alias=True`` to expose the GraphQL key.
TYPENAME_FIELD_PREFIX = "nexusx_typename_"


def typename_field_definitions(
    typename_keys: list[str],
    typename_value: str,
) -> dict[str, tuple[Any, Any]]:
    """Build synthetic fields resolving ``__typename`` selections.

    Each response key (``__typename`` itself, or an alias like ``t``) maps
    to an internal field whose default is the GraphQL type name of the
    selection's object type.
    """
    return {
        f"{TYPENAME_FIELD_PREFIX}{index}": (
            str,
            Field(default=typename_value, serialization_alias=response_key),
        )
        for index, response_key in enumerate(typename_keys)
    }


# ──────────────────────────────────────────────────────────
# Pagination capability descriptors (specs/014 / 020)
#
# Definitions live here (spec 026 / issue #160 DESIGN_5) so the loader layer
# can type ``page_capability`` without importing federation; the wire module
# ``federation.contract`` re-exports them — the fragment JSON is unchanged
# (constitution §二.2).
# ──────────────────────────────────────────────────────────


class PageOrderDescriptor(BaseModel):
    """One semantic order profile exposed by a member."""

    name: str
    description: str | None = None


class BatchPageCapability(BaseModel):
    """Member-owned pagination protocol and semantic order profiles."""

    protocol: Literal["offset-v1"] = "offset-v1"
    default_order: str
    orders: list[PageOrderDescriptor]


# Deployment-level seatbelt for fetchAll (2026-11 pagination contract,
# relationship-variants plan §11): a fetchAll that would exceed this cap
# raises instead of silently truncating. Override per-call via
# ``PageArgs(max_fetch_all=...)`` (tests / embedding apps).
MAX_FETCH_ALL = 10_000

# Chunk size the mounter-side fetchAll loop uses when draining a federation
# member's paginated root (member keeps serving windows; wire unchanged).
REMOTE_FETCH_ALL_CHUNK = 100


@dataclass(frozen=True)
class PageArgs:
    """Pagination parameters for a paginated DataLoader batch.

    2026-11 contract: **volume intent is mandatory** — provide ``limit`` or
    ``fetch_all``, at least one; there is no default page size. ``fetch_all``
    overrides ``limit``/``offset`` (literal wins: fetch everything).
    """

    limit: int | None = None
    offset: int = 0
    max_page_size: int = 100
    fetch_all: bool = False
    max_fetch_all: int = MAX_FETCH_ALL

    def __post_init__(self) -> None:
        """Validate pagination arguments early."""
        if self.limit is not None and self.limit < 0:
            raise ValueError("limit must be greater than or equal to 0")
        if self.offset < 0:
            raise ValueError("offset must be greater than or equal to 0")
        if self.max_page_size <= 0:
            raise ValueError("max_page_size must be greater than 0")
        if self.max_fetch_all <= 0:
            raise ValueError("max_fetch_all must be greater than 0")
        if not self.fetch_all and self.limit is None:
            raise ValueError(
                "pagination intent is required: provide `limit` (window "
                "size) or `fetchAll: true` — there is no default page size"
            )

    @property
    def effective_limit(self) -> int | None:
        """Resolve the effective page size. ``None`` = unbounded (fetch_all)."""
        if self.fetch_all or self.limit is None:
            return None
        return min(self.limit, self.max_page_size)


@dataclass(frozen=True)
class PageLoadCommand:
    """Key sent to a paginated DataLoader.

    The loader's batch_load_fn receives a list of these commands.
    All commands in a single batch share the same PageArgs / order / direction
    (guaranteed by GraphQL query structure). ``order``/``direction`` are set
    only for relationships with a ``page_capability`` (specs/015 local order).
    """

    fk_value: Any
    page_args: PageArgs
    order: str | None = None
    direction: Literal["asc", "desc"] | None = None

    def __post_init__(self) -> None:
        normalized = normalize_direction(self.direction)
        object.__setattr__(self, "direction", normalized)


@dataclass(frozen=True)
class Paged:
    """Page params for an ER-relationship DTO field — declarative default
    (``Annotated[list[Target], Paged(...)]`` on the field) AND the merged
    result (Paged default + caller context override).

    All four params map 1:1 to ``PageLoadCommand`` → PO2M (limit/offset via
    PageArgs → ROW_NUMBER BETWEEN; order → ``page_orders_resolved[order]``;
    direction → ``_apply_direction``). ``order=None`` falls back to the source
    entity's ``__pagination_orders__`` default_order; ``direction=None`` to
    the order profile's default direction.

    ``params_key()`` gives a hashable cache key for per-params split
    (different merged params → different loader instance → different batch).
    """

    limit: int | None = None
    offset: int = 0
    order: str | None = None
    direction: str | None = None
    fetch_all: bool = False

    def params_key(self) -> tuple[Any, ...]:
        return (self.limit, self.offset, self.order, self.direction, self.fetch_all)

    def clamp(self, max_page_size: int | None) -> Paged:
        """Cap ``limit`` at ``max_page_size`` (mindmap #14 ⑤, defect 5).

        THE single clamping implementation — β/γ senders call it before the
        wire so the bound holds on every path (it used to exist only on the
        local PageArgs path, letting federation limits through unclamped).
        ``limit=None`` stays ``None``; ``max_page_size=None`` means no declared
        bound; ``fetch_all`` is never clamped here — its seatbelt is
        ``max_fetch_all``, enforced where the data lands (loader / loop).
        """
        if self.fetch_all or max_page_size is None or self.limit is None:
            return self
        if self.limit <= max_page_size:
            return self
        return Paged(
            limit=max_page_size,
            offset=self.offset,
            order=self.order,
            direction=self.direction,
            fetch_all=self.fetch_all,
        )


@dataclass(frozen=True)
class _PagedOverride:
    """Caller pagination values where ``None`` means the arg was omitted."""

    limit: int | None = None
    offset: int | None = None
    order: str | None = None
    direction: str | None = None
    fetch_all: bool = False

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> _PagedOverride | None:
        """Build from a raw args/context dict (specs/021 P1-8).

        Shared by the two caller-parameter readers (entity-first gql
        ``field_sel.arguments`` and γ Resolver ``context``). Omitted keys stay
        ``None`` so callers can distinguish "not provided" from explicit zero
        values (e.g. ``offset=0``); enum values are unwrapped (``.value``).
        Non-wire values (anything that isn't int/str/None — e.g. graphql's
        ``Undefined`` for unresolved query variables) are treated as omitted,
        so a stray value can never reach ``PageArgs`` and crash the query.
        Returns None when nothing is set (→ no override).
        """

        def _clean(v: Any) -> Any:
            if isinstance(v, bool):
                return None
            if v is None or isinstance(v, (int, str)):
                return v
            return None

        order = raw.get("order")
        direction = raw.get("direction")
        limit = raw.get("limit")
        offset = raw.get("offset")
        fetch_all = raw.get("fetchAll")
        if fetch_all is None:
            fetch_all = raw.get("fetch_all")
        fetch_all = bool(fetch_all) if fetch_all is not None else False
        if order is not None and hasattr(order, "value"):
            order = order.value
        if direction is not None and hasattr(direction, "value"):
            direction = direction.value
        limit, offset, order, direction = (
            _clean(limit), _clean(offset), _clean(order), _clean(direction),
        )
        if (
            limit is None and offset is None and order is None and direction is None
            and not fetch_all
        ):
            return None
        return cls(
            limit=limit, offset=offset, order=order, direction=direction,
            fetch_all=fetch_all,
        )


def _build_pagination_model(
    pagination_selection: set[str],
    typename_keys: list[str] | None = None,
    typename_value: str = "Pagination",
) -> type[BaseModel]:
    """Create a Pagination model containing only the selected fields."""
    fields: dict[str, Any] = {}
    if "has_more" in pagination_selection:
        fields["has_more"] = (bool, False)
    if "total_count" in pagination_selection:
        fields["total_count"] = (int | None, None)
    fields.update(
        typename_field_definitions(typename_keys or [], typename_value)
    )

    if not fields:
        return Pagination

    return cast(type[BaseModel], create_model("Pagination", **fields))


def create_result_type(
    item_type: type,
    pagination_selection: set[str] | None = None,
    typename_keys: list[str] | None = None,
    result_type_name: str | None = None,
    pagination_typename_keys: list[str] | None = None,
) -> type[BaseModel]:
    """Create a Result type parameterized by item_type.

    Produces a model with:
        items: list[item_type]
        pagination: Pagination (if pagination_selection provided)

    Args:
        item_type: The model type for list items.
        pagination_selection: Set of selected pagination field names
            (e.g. {'has_more', 'total_count'}).  When provided, the
            generated Pagination model only contains the requested fields.
            When None, the Result model only contains items (no pagination).
        typename_keys: Response keys of ``__typename`` selections on the
            Result object itself; the synthetic fields default to
            ``result_type_name`` (pydantic-resolve #334 port).
        result_type_name: GraphQL type name reported by those selections
            (e.g. ``{Target}Result``); defaults to the generated model name.
        pagination_typename_keys: Response keys of ``__typename`` selections
            on the nested Pagination object (value: ``"Pagination"``).
    """
    model_name = f"{getattr(item_type, '__name__', 'Item')}Result"

    fields: dict[str, Any] = {
        "items": (cast(Any, list)[item_type], Field(default_factory=list)),
    }
    fields.update(
        typename_field_definitions(
            typename_keys or [], result_type_name or model_name
        )
    )

    if pagination_selection is not None or pagination_typename_keys:
        pag_model = _build_pagination_model(
            pagination_selection or set(),
            pagination_typename_keys or [],
            "Pagination",
        )
        fields["pagination"] = (pag_model, Field(default_factory=pag_model))

    # NOTE: ``from_attributes`` must go through ``__config__`` — spreading it
    # via ``**config`` would register it as a *field* named "from_attributes"
    # with annotation ``True`` (pydantic then fails to build its schema).
    # specs/021: the branch became reachable once build_model started emitting
    # nested models with from_attributes=True (entity-first's old builder never
    # set it, which hid this bug). Only set the config when the item type
    # carries it — absence keeps the pre-existing behavior (and the
    # ``test_no_from_attributes`` contract).
    if getattr(item_type, "model_config", {}).get("from_attributes"):
        return cast(
            type[BaseModel],
            create_model(model_name, __config__=ConfigDict(from_attributes=True), **fields),
        )

    return cast(type[BaseModel], create_model(model_name, **fields))


@dataclass
class PaginatedPackage:
    """Runtime paginated result (relationship-level).

    Explicitly marks "this value is a paginated result" so consumers branch on
    ``isinstance(value, PaginatedPackage)`` instead of sniffing the dict shape
    (the old shape-sniff checked for an ``"items"`` key, misclassifying any
    ordinary relationship that happens to be named ``items``). Producers return
    this type; the ``items``/``pagination`` dict convention is gone.
    """

    items: list[Any] = field(default_factory=list)
    pagination: Pagination = field(default_factory=Pagination)


@dataclass(kw_only=True)
class KeyedPaginatedPackage(PaginatedPackage):
    """Per-key package of a pagination root (``page_by_<key>_in``).

    Was a bare dict ``{<fk_field>: value, items, pagination}`` where
    ``<fk_field>`` is a dynamic key name (the batch_key, e.g. ``"user_id"``).
    Typed form carries ``fk_field``/``fk_value`` explicitly; serialization
    reconstructs ``{fk_field: fk_value, items, pagination}``.
    """

    fk_field: str
    fk_value: Any = None

    def __post_init__(self) -> None:
        if not self.fk_field:
            raise ValueError("KeyedPaginatedPackage requires a non-empty fk_field")
