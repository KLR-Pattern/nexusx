"""ResolveScope — the per-traversal loader-instance table (issue #164; 7.1 review A1).

Why this exists
---------------
An aiodataloader *instance* is request-scoped state: one batch queue, one
per-key cache, plus the per-call state attached to it (``_query_meta`` column
pruning; ``_remote_selection`` / ``_remote_page_params`` / ``_dto_page_params``
for federation). Before this module those instances lived in
``ErManager._loader_instances`` — a process-level singleton — and request code
called ``ErManager.clear_cache()`` to emulate a scope. Two loads of the same
paginated relationship with different page args could then share one instance
inside one aiodataloader tick and be merged into one batch: ``batch_load_fn``
applied the first command's window to both callers (#164).

What it does
------------
A ``ResolveScope`` is created by whoever runs a traversal — ``Resolver`` for the
Core API (one per Resolver instance), ``QueryExecutor.execute_query`` for
entity-first GraphQL (one per call) — and dies with it. It asks the registry
(``catalogue``) for relationship metadata and loader **classes** only; instances
never leave the scope. The identity of an instance is everything that must not
be mixed in one batch::

    (loader class, type_key, page params, selection structure)

so two page windows — or two remote sub-trees — can never share a batch queue
by construction, not by every call site remembering an optional argument.

Instance state is attached when the instance is created inside the scope and is
never written from outside it afterwards, so the ``set_*`` side-channel helpers
(``query_meta.set_query_meta``, ``remote_loader.set_remote_selection`` …) are no
longer used on production paths; they remain for direct callers of the
registry API.

``ErManager.get_loader`` / ``clear_cache`` (and the ``ComposedErManager``
counterparts) are kept as a process-scoped compatibility cache for callers that
fetch instances from the registry directly; no production path uses them.
"""

from __future__ import annotations

from typing import Any

from aiodataloader import DataLoader

from nexusx.loader import query_meta as _qm
from nexusx.loader.pagination import Paged
from nexusx.loader.registry import (
    LocalRelationship,
    RelationshipInfo,
    RemotePagedRelationship,
    plain_loader_of,
)


def page_loader_of(rel_info: RelationshipInfo) -> type[DataLoader[Any, Any]] | None:
    """The variant's page loader class; ``None`` for variants without one."""
    if isinstance(rel_info, (LocalRelationship, RemotePagedRelationship)):
        return rel_info.page_loader
    return None


def selection_key(selection: Any) -> str | None:
    """Structure-only key of a ``FieldSelection`` (sub-field names only).

    Two remote loads of the same relationship with different sub-trees must get
    different instances — each instance carries the selection it was created
    with. Names / aliases / arguments are excluded so caller page args never
    fragment instance identity beyond ``Paged.params_key()`` (which carries the
    args that matter). Mirrors ``response_builder._selection_structure_repr``.
    """
    if selection is None:
        return None
    return _structure(selection)


def _structure(sel: Any) -> str:
    sub = getattr(sel, "sub_fields", None) or {}
    if not sub:
        return ""
    return "{" + ",".join(f"{name}:{_structure(child)}" for name, child in sub.items()) + "}"


