"""Resolver — model-driven traversal for Core API use case response building.

Traverses Pydantic/DefineSubset model trees, executing resolve_* methods
to load related data and post_* methods to compute derived fields.
Supports cross-layer data flow via ExposeAs, SendTo, and Collector.

A reserved ``post_default_handler(self)`` method may be defined to run
finalization logic after all ``post_*`` methods at the same node complete.
Unlike ``post_*``, it is not auto-assigned to a field — the body must set
fields manually (and may set several). It accepts the same parameter
injection as ``post_*`` (context / parent / ancestor_context / Loader /
Collector) and may be ``async``.

Uses the same ErManager as GraphQL mode for DataLoader access.
Not intended for direct construction — use ``ErManager.create_resolver()``.

Usage:
    from sqlmodel import SQLModel
    from nexusx import DefineSubset, ErManager, Loader

    class PostSummary(DefineSubset):
        __subset__ = (Post, ('id', 'title', 'author_id'))
        author: UserSummary | None = None

        def resolve_author(self, loader=Loader('author')):
            return loader.load(self.author_id)

    er = ErManager(base=SQLModel, session_factory=session_factory)
    ResolverCls = er.create_resolver()
    result = await ResolverCls().resolve([
        PostSummary.model_validate(p) for p in posts
    ])
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar, get_args

from aiodataloader import DataLoader
from pydantic import BaseModel
from pydantic.errors import PydanticUserError
from sqlmodel import SQLModel

from nexusx import annotation_utils
from nexusx.context import (
    AutoLoadInfo,
    ICollector,
    scan_expose_fields,
    scan_send_to_fields,
)
from nexusx.loader.pagination import PageArgs, Paged, PageLoadCommand, PaginatedPackage
from nexusx.loader.registry import (
    CustomRelationship,
    LocalRelationship,
    RemoteCoalescedRelationship,
    RemotePagedRelationship,
    RemotePlainRelationship,
)
from nexusx.loader.scope import ResolveScope
from nexusx.query_parser import FieldSelection

T = TypeVar("T", bound=BaseModel | list[BaseModel] | tuple[BaseModel, ...])


# Module-level sentinel for caches that need to distinguish "not yet
# computed" from "computed to None / empty list". A regular None or [] value
# is a valid cached result; only the sentinel means "absent".
_MISSING: Any = object()

# Shared empty-dict sentinel for _LevelNode.collector_snapshot default.
# Treated as read-only — Phase B-1 replaces it with a fresh dict when a node
# actually has Collectors to merge, never mutates in place.
_EMPTY_SNAPSHOT: dict[str, ICollector] = {}


# ──────────────────────────────────────────────────────────
# BFS work item
# ──────────────────────────────────────────────────────────

class _WorkItem:
    """A node to be processed at a BFS level, with its context snapshot."""

    __slots__ = ("node", "parent", "ancestor_context", "collector_snapshot")

    def __init__(
        self,
        node: Any,
        parent: Any,
        ancestor_context: dict[str, Any],
        collector_snapshot: dict[str, ICollector],
    ) -> None:
        self.node = node
        self.parent = parent
        self.ancestor_context = ancestor_context
        self.collector_snapshot = collector_snapshot


@dataclass
class _EntityFieldJob:
    """A single entity-field's load task within one BFS level (entity-first gql).

    Relocated verbatim from ``QueryExecutor._FieldJob`` (specs/018 US3 / T016).
    Used by ``_bfs_dispatch_entity_fields`` — the entity-first gql path's
    relationship resolver now living in the Resolver.
    """

    parents: list
    parent_entity: type[SQLModel]
    rel_info: Any  # RelationshipInfo
    child_sel: FieldSelection
    paged: Any = None  # Paged | None — effective pagination params (specs/019 paged_provider)


def _make_page_load_commands(
    rel_info: Any, keys: list[Any], paged: Any | None,
) -> list[PageLoadCommand]:
    """Build PageLoadCommand list for a paginated field (specs/021 path-merge).

    Shared between entity-first ``_load_entity_field_paginated`` and UseCase
    ``_batch_auto_load`` — the PageArgs + PageLoadCommand construction was
    near-identical (duplicated verbatim). ``rel_info`` provides the
    page-size bound; ``paged`` carries limit/offset/order/direction/fetch_all.

    2026-11 contract: volume intent is mandatory — a paginated field reached
    here without ``limit`` and without ``fetch_all`` fails fast with field
    context (there is no default page size to fall back to).
    """

    if paged is None or (paged.limit is None and not paged.fetch_all):
        raise ValueError(
            f"Field {rel_info.name!r}: pagination intent is required — provide "
            "`limit` (window size) or `fetchAll: true`; there is no default "
            "page size"
        )
    page_args = PageArgs(
        limit=paged.limit,
        offset=paged.offset,
        max_page_size=rel_info.max_page_size,
        fetch_all=paged.fetch_all,
    )
    order = paged.order
    direction = paged.direction
    return [
        PageLoadCommand(fk_value=k, page_args=page_args, order=order, direction=direction)
        for k in keys
    ]


def _has_volume_intent(paged: Any) -> bool:
    """A declared ``Paged`` carrying ``limit`` or ``fetchAll`` — there is no
    default page size (2026-11 contract)."""
    return paged is not None and (paged.limit is not None or bool(paged.fetch_all))


def _pagination_intent_required(rel_name: str) -> ValueError:
    """Mounter-side rejection of a paginated remote field without volume intent.

    One wording for both places a Core API DTO field meets a paginated remote
    relationship: at the top of a traversal (``_batch_auto_load``) and nested
    inside a sub-tree (``_wrap_paginated_nested_selection``) — so the two
    cannot drift (#165 / #170 §2).
    """
    return ValueError(
        f"Field {rel_name!r}: pagination intent is required on a "
        "paginated remote relationship — annotate the DTO field with "
        "`Annotated[list[...], Paged(limit=...)]` or "
        "`Paged(fetch_all=True)`; there is no default page size"
    )


async def _dispatch_beta_remote(
    scope: ResolveScope, registry: Any, rel_info: Any, parents: list, selection: Any,
    *, paged: bool = False, page_params: Any = None,
) -> list:
    """Fetch a β entity federation sub-tree (specs/021 path-merge helper).

    Shared between entity-first ``_load_entity_field_batch`` (REMOTE_PAGED /
    REMOTE_PLAIN), ``_load_entity_field_paginated`` (REMOTE_PAGED under
    the paged path) and UseCase ``_batch_auto_load``. ``paged=True`` routes
    to the member's ``page_by_<key>_in`` root; ``paged=False`` to
    ``by_<key>_in``. ``page_params`` (merged Paged) and the selection are
    attached to the loader instance by ``scope`` when it creates it (specs/021
    GAP A); the instance identity includes both (issue #164).
    """
    from nexusx.federation.remote_loader import fetch_remote_subtree
    return await fetch_remote_subtree(
        scope=scope, rel_info=rel_info, parents=parents,
        selection=selection, paged=paged, page_params=page_params,
    )


# ──────────────────────────────────────────────────────────
# Loader / LoaderDep — declares a DataLoader dependency in resolve_*
# ──────────────────────────────────────────────────────────

#: An async batch-loading function: ``fn(keys) -> [value | None, ...]``.
AsyncBatchLoadFn = Callable[[list[Any]], Awaitable[list[Any]]]

#: Everything :func:`Loader` accepts as a dependency declaration.
#: - a ``DataLoader`` subclass (instantiated per Resolver)
#: - an async batch function (wrapped in ``DataLoader(batch_load_fn=...)``)
#: - a relationship name resolved through the registry (``Loader("author")``)
LoaderTarget = type[DataLoader[Any, Any]] | AsyncBatchLoadFn | str


class LoaderDep:
    """Dependency marker returned by :func:`Loader`.

    Declared as the default value of a ``resolve_*`` / ``post_*`` parameter;
    the ``Resolver`` sees the marker, resolves it to a ``DataLoader`` instance
    for the current request, and injects that instance.

    ``Depends`` is kept as an alias of this class (its historical name).
    """

    __slots__ = ("dependency",)

    def __init__(self, dependency: LoaderTarget | None = None) -> None:
        self.dependency: LoaderTarget | None = dependency


#: Backwards-compatible alias — the class was called ``Depends`` before 7.1.2.
Depends = LoaderDep


def Loader(dependency: LoaderTarget | None = None, /) -> LoaderDep:
    """Declare a DataLoader dependency for resolve_* method parameters.

    Args:
        dependency: One of:
            - a relationship name (``str``): resolved through the registry —
              DTO (γ) loaders first, then the source entity's relationships,
              then the global relationship-name index.
            - DataLoader subclass: instantiated and cached per Resolver
            - async callable: wrapped in DataLoader(batch_load_fn=...)
            - ``None``: no DataLoader is injected (the parameter receives
              ``None``; useful when the method only conditionally loads).

    Returns:
        A :class:`LoaderDep` marker the Resolver recognises.

    Usage::

        # By relationship name
        def resolve_author(self, loader=Loader("author")):
            return loader.load(self.author_id)

        # By DataLoader class
        def resolve_owner(self, loader=Loader(UserLoader)):
            return loader.load(self.owner_id)

        # By async batch function
        async def load_users(keys):
            ...
        def resolve_owner(self, loader=Loader(load_users)):
            return loader.load(self.owner_id)
    """
    return LoaderDep(dependency=dependency)


# ──────────────────────────────────────────────────────────
# Class metadata cache — avoids repeated dir()/inspect.signature()
# ──────────────────────────────────────────────────────────

@dataclass
class _MethodParamInfo:
    """Pre-computed parameter information for a resolve_* or post_* method."""
    has_context: bool = False
    has_parent: bool = False
    has_ancestor_context: bool = False
    loader_deps: list[tuple[str, Depends]] = field(default_factory=list)
    collector_deps: list[tuple[str, ICollector]] = field(default_factory=list)


@dataclass
class _ClassMeta:
    """Pre-computed metadata for a Pydantic model class.

    Populated once per class type, reused across all instances.
    """
    # (field_name, attr_name) for resolve_* methods
    resolve_methods: list[tuple[str, str]] = field(default_factory=list)
    # (field_name, attr_name) for post_* methods
    post_methods: list[tuple[str, str]] = field(default_factory=list)
    # attr_name -> pre-parsed parameter info
    resolve_params: dict[str, _MethodParamInfo] = field(default_factory=dict)
    post_params: dict[str, _MethodParamInfo] = field(default_factory=dict)
    # Special post_default_handler method, if present: (attr_name, param_info).
    # Runs after all post_* methods; return value is ignored.
    post_default_handler: tuple[str, _MethodParamInfo] | None = None
    # Collector prototypes declared via Collector(...) defaults on post_* /
    # post_default_handler params: alias -> the original default instance.
    # We deepcopy this prototype per node at Phase B-1 so any ICollector
    # implementation / Collector subclass keeps its __init__-set config
    # (key_fn, n, dict-valued aggregator, ...) instead of being silently
    # downgraded to a base Collector. (pydantic-resolve #293 equivalent.)
    collector_instances: dict[str, ICollector] = field(default_factory=dict)
    # Cached scans of ExposeAs / SendTo annotations on this class. Hoisted
    # out of the per-node hot path; lookup once per class, not per instance.
    expose_map: dict[str, str] = field(default_factory=dict)
    send_to_map: dict[str, tuple[str, ...]] = field(default_factory=dict)


# Level-node layout used across Phase A and Phase B.
# Stored as a plain tuple rather than a dataclass: at 1k+ nodes per level,
# dataclass construction is ~2.4x slower than tuple construction, which
# dominated L2 Large resolver-only timings. Named access is preserved via
# loop unpacking at consumer sites: ``for item, meta, ctx, snap in level:``.
#
# Indices:
#   0: item            — _WorkItem(node, parent, ancestor_context, collector_snapshot)
#   1: meta            — _ClassMeta for type(item.node)
#   2: new_ancestor_context — context this node's descendants will inherit
#   3: collector_snapshot   — per-node collector dict, or _EMPTY_SNAPSHOT
_LevelNode = tuple[
    _WorkItem, _ClassMeta, dict[str, Any], dict[str, ICollector],
]


def _analyze_method_params(
    method: Callable, *, include_collectors: bool = False,
) -> _MethodParamInfo:
    """Analyze a method's signature and extract parameter metadata."""
    sig = inspect.signature(method)
    info = _MethodParamInfo()

    for param_name, param in sig.parameters.items():
        if param_name == "self":
            continue
        if param_name == "context":
            info.has_context = True
            continue
        if param_name == "parent":
            info.has_parent = True
            continue
        if param_name == "ancestor_context":
            info.has_ancestor_context = True
            continue

        if param.default is not inspect.Parameter.empty:
            if isinstance(param.default, Depends):
                info.loader_deps.append((param_name, param.default))
            elif include_collectors and isinstance(param.default, ICollector):
                info.collector_deps.append((param_name, param.default))

    return info


RESOLVE_PREFIX = "resolve_"
POST_PREFIX = "post_"
# Reserved method name (not a field-bound post_*): runs after all post_*
# methods at the same node, does not auto-assign — body sets fields manually.
POST_DEFAULT_HANDLER = "post_default_handler"


def _build_class_meta(kls: type) -> _ClassMeta:
    """Build metadata for a class by scanning its methods once."""
    meta = _ClassMeta()

    for attr_name in dir(kls):
        # Reserved name — must be checked BEFORE the post_* prefix branch,
        # otherwise it would be treated as `post_default_handler` → field
        # `default_handler` and auto-assigned.
        if attr_name == POST_DEFAULT_HANDLER:
            attr = getattr(kls, attr_name, None)
            if attr is not None and callable(attr):
                # Detect semantic trap: when the user also declares a field
                # named ``default_handler``, the ``post_<field>`` naming
                # convention implies this method should populate that field.
                # But ``post_default_handler`` is reserved as a finalizer
                # (no auto-binding). Rather than silently discard the return
                # value while the field sits at its default, fail loud so
                # the user picks a clear path:
                #   - rename the method (e.g. ``post_finalize``) and call it
                #     from the field it should populate, OR
                #   - drop the field if it was only meant to receive the
                #     method's return value.
                model_fields = getattr(kls, "model_fields", None)
                if isinstance(model_fields, dict) and "default_handler" in model_fields:
                    raise ValueError(
                        f"Conflict on {kls.__name__}: method "
                        f"`post_default_handler` is a reserved finalizer "
                        f"(runs after all post_*, no field auto-binding), "
                        f"but the class also declares a field "
                        f"`default_handler`. The `post_<field>` naming "
                        f"convention suggests the method should populate "
                        f"the field, which it does not. Either rename the "
                        f"method (e.g. `post_finalize`) and assign the "
                        f"field manually in the body, or remove the "
                        f"`default_handler` field."
                    )
                param_info = _analyze_method_params(attr, include_collectors=True)
                meta.post_default_handler = (attr_name, param_info)
                for _pname, collector in param_info.collector_deps:
                    if collector.alias not in meta.collector_instances:
                        meta.collector_instances[collector.alias] = collector
            continue

        if attr_name.startswith(RESOLVE_PREFIX):
            field_name = attr_name[len(RESOLVE_PREFIX):]
            # Verify it's actually callable (not just an attribute)
            attr = getattr(kls, attr_name, None)
            if attr is not None and callable(attr):
                meta.resolve_methods.append((field_name, attr_name))
                meta.resolve_params[attr_name] = _analyze_method_params(attr)

        elif attr_name.startswith(POST_PREFIX):
            field_name = attr_name[len(POST_PREFIX):]
            attr = getattr(kls, attr_name, None)
            if attr is not None and callable(attr):
                meta.post_methods.append((field_name, attr_name))
                param_info = _analyze_method_params(attr, include_collectors=True)
                meta.post_params[attr_name] = param_info
                # Record collector aliases for _prepare_collectors
                for _pname, collector in param_info.collector_deps:
                    if collector.alias not in meta.collector_instances:
                        meta.collector_instances[collector.alias] = collector

    return meta


# Module-level class metadata cache. Uses WeakKeyDictionary so entries are
# released when the class itself is garbage-collected (e.g. dynamically
# created DefineSubset classes in tests).
_class_meta_cache: weakref.WeakKeyDictionary[type, _ClassMeta] = weakref.WeakKeyDictionary()


# Registry-scoped caches (issue #160 BUG_2).
#
# ``_compute_should_traverse`` and ``Resolver._get_traversable_fields`` both
# consult the registry's relationship table (materialized remote types and
# ``__relationships__`` rels live only there), so their results are a property
# of (class, registry) — never of the class alone. Two ErManagers in one
# process (ComposedErManager, multi-app, federation tests) share DTO classes;
# a class-keyed cache let the FIRST registry's answer poison the second. Each
# registry gets its own bucket, held weakly so it dies with the registry;
# ``registry=None`` shares one bucket.
class _NoRegistry:
    """Weak-referenceable sentinel so ``registry=None`` shares one cache bucket (#168 B4)."""


_registry_caches: weakref.WeakKeyDictionary[Any, dict[str, dict[Any, Any]]] = (
    weakref.WeakKeyDictionary()
)
_NO_REGISTRY: Any = _NoRegistry()


def _registry_cache(registry: Any, name: str) -> dict[Any, Any] | None:
    """Per-(registry, name) dict cache; None when the registry cannot be a weak key."""
    bucket = registry if registry is not None else _NO_REGISTRY
    try:
        caches = _registry_caches.get(bucket)
        if caches is None:
            caches = {}
            _registry_caches[bucket] = caches
    except TypeError:  # unhashable / not weak-referenceable: skip caching
        return None
    return caches.setdefault(name, {})


def _iter_flattened_list_items(value: Any) -> Any:
    """Yield leaf items of a (possibly nested) list, depth-first, L-to-R.

    Port of pydantic-resolve ``iter_flattened_list_items`` (#331). ``list``
    is the recursive transparent container (aligned with the static
    annotation shelling); a tuple passed at the TOP level keeps the
    historical one-level behavior (its items are visited, but tuples
    nested inside a list are yielded as-is). A list already on the current
    path is skipped so self-referencing lists terminate, while the same
    list object may still appear in separate branches. Iterative — deep
    nesting cannot hit ``RecursionError``.
    """
    if not isinstance(value, (list, tuple)):
        yield value
        return

    active = {id(value)} if isinstance(value, list) else set()
    frames = [(id(value), iter(value))]
    while frames:
        seq_id, it = frames[-1]
        for item in it:
            if isinstance(item, list):
                if id(item) in active:
                    continue
                active.add(id(item))
                frames.append((id(item), iter(item)))
                break
            yield item
        else:
            frames.pop()
            active.discard(seq_id)


def _clear_resolver_caches() -> None:
    """Clear all resolver-level caches. For testing only."""
    _class_meta_cache.clear()
    _registry_caches.clear()
    Resolver._dto_cls_cache.clear()
    Resolver._dto_fields_cache.clear()


def _get_class_meta(kls: type) -> _ClassMeta:
    """Get or compute class metadata (cached globally)."""
    cached = _class_meta_cache.get(kls)
    if cached is not None:
        return cached
    meta = _build_class_meta(kls)
    # Hoist per-class annotation scans onto meta so the per-node hot path
    # in _init_level_nodes / _collect_send_to_for_node doesn't re-walk
    # model_fields for every instance.
    meta.expose_map = scan_expose_fields(kls)
    meta.send_to_map = scan_send_to_fields(kls)
    _class_meta_cache[kls] = meta
    return meta


def _compute_should_traverse(kls: type, registry: Any = None) -> bool:
    """Determine if a class or any of its BaseModel descendants needs traversal.

    A class needs traversal if it has resolve/post methods, ExposeAs/SendTo
    annotations, Collector parameters, or any descendant that does.
    Handles self-referencing types by using a sentinel value.

    When ``registry`` (an ErManager) is provided, ALSO checks ErManager-
    registered relationships — so materialized remote types (which have rels
    in the ErManager but not as model_fields) are recognized as traversable.
    The result is therefore a property of (class, registry) and is cached
    per registry in ``_registry_caches`` — never on the class alone.
    """
    meta = _get_class_meta(kls)

    cache: dict[type, bool] | None = _registry_cache(registry, "should_traverse")
    if cache is not None and kls in cache:
        return cache[kls]
    if cache is not None:
        # Sentinel: mark as True to handle cycles (self-referencing types).
        cache[kls] = True

    # Check own configuration
    if (meta.resolve_methods or meta.post_methods or meta.collector_instances
            or meta.post_default_handler is not None
            or meta.expose_map or meta.send_to_map):
        return True

    # Check descendants
    for field_info in kls.model_fields.values():
        child_cls = Resolver._do_extract_dto_cls(field_info.annotation)
        if child_cls is not None and _compute_should_traverse(child_cls, registry):
            return True

    # Check ErManager-registered relationships (materialized remote types).
    if registry is not None and hasattr(registry, 'has_entity') and registry.has_entity(kls):
        if hasattr(registry, 'get_relationships') and registry.get_relationships(kls):
            return True

    if cache is not None:
        cache[kls] = False
    return False


# ──────────────────────────────────────────────────────────
# Resolver implementation
# ──────────────────────────────────────────────────────────

class Resolver:
    """Model-driven resolver for building use case responses.

    Traverses a tree of Pydantic models (typically DefineSubset DTOs),
    executing resolve_* methods to load related data via DataLoaders
    and post_* methods to compute derived fields.

    Supports cross-layer data flow:
    - ExposeAs: parent fields exposed to descendants via ancestor_context
    - SendTo + Collector: descendant fields aggregated to ancestors
    - Implicit auto-loading: fields matching ORM relationships are loaded automatically

    Args:
        loader_registry: ErManager providing DataLoader instances.
            If None, resolve_* methods must use their own loaders.
        context: Optional context dict accessible via `context` parameter.
        loader_instances: Optional dict of pre-created DataLoader instances,
            keyed by class. When a ``resolve_*`` method declares
            ``loader=Loader(Cls)`` and ``Cls`` is a key in this dict, the
            supplied instance is used instead of a Resolver-created fresh
            instance. Supplied instances are stored by reference and are NOT
            cleared between ``resolve()`` calls — the caller owns the
            lifecycle (per-request isolation requires fresh instances per
            request). Does not affect auto-loaded relationship fields: the
            auto-load path uses ErManager exclusively and never consults
            this dict.
    """

    # Class-level caches shared across Resolver instances. Both depend only
    # on type identity (annotation objects / model classes), not on the
    # per-instance registry or context, so sharing is safe and avoids
    # re-computing on every Resolver() construction. (Registry-dependent
    # results — should_traverse / traversable fields — live in the
    # registry-scoped ``_registry_caches`` instead; issue #160 BUG_2.)
    #
    # Sentinel ``_MISSING`` distinguishes "not yet computed" from cached
    # None / empty-list results (issue #77 B4).
    _dto_cls_cache: dict[Any, Any] = {}

    def __init__(
        self,
        loader_registry: Any = None,
        context: dict[str, Any] | None = None,
        loader_instances: dict[type[DataLoader], DataLoader] | None = None,
    ):
        self._registry = loader_registry
        # Validate context up-front so misuse fails at construction, not as a
        # confusing AttributeError / KeyError later. None and a non-empty dict
        # are the only valid shapes — empty dict is almost always a bug
        # (pydantic-resolve #291 equivalent).
        if context is not None:
            if not isinstance(context, dict):
                raise TypeError(
                    f'context must be a dict, got {type(context).__name__}.'
                )
            if not context:
                raise ValueError(
                    'context must be a non-empty dict, or None/omitted if no '
                    'context is needed.'
                )
        self._context = context or {}
        # Per-node collector instances keyed by id(node). Safe because every
        # node is held alive by its _LevelNode entry across the levels list
        # for the whole traversal, and Phase B-2 pops entries level-by-level
        # before any node can be GC'd. Do NOT use this map outside the
        # Phase A → Phase B window.
        self._node_collectors: dict[int, dict[str, ICollector]] = {}
        # Request scope — this Resolver's own loader-instance table (issue #164 /
        # 7.1 review A1). A loader instance is per-traversal state (one batch
        # queue, one per-key cache, attached ``_query_meta``), so it lives here,
        # not in the ErManager; ``resolve()`` resets it at the start of each call.
        self._scope = ResolveScope(loader_registry)
        # Loader instance cache for ``Loader(fn)`` (a DataLoader wrapping a plain
        # async function, keyed by the function). Class-based loaders live in
        # the scope.
        self._loader_cache: dict[Any, DataLoader] = {}
        # Caller-supplied loader instances (from ``loader_instances``). Stored
        # by reference, validated at construction, NOT cleared between
        # ``resolve()`` calls — caller owns the lifecycle. Adopted into the
        # scope, so they win over scope-created instances of the same class.
        self._loader_instances: dict[type[DataLoader], DataLoader] = {}
        if loader_instances:
            self._validate_loader_instances(loader_instances)
            self._loader_instances = loader_instances
            self._scope.adopt(loader_instances)
        # Auto-load plan cache: DTO class → auto-load specs (per Resolver,
        # avoids id(registry) reuse issues across ErManager lifetimes)
        self._auto_load_cache: dict[type, list] = {}
        # Reentrancy / concurrent-call guard. Per-call mutable state lives on
        # self (_node_collectors, _loader_cache, levels list), so two overlapping
        # resolve() calls on the same instance would clobber each other and
        # surface as a cryptic KeyError. Detect and raise clearly instead.
        self._in_resolve: bool = False

    @staticmethod
    def _validate_loader_instances(loader_instances: dict[Any, Any]) -> None:
        """Validate every (key, value) pair in ``loader_instances``.

        Each key MUST be a ``DataLoader`` subclass; each value MUST be an
        instance of its key class. Raises ``TypeError`` so misuse fails fast
        at construction — never reaches the traversal loop.
        """
        for cls, instance in loader_instances.items():
            if not isinstance(cls, type) or not issubclass(cls, DataLoader):
                raise TypeError(
                    f"loader_instances key {cls!r} must be a subclass of "
                    f"aiodataloader.DataLoader"
                )
            if not isinstance(instance, cls):
                raise TypeError(
                    f"loader_instances[{cls.__name__}] must be an instance of "
                    f"{cls.__name__}, got {type(instance).__name__}"
                )

    def _resolve_source(self, node_type: type) -> Any:
        """FR-017 unified source-resolution.

        Find the source class for a ``node_type``, then let the caller look
        up its relationships / loaders. Source type (SQLModel vs BaseModel)
        is irrelevant to that goal. Two strategies:

        1. DefineSubset DTO → ``get_subset_source`` returns its source.
        2. Plain BaseModel root registered via ``add_virtual_entities`` →
           fallback: the ``node_type`` itself is in ``_registry`` as its
           own source.

        Returns ``None`` when neither strategy matches AND ``node_type``
        declares no ``__relationships__`` (no auto-load expected, no error).
        Raises ``RuntimeError`` when ``node_type`` declares
        ``__relationships__`` but is not registered in any ErManager —
        spec Edge Case B requires a clear error pointing at the
        registration API rather than silent skip.
        """
        from nexusx.relationship import get_custom_relationships
        from nexusx.subset import get_subset_source

        source = get_subset_source(node_type)
        if source is None and self._registry is not None:
            if self._registry.has_entity(node_type):
                source = node_type
            elif get_custom_relationships(node_type):
                raise RuntimeError(
                    f"{node_type.__name__} declares __relationships__ but is "
                    f"not registered with ErManager. Call "
                    f"er.add_virtual_entities([{node_type.__name__}]) before "
                    f"er.create_resolver()."
                )
        return source

    def _get_loader(
        self,
        node: Any,
        loader_name: str,
        type_key: frozenset[str] | None = None,
        query_meta: Any = None,
        overwrite_meta: bool = False,
    ) -> DataLoader | None:
        """Get a DataLoader instance for ``loader_name`` from the request scope.

        DefineSubset DTOs resolve loaders within their source entity first,
        avoiding collisions when multiple entities share the same relationship
        name. Instances come from this Resolver's ``ResolveScope``; the
        registry is consulted for metadata and loader classes only.
        """
        if self._registry is None:
            return None

        # specs/016 γ-path: a DTO field referencing a member public DTO is wired
        # under its owner DTO + field name in _dto_loaders. Check it FIRST so
        # that, when a β entity relationship of the same name exists (e.g.
        # Product.reviews), a γ DTO field wins for γ resolution. β entity loading
        # does not go through _get_loader, so this never diverts a β load.
        if isinstance(node, BaseModel):
            dto_loader_cls = self._registry.get_dto_loader(type(node), loader_name)
            if dto_loader_cls is not None:
                # γ remote: Paged default (field) is fixed — caller context no
                # longer overrides it (pagination params are declarative; runtime
                # input belongs on the UseCase method signature, not Resolver
                # context). Per-params instance identity; the params ride the
                # POST body (attached when the scope creates the instance).
                paged_default = getattr(type(node), "__paged_fields__", {}).get(loader_name)
                from nexusx.federation.remote_loader import prepare_dto_loader

                return prepare_dto_loader(
                    scope=self._scope,
                    dto_loader_cls=dto_loader_cls,
                    params_key=paged_default.params_key() if paged_default else None,
                    page_params=paged_default,
                )

        rel_info = None
        if isinstance(node, BaseModel):
            source_entity = self._resolve_source(type(node))
            if source_entity is not None:
                rel_info = self._registry.get_relationship(source_entity, loader_name)
        if rel_info is None:
            # Fall back to the name index across all entities (same-name
            # relationships on several entities raise, as before).
            found = self._registry.find_relationship_by_name(loader_name)
            if found is not None:
                _, rel_info = found
        if rel_info is None:
            return None
        return self._scope.plain(
            rel_info, type_key=type_key, query_meta=query_meta,
            overwrite_meta=overwrite_meta,
        )

    def _resolve_dep(self, node: Any, dep: Depends) -> DataLoader | None:
        """Resolve a Depends wrapper to a DataLoader instance."""
        dep_val = dep.dependency
        if dep_val is None:
            return None
        if isinstance(dep_val, type) and issubclass(dep_val, DataLoader):
            return self._get_or_create_loader(dep_val)
        if callable(dep_val):
            return self._get_or_create_fn_loader(dep_val)
        if isinstance(dep_val, str):
            # Name-based ``Loader("rel_name")``: resolve through the registry's
            # named lookup. ``_get_loader`` checks γ DTO loaders (specs/016)
            # first, then the source entity's relationships, then the global
            # name index — so a γ DTO field and a β entity relationship of the
            # same name both resolve correctly from a ``Loader("<name>")``.
            return self._get_loader(node, dep_val)
        return None

    def _get_or_create_loader(
        self, loader_cls: type[DataLoader], params_key: tuple | None = None,
    ) -> DataLoader:
        """Get or create a DataLoader instance by class, in the request scope.

        Caller-supplied instances (adopted into the scope from
        ``loader_instances``) win over scope-created ones.

        ``params_key`` opts into per-params identity (different page params →
        different instance → different batch).
        """
        return self._scope.by_class(loader_cls, params_key=params_key)

    def _get_or_create_fn_loader(self, fn: Callable) -> DataLoader:
        """Get or create a cached DataLoader wrapping an async batch function."""
        if fn not in self._loader_cache:
            self._loader_cache[fn] = DataLoader(batch_load_fn=fn)
        return self._loader_cache[fn]

    @staticmethod
    def _merge_paged(default: Any, caller: Any) -> Any:
        """Merge a field's Paged default with caller-context override.

        Caller field non-None wins; else the default's value. ``fetch_all`` is
        OR-merged — once true it overrides limit/offset (literal wins, the
        2026-11 pagination contract: a declared fetch-all is unambiguous
        intent). The caller override keeps omitted offset distinct from an
        explicit ``offset=0``.
        """
        from nexusx.loader.pagination import Paged

        if default is None and caller is None:
            return None
        d = default or Paged()
        c = caller or Paged()
        return Paged(
            limit=c.limit if c.limit is not None else d.limit,
            offset=c.offset if c.offset is not None else d.offset,
            order=c.order if c.order is not None else d.order,
            direction=c.direction if c.direction is not None else d.direction,
            fetch_all=c.fetch_all or d.fetch_all,
        )

    # ──────────────────────────────────────────────────────
    # Implicit auto-loading — automatic relationship loading
    # ──────────────────────────────────────────────────────

    def _scan_auto_load_fields(
        self, node: Any, meta: _ClassMeta,
    ) -> list[tuple[str, str, Any, Any]]:
        """Scan fields that should be auto-loaded from relationships.

        A field is auto-loaded when ALL of these conditions are met:
        1. No manual resolve_* method exists for the field
        2. The field is not part of the __subset__ definition (it's an extra field)
        3. The field name, or AutoLoad.origin, matches a registered relationship
           on the source entity
        4. Either:
           a. The field type is a BaseModel DTO compatible with the relationship's
              target entity, OR
           b. The field type is a scalar (list[int], str, ...) matching a CUSTOM
              Relationship whose raw target is the same primitive type.

        Returns list of (field_name, rel_name, rel_info, field_info).
        """
        if not isinstance(node, BaseModel) or self._registry is None:
            return []

        node_type = type(node)
        cached = self._auto_load_cache.get(node_type)
        if cached is not None:
            return cached

        from nexusx.utils.type_compat import is_compatible_type

        # Unified source resolution (FR-017) — single helper used by both
        # _get_loader and _scan_auto_load_fields. See _resolve_source.
        source_entity = self._resolve_source(node_type)
        if source_entity is None:
            self._auto_load_cache[node_type] = []
            return []

        # Get relationship names from source entity
        entity_rels = self._registry.get_relationships(source_entity)

        # Get subset field names so we can skip them (only extra fields are candidates)
        subset_field_names = set(getattr(node_type, "__subset_fields__", []))

        # Build set of resolve method field names from cached meta
        resolve_field_names = {fname for fname, _ in meta.resolve_methods}

        results = []
        for field_name, field_info in node_type.model_fields.items():
            if field_name in resolve_field_names:
                continue
            if field_name in subset_field_names:
                continue

            rel_name = field_name
            meta_items = (
                tuple(field_info.metadata)
                if field_info.metadata
                else annotation_utils.iter_annotation_metadata(field_info.annotation)
            )
            for metadata in meta_items:
                if isinstance(metadata, AutoLoadInfo):
                    rel_name = metadata.origin or field_name
                    break

            if rel_name not in entity_rels:
                continue

            # Field type must be a BaseModel DTO, or a scalar matching a
            # CUSTOM relationship whose raw target is the same primitive type
            # (e.g. field=list[int] vs Relationship(target=list[int])).
            dto_cls = self._extract_dto_cls(field_info)
            rel_info = entity_rels[rel_name]
            # Coalesced rels are resolved within the owning service's nested
            # fetch (β) — they arrive populated on the instance, not loaded
            # per-edge here (see fetch_remote_subtree). Mirrors the executor.
            if isinstance(rel_info, RemoteCoalescedRelationship):
                continue
            if dto_cls is None:
                if self._is_scalar_rel_field(field_info, rel_info):
                    results.append((field_name, rel_name, rel_info, field_info))
                continue

            # DTO must be compatible with the relationship's target entity
            if is_compatible_type(dto_cls, rel_info.target_entity):
                results.append((field_name, rel_name, rel_info, field_info))

        # Also auto-load ErManager rels NOT in model_fields — but ONLY when
        # the node IS the source entity (materialized types, not DefineSubset
        # DTOs whose source is a different entity). For materialized types the
        # class has no model_field for its rels (they're in the ErManager only),
        # so the Resolver must discover them here.
        if source_entity is node_type:
            for rel_name, rel_info in entity_rels.items():
                if isinstance(rel_info, RemoteCoalescedRelationship):
                    continue  # populated by the parent fetch's nested selection
                if rel_name in node_type.model_fields:
                    continue  # already handled above
                if rel_name in resolve_field_names or rel_name in subset_field_names:
                    continue
                # field_info=None signals: construct target_entity instances directly.
                results.append((rel_name, rel_name, rel_info, None))

        self._auto_load_cache[node_type] = results
        return results

    def _extract_dto_cls(self, field_info: Any) -> type[BaseModel] | None:
        """Extract the DTO class from a field annotation.

        Handles Optional, list, Annotated wrappers.
        Results are cached by annotation object on the class — sentinel
        ``_MISSING`` distinguishes "not computed" from "computed to None".
        """
        anno = field_info.annotation
        try:
            cached = self._dto_cls_cache.get(anno, _MISSING)
        except TypeError:
            return self._do_extract_dto_cls(anno)
        if cached is not _MISSING:
            return cached

        result = self._do_extract_dto_cls(anno)
        self._dto_cls_cache[anno] = result
        return result

    @staticmethod
    def _do_extract_dto_cls(anno: Any) -> type[BaseModel] | None:
        """Actual type extraction logic (uncached).

        Returns None for string annotations (from ``__future__ import
        annotations`` or unresolved forward refs) — callers must invoke
        ``model_rebuild()`` before traversal if such fields need to be
        followed. Returning None here is a silent degradation path, not
        a crash, so users who forget to rebuild simply see missing
        descendants rather than a confusing error.
        """
        extracted = Resolver._extract_dto_cls_and_cardinality(anno)
        return extracted[0] if extracted is not None else None

    @staticmethod
    def _extract_dto_cls_and_cardinality(
        anno: Any,
    ) -> tuple[type[BaseModel], bool] | None:
        """Extract ``(dto_cls, is_list)`` from an annotation.

        Handles ``Annotated[X, ...]``, ``Optional[X]`` / ``X | None``
        (PEP 604 unions), and ``list[X]`` wrappers. ``is_list`` is True
        only when the unwrapped annotation was syntactically a list
        (``list[X]``, ``list[X] | None``); single-model fields always
        return ``False``.

        Returns ``None`` when the annotation does not refer to a single
        BaseModel subclass (e.g. scalars, bare ``None``, unions of two
        non-None types).
        """
        if isinstance(anno, str):
            return None

        # Peel Annotated and Optional in either nesting order:
        # ``Annotated[list[X] | None, ...]`` and ``Annotated[list[X], ...] | None``.
        anno = annotation_utils.strip_annotated(anno)
        anno = annotation_utils.unwrap_optional_strict(anno)
        anno = annotation_utils.strip_annotated(anno)

        # Unwrap list[X] → X, remember cardinality
        is_list = annotation_utils.is_list(anno)
        if is_list:
            args = get_args(anno)
            if args:
                anno = annotation_utils.strip_annotated(
                    annotation_utils.unwrap_optional_strict(
                        annotation_utils.strip_annotated(args[0])
                    )
                )

        if isinstance(anno, type) and issubclass(anno, BaseModel):
            return anno, is_list
        return None

    @staticmethod
    def _is_scalar_rel_field(field_info: Any, rel_info: Any) -> bool:
        """True if a non-DTO scalar field still matches a custom relationship.

        Used when the field type is a primitive (e.g. ``list[int]``, ``str``)
        rather than a BaseModel DTO, but the relationship is a custom
        ``Relationship`` whose raw ``target`` equals that primitive type.
        """
        from nexusx.utils.type_compat import is_compatible_type

        if not isinstance(rel_info, CustomRelationship):
            return False
        raw_target = (
            list[rel_info.target_entity] if rel_info.is_list else rel_info.target_entity  # type: ignore[valid-type]
        )
        return is_compatible_type(field_info.annotation, raw_target)

    # Cache: dto_cls -> pre-built subset_fields tuple (or None for model_validate path)
    _dto_fields_cache: dict[type, tuple[str, ...] | None] = {}

    @classmethod
    def _orm_to_dto(cls, orm_instance: Any, dto_cls: type[BaseModel]) -> BaseModel:
        """Project an arbitrary instance onto a DefineSubset DTO.

        Called from ``_batch_auto_load`` when a relationship loader returns
        something that is NOT already an instance of the field's declared
        DTO type — typically a SQLModel row, but the function is type-
        agnostic (``getattr`` over ``__subset_fields__``) and handles any
        source whose attributes line up with the DTO's subset fields. When
        the loader already returns ``dto_cls`` instances, the caller skips
        this function via the ``isinstance(r, dto_cls)`` short-circuit in
        ``_batch_auto_load``.

        The historical ``_orm_to_dto`` name comes from the SQLModel-row use
        case; a rename to ``_source_to_dto`` is tracked as optional polish
        in research.md R8 and is intentionally NOT done here.
        """
        subset_fields = cls._dto_fields_cache.get(dto_cls)
        if subset_fields is None and dto_cls not in cls._dto_fields_cache:
            subset_fields = getattr(dto_cls, "__subset_fields__", None)
            cls._dto_fields_cache[dto_cls] = subset_fields

        if subset_fields is None:
            return dto_cls.model_validate(orm_instance)

        # Pass values through as-is — including None. Filtering None here
        # would silently replace DB NULLs with the DTO field's declared
        # default (Field(default=...) on the source entity), making
        # "row has NULL" indistinguishable from "row has explicit default"
        # in API responses. If the DTO field type doesn't allow None,
        # Pydantic validation will raise — which is the correct signal
        # that the schema needs Optional[...].
        is_dict_source = isinstance(orm_instance, dict)
        kwargs = {
            f: (orm_instance.get(f) if is_dict_source else getattr(orm_instance, f, None))
            for f in subset_fields
        }
        # Pass through nested relationship fields declared on the DTO but not in
        # __subset_fields__ (e.g. ``comments: list[CommentDTO]`` on a ReviewDTO
        # whose __subset__ is Review's scalars). Only for materialized (β-fetch)
        # sources — those carry the nested data already. For SQLModel sources the
        # Resolver loads each relationship via its own loader, so touching a
        # nested attr here would trigger a detached lazy-load.
        if not isinstance(orm_instance, SQLModel):
            for fname, fi in dto_cls.model_fields.items():
                if fname in subset_fields or fname in kwargs:
                    continue
                extracted = cls._extract_dto_cls_and_cardinality(fi.annotation)
                if extracted is None:
                    continue
                nested_dto, nested_is_list = extracted
                raw = (
                    orm_instance.get(fname)
                    if is_dict_source
                    else getattr(orm_instance, fname, None)
                )
                if raw is None:
                    kwargs[fname] = [] if nested_is_list else None
                elif nested_is_list:
                    # Member-side paginated relationships arrive as a
                    # ``{items, pagination}`` package (dict or PaginatedPackage)
                    # inside the coalesced β payload; unwrap ``items`` (#165).
                    if isinstance(raw, PaginatedPackage):
                        raw_items = raw.items
                    elif isinstance(raw, dict) and isinstance(raw.get("items"), list):
                        raw_items = raw["items"]
                    else:
                        raw_items = raw
                    kwargs[fname] = [cls._orm_to_dto(item, nested_dto) for item in raw_items]
                else:
                    kwargs[fname] = cls._orm_to_dto(raw, nested_dto)
        # Pydantic can leave DTO classes with unresolved forward refs when
        # a DTO references another DTO that wasn't yet defined at class
        # creation time (e.g. cross-module cycles, lazy imports). The first
        # instantiation attempt raises PydanticUserError / NameError; we
        # rebuild with a namespace containing every registered DTO and
        # retry once. If the rebuild also fails the exception propagates —
        # genuine schema bugs (typos, missing imports) are NOT masked.
        try:
            return dto_cls(**kwargs)
        except (PydanticUserError, NameError):
            import sys

            from nexusx.subset import _subset_registry

            module = sys.modules.get(dto_cls.__module__, None)
            ns = dict(vars(module)) if module else {}
            for dto_class in _subset_registry:
                ns[dto_class.__name__] = dto_class
            dto_cls.model_rebuild(_types_namespace=ns)
            return dto_cls(**kwargs)

    # ──────────────────────────────────────────────────────
    # Method execution with cached parameter info
    # ──────────────────────────────────────────────────────

    def _build_injected_params(
        self,
        node: Any,
        param_info: _MethodParamInfo,
        *,
        parent: Any = None,
        ancestor_context: dict[str, Any] | None = None,
        inject_collectors: bool = False,
    ) -> dict[str, Any]:
        """Build the kwargs dict for a resolve_* / post_* / post_default_handler
        method, given its pre-parsed parameter info.

        ``inject_collectors`` enables Collector parameter injection (only
        post_* / post_default_handler declare Collector defaults; resolve_*
        never does).

        Hoisted out of ``_execute_resolve_method`` and ``_execute_post_method``
        to consolidate the ~12 duplicated lines of context / parent /
        ancestor_context / loader injection (issue #77 B1).
        """
        params: dict[str, Any] = {}

        if param_info.has_context:
            params["context"] = self._context
        if param_info.has_parent:
            params["parent"] = parent
        if param_info.has_ancestor_context:
            params["ancestor_context"] = ancestor_context if ancestor_context is not None else {}

        if inject_collectors:
            for param_name, collector_default in param_info.collector_deps:
                node_cols = self._node_collectors.get(id(node), {})
                collector = node_cols.get(collector_default.alias)
                if collector is not None:
                    params[param_name] = collector

        for param_name, dep in param_info.loader_deps:
            loader = self._resolve_dep(node, dep)
            if loader is not None:
                params[param_name] = loader

        return params

    async def _execute_resolve_method(
        self,
        node: Any,
        method: Callable,
        param_info: _MethodParamInfo,
        *,
        parent: Any = None,
        ancestor_context: dict[str, Any] | None = None,
    ) -> Any:
        """Execute a resolve_* method with parameter injection using cached info."""
        params = self._build_injected_params(
            node, param_info, parent=parent, ancestor_context=ancestor_context,
        )
        result = method(**params)
        # Single await is enough: resolve_* methods are either sync or
        # `async def` returning the value directly. The historical `while`
        # loop was a defensive no-op for the (unsupported) case of methods
        # returning a coroutine that itself returns a coroutine.
        if inspect.isawaitable(result):
            result = await result
        return result

    async def _execute_post_method(
        self,
        node: Any,
        method: Callable,
        param_info: _MethodParamInfo,
        *,
        parent: Any = None,
        ancestor_context: dict[str, Any] | None = None,
    ) -> Any:
        """Execute a post_* method with parameter injection using cached info."""
        params = self._build_injected_params(
            node, param_info,
            parent=parent, ancestor_context=ancestor_context,
            inject_collectors=True,
        )
        result = method(**params)
        if inspect.isawaitable(result):
            result = await result
        return result

    # ──────────────────────────────────────────────────────
    # BFS traversal
    # ──────────────────────────────────────────────────────

    async def _traverse(self, root: T) -> T:
        """Two-phase iterative traversal.

        Phase A (top-down): run resolve_* + auto-load level-by-level, setattr
        immediately, collect children for the next level. No recursion — uses
        an explicit ``levels`` list, so tree depth is bounded by heap, not by
        ``sys.getrecursionlimit()``.

        Phase B-1 (top-down): instantiate per-node Collectors and propagate
        the collector snapshot to descendants.

        Phase B-2 (bottom-up): run all post_* at a level concurrently via
        ``asyncio.gather``, then post_default_handler serially per node, then
        collect SendTo values into ancestor Collectors, then cleanup.

        Replaces the recursive ``_process_level``. The split separates
        resolve-time concerns (top-down data loading) from post-time concerns
        (bottom-up aggregation) and lets Phase B-2 maximize post_* concurrency.
        """
        if isinstance(root, (list, tuple)):
            items = [
                _WorkItem(n, parent=None, ancestor_context={}, collector_snapshot={})
                for n in _iter_flattened_list_items(root)
                if isinstance(n, BaseModel)
            ]
        elif isinstance(root, BaseModel):
            items = [_WorkItem(root, parent=None, ancestor_context={}, collector_snapshot={})]
        else:
            return root

        if not items:
            return root

        # Build level 0 inline (rather than via _init_level_nodes) to avoid
        # 1k+ function calls on large root lists. Tuple layout matches _LevelNode.
        level_0: list[_LevelNode] = []
        for item in items:
            meta = _get_class_meta(type(item.node))
            if meta.expose_map:
                new_ctx = dict(item.ancestor_context)
                for field_name, alias in meta.expose_map.items():
                    new_ctx[alias] = getattr(item.node, field_name, None)
            else:
                new_ctx = item.ancestor_context
            level_0.append((item, meta, new_ctx, _EMPTY_SNAPSHOT))

        levels: list[list[_LevelNode]] = [level_0]
        node_id_to_ln: dict[int, _LevelNode] = {
            id(ln[0].node): ln for ln in level_0
        }

        await self._phase_a_resolve(levels, node_id_to_ln)
        self._phase_b_prepare_collectors(levels, node_id_to_ln)
        await self._phase_b_execute_posts(levels)

        return root

    def _init_level_nodes(self, items: list[_WorkItem]) -> list[_LevelNode]:
        """Build _LevelNode wrappers for a level's work items.

        Computes the new_ancestor_context (this node's ExposeAs values merged
        into the inherited context). Collector snapshots stay empty here —
        Phase B-1 fills them in before any post_*/SendTo needs them.
        """
        level: list[_LevelNode] = []
        for item in items:
            meta = _get_class_meta(type(item.node))

            if meta.expose_map:
                new_ctx = dict(item.ancestor_context)
                for field_name, alias in meta.expose_map.items():
                    new_ctx[alias] = getattr(item.node, field_name, None)
            else:
                new_ctx = item.ancestor_context

            level.append((item, meta, new_ctx, _EMPTY_SNAPSHOT))
        return level

    async def _phase_a_resolve(
        self,
        levels: list[list[_LevelNode]],
        node_id_to_ln: dict[int, _LevelNode],
    ) -> None:
        """Phase A: top-down iterative resolve + auto-load.

        Per level:
          1. Collect resolve_* jobs across all nodes (gather for concurrency).
          2. ``asyncio.gather`` all resolve_* coros; each does immediate
             ``object.__setattr__`` so descendants see the new value.
          3. Batch auto-load relationships (DataLoader.load_many per rel).
          4. Build next level: children from resolve results, auto-load results,
             AND pre-existing object fields — skipping any field already loaded
             by steps 2/3 via ``loaded_field_keys`` (explicit dedup, replaces
             the old "field still None" implicit dedup).
        """
        while True:
            current = levels[-1]

            # 1. Collect resolve jobs
            resolve_jobs: list[tuple[_LevelNode, str, str]] = []
            for ln in current:
                _item, meta, _ctx, _snap = ln
                for field_name, attr_name in meta.resolve_methods:
                    resolve_jobs.append((ln, field_name, attr_name))

            # 2. Execute resolves concurrently + immediate setattr
            if resolve_jobs:
                resolve_outputs = await asyncio.gather(
                    *(
                        self._do_resolve(ln, field_name, attr_name)
                        for ln, field_name, attr_name in resolve_jobs
                    )
                )
            else:
                resolve_outputs = []

            # Track resolve_*-loaded fields for dedup in existing-fields scan
            loaded_field_keys: set[tuple[int, str]] = set()
            for ln, field_name, _ in resolve_jobs:
                loaded_field_keys.add((id(ln[0].node), field_name))

            # 3. Batch auto-load (immediate setattr, returns children + keys)
            auto_children: list[_WorkItem] = []
            auto_keys = await self._batch_auto_load(current, auto_children)
            loaded_field_keys.update(auto_keys)

            # 4. Build next level
            next_items: list[_WorkItem] = []

            # 4a. Children from resolve_* results. Nested lists are
            #     transparent containers: leaf models are flattened
            #     depth-first, left-to-right into this BFS level (port of
            #     pydantic-resolve #331).
            for (ln, _field_name, _attr_name), result in zip(
                resolve_jobs, resolve_outputs, strict=True,
            ):
                _item, _meta, new_ctx, _snap = ln
                parent_node = ln[0].node
                if isinstance(result, (list, tuple)):
                    for r in _iter_flattened_list_items(result):
                        if isinstance(r, BaseModel):
                            next_items.append(_WorkItem(
                                r, parent_node, new_ctx, {},
                            ))
                elif isinstance(result, BaseModel):
                    next_items.append(_WorkItem(
                        result, parent_node, new_ctx, {},
                    ))

            # 4b. Children from auto-load
            next_items.extend(auto_children)

            # 4c. Children from pre-existing object fields (skip loaded)
            for ln in current:
                item, _meta, new_ctx, _snap = ln
                node = item.node
                node_id = id(node)
                for field_name, is_list in self._get_traversable_fields(type(node)):
                    if (node_id, field_name) in loaded_field_keys:
                        continue
                    val = getattr(node, field_name, None)
                    if val is None:
                        continue
                    if is_list:
                        # Nested lists are transparent containers here too —
                        # a ``list[list[Model]]`` field flattens its leaf
                        # models into this level (pydantic-resolve #331).
                        for c in _iter_flattened_list_items(val):
                            next_items.append(_WorkItem(
                                c, node, new_ctx, {},
                            ))
                    else:
                        next_items.append(_WorkItem(
                            val, node, new_ctx, {},
                        ))

            if not next_items:
                break

            next_level = self._init_level_nodes(next_items)
            for ln in next_level:
                node_id_to_ln[id(ln[0].node)] = ln
            levels.append(next_level)

    async def _do_resolve(
        self,
        ln: _LevelNode,
        field_name: str,
        attr_name: str,
    ) -> Any:
        """Execute one resolve_* method and immediately write the result.

        Immediate setattr (vs the old deferred setattr that waited until after
        the recursion returned) lets Phase A discard the ``resolve_results``
        list and avoids the "field still None" implicit dedup. The cost is that
        the existing-fields scan in ``_phase_a_resolve`` must explicitly skip
        resolve_*-loaded fields via ``loaded_field_keys``.

        ``object.__setattr__`` bypasses Pydantic's validation overhead — the
        value type was already chosen by the user writing the resolve_* method.
        """
        item, meta, _ctx, _snap = ln
        node = item.node
        method = getattr(node, attr_name)
        param_info = meta.resolve_params[attr_name]
        result = await self._execute_resolve_method(
            node, method, param_info,
            parent=item.parent, ancestor_context=item.ancestor_context,
        )
        object.__setattr__(node, field_name, result)
        return result

    def _get_traversable_fields(
        self, node_type: type,
    ) -> list[tuple[str, bool]]:
        """Cache per-type: which fields can yield traversable children.

        Returns list of (field_name, is_list). Empty list means the type was
        already scanned and has no traversable fields — caller iterates
        harmlessly. Sentinel ``_MISSING`` (issue #77 B4) distinguishes
        "not computed" from "computed to empty". Cached per (type, registry):
        the ErManager-relationship tail below reads the registry, so a
        class-only key would leak one registry's answer into another
        (issue #160 BUG_2).

        Shares the typing-unwrap logic with auto-load (``_extract_dto_cls``)
        so ``Optional[X]``, ``X | None``, ``list[X] | None``, and
        ``Annotated[X, ...]`` all traverse consistently. Issue #77 review
        flagged the prior inline check that only recognized bare ``list[X]``
        and bare ``X``.
        """
        cache: dict[type, list[tuple[str, bool]]] | None = _registry_cache(
            self._registry, "traversable_fields"
        )
        if cache is not None and node_type in cache:
            return cache[node_type]

        result: list[tuple[str, bool]] = []
        for field_name, field_info in node_type.model_fields.items():
            extracted = Resolver._extract_dto_cls_and_cardinality(
                field_info.annotation,
            )
            if extracted is None:
                continue
            dto_cls, is_list = extracted
            if _compute_should_traverse(dto_cls, self._registry):
                result.append((field_name, is_list))

        # Also include ErManager-registered relationships that are NOT
        # model_fields — but ONLY for materialized types (source == node_type),
        # not DefineSubset DTOs whose source is a different entity.
        if self._registry is not None:
            source = self._resolve_source(node_type)
            if source is not None and source is node_type:
                for rel_name, rel_info in self._registry.get_relationships(source).items():
                    if rel_name not in node_type.model_fields:
                        result.append((rel_name, rel_info.is_list))

        if cache is not None:
            cache[node_type] = result
        return result

    @staticmethod
    def _wrap_paginated_nested_selection(
        rel_name: str,
        items_sel: FieldSelection,
        paged: Paged | None,
        *,
        require_intent: bool,
    ) -> FieldSelection:
        """Wrap an entity field selection in ``{items pagination}`` with volume args (#165)."""
        from nexusx.federation.remote_loader import paged_wire_params

        if require_intent and not _has_volume_intent(paged):
            raise _pagination_intent_required(rel_name)
        args = paged_wire_params(paged) if paged is not None else {}
        return FieldSelection(
            name=rel_name,
            arguments=args,
            sub_fields={
                "items": FieldSelection(name="items", sub_fields=items_sel.sub_fields),
                "pagination": FieldSelection(
                    name="pagination",
                    sub_fields={"has_more": FieldSelection(name="has_more")},
                ),
            },
        )

    def _build_nested_selection(
        self,
        target_cls: type[BaseModel],
        dto_cls: type[BaseModel] | None = None,
        visited: set[type] | None = None,
        *,
        enforce_pagination_intent: bool = False,
    ) -> Any:
        """Build a nested ``FieldSelection`` for a federated sub-tree rooted at
        ``target_cls`` — the shape ``fetch_remote_subtree`` sends to the owning
        service so the member resolves the whole sub-tree (its local edges +
        further cross-service hops) in one nested gql.

        ``dto_cls`` (when the field is DTO-typed) drives the projection — only
        its declared fields are requested; otherwise the materialized
        ``target_cls``'s full reachable graph is used. ``visited`` guards cycles
        (re-entry → scalar-only leaf, preserving the field name without looping).
        """
        if visited is None:
            visited = set()
        shape_cls = dto_cls if dto_cls is not None else target_cls
        sub_fields: dict[str, Any] = {}
        paged_fields: dict[str, Paged] = (
            getattr(dto_cls, "__paged_fields__", None) or {}
            if dto_cls is not None
            else {}
        )

        # Look up relationships on target_cls (this Resolver's registered type,
        # i.e. rel_info.target_entity) — NOT the DTO's subset source. When
        # multiple services federate in one process, a DTO resolved at an earlier
        # federate references that federate's materialized copy; the Resolver
        # must use its OWN registry's type so relationship lookups succeed.
        entity_rels = (
            self._registry.get_relationships(target_cls) if self._registry else {}
        )

        recurse = shape_cls not in visited
        if recurse:
            visited.add(shape_cls)

        for fname, fi in shape_cls.model_fields.items():
            rel_info = entity_rels.get(fname)
            if rel_info is None:
                sub_fields[fname] = FieldSelection(name=fname)
                continue
            if not recurse:
                # Cycle stop: skip relationship sub-trees (selecting a relationship
                # as a bare scalar leaf is rejected by the member's GraphQL validator).
                continue
            child_dto = self._extract_dto_cls(fi)
            child_sel = self._build_nested_selection(
                rel_info.target_entity,
                dto_cls=child_dto,
                visited=visited,
                enforce_pagination_intent=enforce_pagination_intent,
            )
            if rel_info.is_paginated:
                field_paged = paged_fields.get(fname)
                if field_paged is None:
                    for meta in annotation_utils.iter_annotation_metadata(fi.annotation):
                        if isinstance(meta, Paged):
                            field_paged = meta
                            break
                sub_fields[fname] = self._wrap_paginated_nested_selection(
                    fname,
                    child_sel,
                    field_paged,
                    require_intent=enforce_pagination_intent,
                )
            else:
                sub_fields[fname] = child_sel

        # Materialized type with no DTO: also include ErManager rels not present
        # as model_fields, so the member resolves those edges too.
        if recurse and dto_cls is None:
            for rname, rinfo in entity_rels.items():
                if rname in shape_cls.model_fields:
                    continue
                child_sel = self._build_nested_selection(
                    rinfo.target_entity,
                    dto_cls=None,
                    visited=visited,
                    enforce_pagination_intent=enforce_pagination_intent,
                )
                if rinfo.is_paginated:
                    sub_fields[rname] = self._wrap_paginated_nested_selection(
                        rname,
                        child_sel,
                        None,
                        require_intent=enforce_pagination_intent,
                    )
                else:
                    sub_fields[rname] = child_sel

        return FieldSelection(name=target_cls.__name__, sub_fields=sub_fields)

    def _phase_b_prepare_collectors(
        self,
        levels: list[list[_LevelNode]],
        node_id_to_ln: dict[int, _LevelNode],
    ) -> None:
        """Phase B-1: top-down collector instantiation + snapshot propagation.

        For each node, in BFS order (root → leaves):
          1. Look up the parent's already-built collector_snapshot.
          2. Instantiate this node's own Collectors (declared via Collector(...)
             defaults on post_* / post_default_handler params).
          3. Register own Collectors in ``_node_collectors`` for injection.
          4. Build new level tuple with the merged snapshot so children
             inherit the right Collector instances by reference.

        Must run AFTER Phase A (so the tree is fully populated) and BEFORE
        Phase B-2 (so post_default_handler / SendTo can find Collectors).

        Tuples are immutable, so any snapshot change rebuilds the level entry.
        For trees where no class declares Collectors (the common L1/L2 case)
        every snapshot stays as ``_EMPTY_SNAPSHOT``, the fast path skips the
        rebuild, and the entire phase is essentially free.
        """
        for depth in range(len(levels)):
            old_level = levels[depth]
            new_level: list[_LevelNode] | None = None  # lazily built on first change

            for idx, ln in enumerate(old_level):
                item, meta, ctx, old_snap = ln

                if not meta.collector_instances:
                    # No own collectors — inherit parent snapshot by reference.
                    parent_ln = (
                        node_id_to_ln.get(id(item.parent))
                        if item.parent is not None else None
                    )
                    new_snap = parent_ln[3] if parent_ln is not None else _EMPTY_SNAPSHOT
                else:
                    parent_ln = (
                        node_id_to_ln.get(id(item.parent))
                        if item.parent is not None else None
                    )
                    parent_snap = parent_ln[3] if parent_ln is not None else _EMPTY_SNAPSHOT

                    # Deepcopy the user-declared Collector prototype so any
                    # ICollector implementation (or Collector subclass with
                    # extra __init__ config) survives per-node instantiation.
                    # Hard-coding Collector(alias=..., flat=...) here would
                    # silently downgrade subclasses — pydantic-resolve #293.
                    own: dict[str, ICollector] = {
                        alias: copy.deepcopy(prototype)
                        for alias, prototype in meta.collector_instances.items()
                    }
                    self._node_collectors[id(item.node)] = own
                    if parent_snap:
                        new_snap = dict(parent_snap)
                        new_snap.update(own)
                    else:
                        new_snap = own

                if new_snap is old_snap:
                    # No change for this node — but if a previous node in this
                    # level already triggered a rebuild, copy ln forward into
                    # new_level so positions stay aligned.
                    if new_level is not None:
                        new_level.append(ln)
                    continue

                # First change in this level → lazily copy everything seen so far.
                if new_level is None:
                    new_level = list(old_level[:idx])
                new_ln = (item, meta, ctx, new_snap)
                new_level.append(new_ln)
                node_id_to_ln[id(item.node)] = new_ln

            if new_level is not None:
                levels[depth] = new_level

    async def _phase_b_execute_posts(self, levels: list[list[_LevelNode]]) -> None:
        """Phase B-2: bottom-up post execution + SendTo + cleanup.

        For each level from leaves to root:
          1. Collect all post_* coros across ALL nodes at this level into one
             gather — same-level posts run concurrently (issue #77 A1).
          2. setattr each post_* result.
          3. Run post_default_handler serially per node (must read post_* fields).
          4. Collect SendTo values from this level's nodes into ancestor
             Collectors (bottom-up so descendant values reach ancestors).
          5. Cleanup per-node Collectors (free ``_node_collectors`` entries).

        Concurrent execution is safe because users do not rely on inter-post_*
        ordering: ``meta.post_methods`` comes from ``dir()`` (alphabetical),
        which was never a contract.
        """
        for depth in range(len(levels) - 1, -1, -1):
            level = levels[depth]

            # 1. Collect all post_* coros at this level (across all nodes).
            # Single-pass also tracks whether any node declares SendTo or
            # Collectors — lets steps 4/5 skip the per-node loop entirely on
            # plain-data levels (the common L1/L2 case). At 1k+ nodes the
            # saved function calls dominate the resolver-only timings.
            post_jobs: list[tuple[_LevelNode, str]] = []
            post_coros: list[Any] = []
            has_async_post = False
            level_has_send_to = False
            level_has_collectors = False
            level_has_default_handler = False
            for ln in level:
                item, meta, _ctx, _snap = ln
                if meta.post_methods:
                    node = item.node
                    for field_name, attr_name in meta.post_methods:
                        method = getattr(node, attr_name)
                        if inspect.iscoroutinefunction(method):
                            has_async_post = True
                        param_info = meta.post_params[attr_name]
                        post_coros.append(
                            self._execute_post_method(
                                node, method, param_info,
                                parent=item.parent,
                                ancestor_context=item.ancestor_context,
                            )
                        )
                        post_jobs.append((ln, field_name))
                if meta.send_to_map:
                    level_has_send_to = True
                if meta.collector_instances:
                    level_has_collectors = True
                if meta.post_default_handler is not None:
                    level_has_default_handler = True

            # 2. Run + setattr results
            #
            # Fast path: when every post_* at this level is sync, awaiting the
            # coros serially is much cheaper than asyncio.gather — gather pays
            # ~30-50μs per Task creation/scheduling, which dominates when the
            # post bodies themselves are O(1) (e.g. ``return self.a + self.b``).
            #
            # Slow path: if ANY post_* is async, gather so the awaits overlap
            # (issue #77 A1).
            if post_coros:
                if has_async_post:
                    post_results = await asyncio.gather(*post_coros)
                else:
                    post_results = [await coro for coro in post_coros]
                for (post_ln, field_name), result in zip(
                    post_jobs, post_results, strict=True,
                ):
                    object.__setattr__(post_ln[0].node, field_name, result)

            # 3. post_default_handler per node, serially
            if level_has_default_handler:
                for ln in level:
                    item, meta, _ctx, _snap = ln
                    if meta.post_default_handler is None:
                        continue
                    attr_name, param_info = meta.post_default_handler
                    node = item.node
                    method = getattr(node, attr_name)
                    # Return value intentionally ignored — handler sets fields itself.
                    await self._execute_post_method(
                        node, method, param_info,
                        parent=item.parent,
                        ancestor_context=item.ancestor_context,
                    )

            # 4. SendTo → ancestor Collectors (skip per-node loop when no class
            # at this level declares any SendTo).
            if level_has_send_to:
                for ln in level:
                    item, meta, _ctx, snap = ln
                    if not meta.send_to_map:
                        continue
                    node = item.node
                    for field_name, collector_names in meta.send_to_map.items():
                        value = getattr(node, field_name, None)
                        if value is None:
                            continue
                        for name in collector_names:
                            collector = snap.get(name)
                            if collector is not None:
                                collector.add(value)

            # 5. Cleanup per-node Collectors (skip when no class declares any).
            if level_has_collectors:
                for ln in level:
                    item, meta, _ctx, _snap = ln
                    if meta.collector_instances:
                        self._node_collectors.pop(id(item.node), None)

    async def _batch_auto_load(
        self,
        level: list[_LevelNode],
        auto_children: list[_WorkItem],
    ) -> set[tuple[int, str]]:
        """Batch auto-load relationships for all nodes at a level.

        Groups nodes by relationship, collects all FK values, uses load_many
        for batched loading, then ORM→DTO conversion. Appends child WorkItems
        into *auto_children* (caller merges them into next_items).

        Returns set of (id(node), field_name) pairs that were auto-loaded,
        so ``_phase_a_resolve`` can skip them in the existing-fields scan
        via ``loaded_field_keys``.
        """
        if self._registry is None:
            return set()

        from nexusx.loader.query_meta import (
            generate_query_meta_from_dto,
            generate_type_key_from_dto,
        )

        auto_loaded: set[tuple[int, str]] = set()

        # Collect auto-load specs per node, group by (node_type, rel_name, field_name)
        groups: dict[
            tuple[type, str, str], list[tuple[int, Any, str, Any, Any, type[BaseModel] | None]]
        ] = {}
        relationship_dtos: dict[tuple[type, str], set[type[BaseModel]]] = {}

        for idx, ln in enumerate(level):
            item, meta, _new_ctx, _snap = ln
            node = item.node
            auto_load_entries = self._scan_auto_load_fields(node, meta)
            if not auto_load_entries:
                continue

            for field_name, rel_name, rel_info, field_info in auto_load_entries:
                dto_cls = self._extract_dto_cls(field_info) if field_info is not None else None
                groups.setdefault((type(node), rel_name, field_name), []).append(
                    (idx, node, field_name, rel_info, field_info, dto_cls)
                )
                if dto_cls is not None:
                    relationship_dtos.setdefault((type(node), rel_name), set()).add(dto_cls)

        if not groups:
            return auto_loaded

        # Process each relationship group
        for (node_type, rel_name, group_field_name), entries in groups.items():
            first_node = entries[0][1]
            first_dto = entries[0][5]
            first_rel = entries[0][3]

            is_custom = isinstance(first_rel, CustomRelationship)
            is_list = first_rel.is_list
            fk_field = first_rel.fk_field
            # A non-coalesced service-boundary rel: fetch the whole sub-tree via
            # the shared β primitive (one nested gql to the owning service; the
            # member resolves its local edges + further cross-service hops).
            is_remote_entry = isinstance(
                first_rel, (RemotePagedRelationship, RemotePlainRelationship)
            )

            # Collect FK/PK values + valid entries (shared by both paths).
            keys: list[Any] = []
            valid_entries: list[tuple[int, Any, str, type[BaseModel] | None]] = []
            for idx, node, field_name, _rel_info, _field_info, dto_cls in entries:
                key = getattr(node, fk_field, None)
                if key is not None:
                    keys.append(key)
                    valid_entries.append((idx, node, field_name, dto_cls))

            if not valid_entries:
                continue

            paged_default = getattr(type(first_node), "__paged_fields__", {}).get(
                group_field_name
            )

            if is_remote_entry:
                # A top-level RemotePagedRelationship is paginated by the member's
                # own declaration: without a declared window the only alternative
                # is the unpaged ``by_<key>_in`` root, i.e. a silent full fetch.
                # Fail here, on the mounter, exactly like the nested case (#170 §2).
                if isinstance(first_rel, RemotePagedRelationship) and not _has_volume_intent(
                    paged_default
                ):
                    raise _pagination_intent_required(group_field_name)
                inner_sel = self._build_nested_selection(
                    target_cls=first_rel.target_entity,
                    dto_cls=first_dto,
                    enforce_pagination_intent=True,
                )
                use_remote_paged = (
                    isinstance(first_rel, RemotePagedRelationship)
                    and paged_default is not None
                )
                if use_remote_paged:
                    selection = FieldSelection(
                        name=first_rel.name,
                        sub_fields={
                            "items": FieldSelection(
                                name="items", sub_fields=inner_sel.sub_fields,
                            ),
                            "pagination": FieldSelection(
                                name="pagination",
                                sub_fields={"has_more": FieldSelection(name="has_more")},
                            ),
                        },
                    )
                    results = await _dispatch_beta_remote(
                        self._scope, self._registry, first_rel,
                        [ve[1] for ve in valid_entries], selection,
                        paged=True, page_params=paged_default,
                    )
                else:
                    results = await _dispatch_beta_remote(
                        self._scope, self._registry, first_rel,
                        [ve[1] for ve in valid_entries], inner_sel,
                    )
            else:
                projection_dtos = relationship_dtos.get((node_type, rel_name), set())
                type_key = frozenset(
                    field_name
                    for dto_cls in projection_dtos
                    for field_name in (generate_type_key_from_dto(dto_cls) or ())
                ) or None
                merged = paged_default
                first_page_loader = (
                    first_rel.page_loader if isinstance(first_rel, LocalRelationship) else None
                )
                use_page_loader = (
                    merged is not None and first_page_loader is not None
                )
                # Column pruning for this group: union of every projection DTO
                # on the relationship. Computed before the fetch so it is
                # attached when the scope creates the instance.
                query_meta = None
                if first_dto is not None and type_key is not None:
                    query_meta = generate_query_meta_from_dto(first_dto)
                    for dto_cls in projection_dtos:
                        if dto_cls is first_dto:
                            continue
                        other_meta = generate_query_meta_from_dto(dto_cls)
                        query_meta['fields'] = list(dict.fromkeys(
                            query_meta['fields'] + other_meta['fields']
                        ))
                        query_meta['request_types'].extend(other_meta['request_types'])
                # Both fetches are keyed by the page params inside the scope:
                # different field defaults → different instances → different
                # batches (aiodataloader: one instance = one batch).
                if use_page_loader:
                    assert merged is not None  # use_page_loader implies a declared Paged
                    loader = self._scope.paged(
                        first_rel, merged, type_key=type_key, query_meta=query_meta,
                        overwrite_meta=True,
                    )
                else:
                    loader = self._get_loader(
                        first_node, rel_name, type_key=type_key,
                        query_meta=query_meta, overwrite_meta=True,
                    )
                if loader is None:
                    continue
                if use_page_loader:
                    commands = _make_page_load_commands(first_rel, keys, merged)
                    results = await loader.load_many(commands)
                else:
                    results = await loader.load_many(keys)

            # Map results back to nodes
            for j, (idx, node, field_name, dto_cls) in enumerate(valid_entries):
                result = results[j]
                ln = level[idx]
                _item, _meta, new_ctx, _snap = ln

                if is_list:
                    items_list = result if result is not None else []
                    if isinstance(result, PaginatedPackage):
                        # page_loader returns a PaginatedPackage; take items.
                        items_list = result.items
                    if dto_cls and items_list:
                        if is_custom:
                            # CUSTOM rels may already yield the right DTO
                            # type — trust the loader only when it actually
                            # returned ``dto_cls`` instances (or subclasses).
                            # The looser ``isinstance(r, BaseModel)`` check
                            # we used before treated SQLModel source rows as
                            # "already converted" (SQLModel IS a BaseModel),
                            # silently skipping projection. See
                            # tests/test_definesubset_basemodel.py::
                            #   TestCustomRelationshipAutoConversion.
                            items_list = [
                                r if isinstance(r, dto_cls)
                                else self._orm_to_dto(r, dto_cls)
                                for r in items_list
                            ]
                        else:
                            items_list = [
                                self._orm_to_dto(r, dto_cls)
                                for r in items_list
                            ]
                    object.__setattr__(node, field_name, items_list)
                    auto_loaded.add((id(node), field_name))
                    for child in items_list:
                        if isinstance(child, BaseModel):
                            auto_children.append(_WorkItem(
                                child, node, new_ctx, {},
                            ))
                else:
                    if result is None:
                        continue
                    if dto_cls and not (is_custom and isinstance(result, dto_cls)):
                        result = self._orm_to_dto(result, dto_cls)
                    object.__setattr__(node, field_name, result)
                    auto_loaded.add((id(node), field_name))
                    if isinstance(result, BaseModel):
                        auto_children.append(_WorkItem(
                            result, node, new_ctx, {},
                        ))

        return auto_loaded

    # ──────────────────────────────────────────────────────────
    # Entity-first gql dispatch (specs/018 US3)
    #
    # BFS relationship resolution relocated verbatim from
    # ``QueryExecutor._bfs_resolve`` (zero behavior change). The
    # entity-first gql path used to BFS-resolve inside the executor and
    # call ``fetch_remote_subtree`` (β) directly; US3 collapses both into
    # the Resolver so β federation dispatch lives alongside the γ DTO
    # dispatch above. ``QueryExecutor._resolve_result`` is now a thin
    # delegate (see T017); the executor's own BFS methods are deleted.
    # ──────────────────────────────────────────────────────────

    async def _bfs_dispatch_entity_fields(
        self,
        parents: list,
        parent_entity: type[SQLModel],
        field_sel: FieldSelection,
        *,
        store: Callable[[Any, str, Any], None],
        paged_provider: Callable[..., Any] | None = None,
        scope: ResolveScope | None = None,
    ) -> None:
        """Level-by-level BFS relationship resolution using DataLoaders.

        At each level, all relationship fields are loaded concurrently via
        ``asyncio.gather``. The loaded children become the parents for the
        next level. Relocated from ``QueryExecutor._bfs_resolve`` (specs/018
        US3 / T016) — zero behavior change.

        ``store`` is the executor's ``_results`` write callback
        (``store(entity, field_name, value)``); resolved relationship values
        are written there and read back by ``QueryExecutor._serialize``. The
        Resolver owns no entity-result cache — it is a pure dispatcher here.

        ``scope`` is the request's loader-instance table (``ResolveScope``);
        the executor creates one per ``execute_query`` and passes it down, so
        loader instances never outlive the request and page params are part
        of the instance identity (issue #164). Direct callers may omit it and
        get this Resolver's own scope.

        Paged detection uses ``rel_info.page_loader`` (not model metadata);
        paged values come from the ``paged_provider`` closure (specs/019,
        per-call). Local pagination is declared (order_by) — there is no
        global toggle (2026-11 contract).
        """
        if scope is None:
            scope = self._scope
        queue: list[_EntityFieldJob] = self._build_entity_field_jobs(
            parents, parent_entity, field_sel, paged_provider,
        )

        while queue:
            # Concurrent load all fields in this level
            load_results = await asyncio.gather(
                *(
                    self._load_entity_field(job, store, scope)
                    for job in queue
                )
            )

            # Build next level's jobs from loaded children
            next_jobs: list[_EntityFieldJob] = []
            for job, children in zip(queue, load_results, strict=True):
                next_jobs.extend(
                    self._build_entity_field_jobs(
                        children,
                        job.rel_info.target_entity,
                        job.child_sel,
                        paged_provider,
                    )
                )
            queue = next_jobs

    def _build_entity_field_jobs(
        self,
        parents: list,
        parent_entity: type[SQLModel],
        field_sel: FieldSelection,
        paged_provider: Callable[..., Any] | None = None,
    ) -> list[_EntityFieldJob]:
        """Extract relationship fields that need loading and build jobs."""
        if not parents or not field_sel.sub_fields:
            return []

        jobs: list[_EntityFieldJob] = []
        for field_name, child_sel in field_sel.sub_fields.items():
            rel_info = self._registry.get_relationship(parent_entity, field_name)
            if rel_info is None:
                continue

            # Coalesced (β): data already resolved by the owning service within
            # the parent fetch and preserved on the instance — no BFS job.
            if isinstance(rel_info, RemoteCoalescedRelationship):
                continue

            if not child_sel.sub_fields:
                continue

            # Paginated: use items sub-selection for deeper resolution
            effective_sel = child_sel
            if rel_info.is_paginated:
                items_sel = (
                    child_sel.sub_fields.get("items")
                    if child_sel.sub_fields
                    else None
                )
                # LOCAL page_loader only: the items sub-selection drives SQL
                # column pruning. A REMOTE_PAGED loader needs the FULL
                # selection (items + pagination + arguments) to build the
                # member query — replacing it here dropped the pagination
                # sub-selection and lost want_total_count (specs/021 GAP A).
                if (
                    items_sel
                    and items_sel.sub_fields
                    and not isinstance(rel_info, RemotePagedRelationship)
                ):
                    effective_sel = items_sel

            if not effective_sel.sub_fields:
                continue

            # Collect valid FK values
            fk_values = [getattr(p, rel_info.fk_field, None) for p in parents]
            valid_indices = [i for i, fk in enumerate(fk_values) if fk is not None]
            if not valid_indices:
                continue

            valid_parents = [parents[i] for i in valid_indices]
            # specs/019: paged params from the injected provider closure
            # (executor encapsulates gql args); Resolver doesn't read
            # field_sel.arguments here. None for non-paged / no provider.
            paged = None
            if (
                paged_provider is not None
                and rel_info.is_paginated
            ):
                paged = paged_provider(rel_info, field_sel, field_name)
            jobs.append(
                _EntityFieldJob(
                    parents=valid_parents,
                    parent_entity=parent_entity,
                    rel_info=rel_info,
                    child_sel=effective_sel,
                    paged=paged,
                )
            )
        return jobs

    async def _load_entity_field(
        self,
        job: _EntityFieldJob,
        store: Callable[[Any, str, Any], None],
        scope: ResolveScope | None = None,
    ) -> list:
        """Load a single field's relationship data and store results.

        Returns a flat list of all loaded child entities for the next BFS level.
        """
        scope = scope if scope is not None else self._scope
        if job.rel_info.is_paginated:
            return await self._load_entity_field_paginated(job, store, scope)
        return await self._load_entity_field_batch(job, store, scope)

    async def _load_entity_field_batch(
        self,
        job: _EntityFieldJob,
        store: Callable[[Any, str, Any], None],
        scope: ResolveScope | None = None,
    ) -> list:
        """Batch load a non-paginated relationship field."""
        from nexusx.loader.query_meta import (
            generate_query_meta_from_selection,
            generate_type_key_from_selection,
        )

        scope = scope if scope is not None else self._scope
        rel_info = job.rel_info
        child_sel = job.child_sel

        is_remote = isinstance(
            rel_info, (RemotePagedRelationship, RemotePlainRelationship)
        )
        is_paged_remote = isinstance(rel_info, RemotePagedRelationship)
        if is_paged_remote:
            # β paginated path: member's page_by_<key>_in root.
            results = await _dispatch_beta_remote(
                scope, self._registry, rel_info, job.parents, child_sel, paged=True,
            )
        elif is_remote:
            # β path: fetch the whole nested sub-tree (member resolves all).
            results = await _dispatch_beta_remote(
                scope, self._registry, rel_info, job.parents, child_sel,
            )
        else:
            # Build FK lookup from target entity's registered relationships
            target_rels = self._registry.get_relationships(rel_info.target_entity)
            fk_lookup = {name: info.fk_field for name, info in target_rels.items()}

            # type_key for split mode (ignored for identity in default mode)
            type_key = generate_type_key_from_selection(
                child_sel, rel_info.target_entity, fk_lookup=fk_lookup,
            )
            # _query_meta for SQL column pruning, attached when the scope
            # creates the instance (split: set; default: merge/union).
            meta = generate_query_meta_from_selection(
                child_sel, rel_info.target_entity, fk_lookup=fk_lookup,
            )
            loader = scope.plain(rel_info, type_key=type_key, query_meta=meta)
            if loader is None:
                return []  # coalesced: no loader (not expected on this path)

            fk_values = [getattr(p, rel_info.fk_field) for p in job.parents]
            results = await loader.load_many(fk_values)

        all_children: list = []
        for parent, result in zip(job.parents, results, strict=True):
            if isinstance(result, PaginatedPackage):
                # Paginated package — store whole, items to BFS.
                items = result.items
                store(parent, rel_info.name, result)
                all_children.extend(items)
            elif rel_info.is_list:
                items = result or []
                store(parent, rel_info.name, items)
                all_children.extend(items)
            else:
                store(parent, rel_info.name, result)
                if result is not None:
                    all_children.append(result)
        return all_children

    async def _load_entity_field_paginated(
        self,
        job: _EntityFieldJob,
        store: Callable[[Any, str, Any], None],
        scope: ResolveScope | None = None,
    ) -> list:
        """Load a paginated relationship field."""
        from nexusx.loader.query_meta import (
            generate_query_meta_from_selection,
            generate_type_key_from_selection,
        )

        scope = scope if scope is not None else self._scope
        rel_info = job.rel_info
        child_sel = job.child_sel
        paged = job.paged  # specs/019: effective Paged (default + gql merge via paged_provider)

        if isinstance(rel_info, RemotePagedRelationship):
            # β paginated path: the member's page_by_<key>_in root. The merged
            # Paged travels as page_params — NOT as PageLoadCommand objects,
            # which the remote loader can't unwrap (specs/021 GAP A: this
            # branch used to send commands and crash on the paged path).
            results = await _dispatch_beta_remote(
                scope, self._registry, rel_info, job.parents, child_sel,
                paged=True, page_params=paged,
            )
            all_children: list = []
            for parent, page_result in zip(job.parents, results, strict=True):
                store(parent, rel_info.name, page_result)
                if page_result and page_result.items:
                    all_children.extend(page_result.items)
            return all_children

        # page-size bounds stay on rel_info (applied as PageArgs boundary);
        # limit/offset/order/direction come from the merged Paged on the job.
        target_rels = self._registry.get_relationships(rel_info.target_entity)
        fk_lookup = {name: info.fk_field for name, info in target_rels.items()}

        type_key = generate_type_key_from_selection(
            child_sel, rel_info.target_entity, fk_lookup=fk_lookup,
        )
        meta = generate_query_meta_from_selection(
            child_sel, rel_info.target_entity, fk_lookup=fk_lookup,
        )

        fk_values = [getattr(p, rel_info.fk_field) for p in job.parents]
        # Volume intent is validated first (clear error), then the page loader
        # is fetched from the scope **keyed by the page params** — two windows
        # of the same relationship can never share one batch (issue #164).
        commands = _make_page_load_commands(rel_info, fk_values, paged)
        loader = scope.paged(rel_info, paged, type_key=type_key, query_meta=meta)
        results = await loader.load_many(commands)

        all_children: list = []
        for parent, page_result in zip(job.parents, results, strict=True):
            store(parent, rel_info.name, page_result)
            if page_result and page_result.items:
                all_children.extend(page_result.items)
        return all_children

    async def resolve(self, node: T) -> T:
        """Resolve a model tree: execute resolve_* and post_* methods.

        Args:
            node: A BaseModel instance, or list of BaseModel instances.

        Returns:
            The same node with all resolve_* and post_* fields populated.
        """
        # Resolver is NOT reentrant: per-call state (_node_collectors,
        # _loader_cache, the levels list inside _traverse) lives on self.
        # Two overlapping resolve() calls on the same instance would clobber
        # each other and surface as a cryptic KeyError. Detect and raise.
        if self._in_resolve:
            raise RuntimeError(
                'Resolver.resolve() is already running on this instance. '
                'A Resolver cannot be shared across concurrent resolve() '
                'calls — create a fresh Resolver per call.'
            )
        self._in_resolve = True
        try:
            # Resolver is request-scoped by convention: each resolve() starts a
            # fresh traversal with empty caches. Loader instances are this
            # Resolver's own request-scoped state (issue #164): reset the scope
            # instead of clearing the shared ErManager instance cache — a
            # concurrent GraphQL request on the same ErManager is unaffected.
            # Adopted (caller-supplied) instances survive the reset. Reusing a
            # Resolver instance across requests is supported but pays the
            # reset cost on every call. (issue #77 review)
            self._scope.reset()
            self._node_collectors.clear()
            self._loader_cache.clear()
            await self._traverse(node)
            return node
        finally:
            self._in_resolve = False