class ResolveScope:
    """Per-traversal loader instances. Created per request / per ``resolve()``.

    Args:
        catalogue: the read-only registry (``ErManager`` / ``ComposedErManager``)
            — consulted for relationship metadata and loader classes, never for
            instances. May be ``None`` for a Resolver that only uses
            ``Loader(<DataLoader subclass>)`` dependencies.
        split_by_type: column-pruning policy (formerly ``ErManager._split_mode`` /
            ``split_loader_by_type=True``): one instance per ``(class, type_key)``
            with its own ``_query_meta``. Off: one instance per class, query metas
            merged (union) across the request.
    """

    def __init__(self, catalogue: Any = None, *, split_by_type: bool = False) -> None:
        self._cat = catalogue
        self._split = split_by_type
        # (loader_cls, type_key, params_key, selection_key) -> instance
        self._instances: dict[tuple[Any, ...], DataLoader[Any, Any]] = {}
        # Caller-supplied instances (Resolver ``loader_instances=``): by reference,
        # owned by the caller, survive ``reset()``.
        self._adopted: dict[Any, DataLoader[Any, Any]] = {}

    @property
    def catalogue(self) -> Any:
        """The read-only registry this scope consults (may be ``None``)."""
        return self._cat

    @property
    def split_by_type(self) -> bool:
        return self._split

    # ── lifecycle ──────────────────────────────────────────────────

    def reset(self) -> None:
        """Drop every instance this scope created; keep adopted ones."""
        self._instances.clear()
        self._register_adopted()

    def adopt(self, instances: dict[Any, DataLoader[Any, Any]] | None) -> None:
        """Register caller-supplied instances (validated by the caller).

        An adopted instance answers every lookup of its class that does not
        carry page params / a selection — the caller owns its lifecycle.
        """
        if instances:
            self._adopted.update(instances)
            self._register_adopted()

    def _register_adopted(self) -> None:
        for loader_cls, inst in self._adopted.items():
            self._instances[(loader_cls, None, None, None)] = inst

    def instances(self) -> dict[tuple[Any, ...], DataLoader[Any, Any]]:
        """Read-only view of the instance table (diagnostics / tests)."""
        return dict(self._instances)

    # ── the one place instances are created ───────────────────────

    def instance(
        self,
        loader_cls: type[DataLoader[Any, Any]],
        *,
        type_key: frozenset[str] | None = None,
        params_key: tuple[Any, ...] | None = None,
        selection_key: str | None = None,
    ) -> DataLoader[Any, Any]:
        """Get or create the instance for exactly this identity.

        Identity is ``(class, type_key, params_key, selection_key)``. Without
        ``split_by_type`` and without params / selection, ``type_key`` is dropped
        so plain loaders of one class share an instance within the request (the
        historical default-mode behaviour). Page params and selection structure
        are **always** part of the identity.
        """
        split = self._split or params_key is not None or selection_key is not None
        key = (loader_cls, type_key if split else None, params_key, selection_key)
        inst = self._instances.get(key)
        if inst is None:
            inst = self._instances[key] = loader_cls()
        return inst

    def attach(self, inst: DataLoader[Any, Any], state: dict[str, Any]) -> None:
        """Attach construction-time state to an instance (``_remote_selection`` …).

        Idempotent for an identity that already exists: the same key implies the
        same state, so re-attaching is a no-op in effect.
        """
        for attr, value in state.items():
            setattr(inst, attr, value)

    def apply_query_meta(
        self, inst: DataLoader[Any, Any], meta: Any, *, overwrite: bool,
    ) -> None:
        """Column-pruning meta for a freshly fetched instance.

        Split mode (or an explicit ``overwrite``): set — the instance is
        dedicated to one projection. Default mode: merge (union) — one instance
        serves every projection of the class within this request.
        """
        if overwrite or getattr(inst, "_query_meta", None) is None:
            _qm.set_query_meta(inst, meta)
        else:
            _qm.merge_query_meta(inst, meta)

    # ── typed entry points (one per kind of loader) ───────────────

    def plain(
        self,
        rel_info: RelationshipInfo,
        *,
        type_key: frozenset[str] | None = None,
        query_meta: Any = None,
        overwrite_meta: bool = False,
    ) -> DataLoader[Any, Any] | None:
        """The non-paged loader of a relationship. ``None`` for coalesced
        relationships (resolved inside the owning service's nested fetch)."""
        loader_cls = plain_loader_of(rel_info)
        if loader_cls is None:
            return None
        inst = self.instance(loader_cls, type_key=type_key)
        if query_meta:
            self.apply_query_meta(inst, query_meta, overwrite=overwrite_meta)
        return inst

    def paged(
        self,
        rel_info: RelationshipInfo,
        paged: Paged,
        *,
        type_key: frozenset[str] | None = None,
        query_meta: Any = None,
        overwrite_meta: bool = False,
    ) -> DataLoader[Any, Any]:
        """The page loader of a relationship, **keyed by its page params**.

        ``paged`` is required: there is no way to fetch a page loader without
        volume intent, and two different windows can never share a batch.
        """
        loader_cls = page_loader_of(rel_info)
        if loader_cls is None:
            raise TypeError(
                f"relationship {rel_info.name!r} has no page loader "
                f"(is_paginated={rel_info.is_paginated!r})"
            )
        inst = self.instance(loader_cls, type_key=type_key, params_key=paged.params_key())
        if query_meta:
            self.apply_query_meta(inst, query_meta, overwrite=overwrite_meta or self._split)
        return inst

    def by_class(
        self,
        loader_cls: type[DataLoader[Any, Any]],
        *,
        type_key: frozenset[str] | None = None,
        params_key: tuple[Any, ...] | None = None,
        state: dict[str, Any] | None = None,
    ) -> DataLoader[Any, Any]:
        """An instance of an explicit loader class (``Loader(Cls)``, γ DTO loaders)."""
        inst = self.instance(loader_cls, type_key=type_key, params_key=params_key)
        if state:
            self.attach(inst, state)
        return inst

    def remote(
        self,
        loader_cls: type[DataLoader[Any, Any]],
        *,
        selection: Any,
        page_params: Paged | None,
        type_key: frozenset[str] | None = None,
    ) -> DataLoader[Any, Any]:
        """A federation loader bound to one selection + page params.

        The selection and params are attached when the instance is created and
        are part of its identity: different sub-trees or windows never share an
        instance, so no later ``set_*`` can overwrite another caller's state.
        """
        inst = self.instance(
            loader_cls,
            type_key=type_key,
            params_key=page_params.params_key() if page_params is not None else None,
            selection_key=selection_key(selection),
        )
        self.attach(
            inst, {"_remote_selection": selection, "_remote_page_params": page_params},
        )
        return inst
