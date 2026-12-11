"""RemoteLoader — fetch multi-level nested data from a mounted nexusx service.

A DataLoader whose ``batch_load_fn`` issues ONE GraphQL query per mounted
service per traversal, requesting the multi-level nested subtree. The mounted
service resolves its own composed subgraph with its own executor and returns
shaped data; the mounter only stitches at service boundaries (no per-level
flat fetching → no network-level N+1).

The FieldSelection and merged page params for a load are attached to the
loader instance when the request's ``ResolveScope`` creates it
(``ResolveScope.remote``) — the instance's identity includes the selection
structure and the page params, so two different sub-trees or windows never
share a batch queue (issue #164). The ``set_remote_selection`` /
``set_remote_page_params`` / ``set_dto_page_params`` helpers remain for callers
that build loader instances themselves.
"""

from __future__ import annotations

import json
import types
import typing
import uuid
from typing import Any, cast

from aiodataloader import DataLoader
from pydantic import BaseModel

from nexusx.federation.transport import FederationTransport
from nexusx.utils.type_utils import coerce_to_dict


class RemoteQueryError(RuntimeError):
    """A remote gql query returned errors or an unexpected response shape.

    Attributes:
        typename: The remote type that was queried.
        gql_errors: The raw errors list from the remote response.
    """

    def __init__(self, typename: str, gql_errors: Any) -> None:
        self.typename = typename
        self.gql_errors = gql_errors
        super().__init__(
            f"Remote {typename} query failed: {gql_errors}"
        )


def set_remote_selection(loader: Any, selection: Any) -> None:
    """Stash a FieldSelection onto a loader instance (side-channel).

    Compatibility helper for callers that create loader instances themselves;
    request paths attach the selection at construction through
    ``ResolveScope.remote``.
    """
    loader._remote_selection = selection


def set_remote_page_params(loader: Any, params: Any) -> None:
    """Set per-call page params on a β entity RemoteLoader (side-channel).

    Compatibility helper for callers that create loader instances themselves.
    Request paths attach the merged ``Paged`` at construction through
    ``ResolveScope.remote`` (``_remote_page_params``), where the page params are
    also part of the instance identity — distinct params get distinct
    instances/batches by construction.
    """
    loader._remote_page_params = params


def paged_from_selection(selection: Any) -> Any:
    """Resolve a β selection's raw ``arguments`` into a ``Paged`` (mindmap #14 ①).

    The SINGLE dispatch-layer read of raw pagination args: ``fetch_remote_
    subtree`` calls this once when no merged ``Paged`` arrived (the non-
    paged path). The loader itself never re-reads raw args —
    the former in-loader GAP B fallback was a second parse of the same
    intent on a second layer.
    """
    from nexusx.loader.pagination import Paged, _PagedOverride

    args = getattr(selection, "arguments", None) or {}
    ov = _PagedOverride.from_dict(args)
    if ov is None:
        return Paged()
    return Paged(
        limit=ov.limit,
        offset=ov.offset if ov.offset is not None else 0,
        order=ov.order,
        direction=ov.direction,
        fetch_all=ov.fetch_all,
    )


def paged_wire_params(p: Any) -> dict[str, Any]:
    """A ``Paged`` in wire-ready dict form (mindmap #14 ③).

    The single Paged → wire-fields mapping consumed by BOTH wire codecs:
    the β gql renderer stringifies these into ``k: v`` argument pairs, the γ
    JSON body serializes the dict as-is. Adding a pagination param (e.g. a
    future cursor) = one field here plus its formatting per codec — not a
    hunt through every sender. ``offset`` rides along whenever pagination
    is active; ``None`` fields are omitted (member defaults apply).
    """
    out: dict[str, Any] = {}
    if p.order is not None:
        out["order"] = p.order
    if p.direction is not None:
        out["direction"] = p.direction
    if p.limit is not None:
        out["limit"] = p.limit
    out["offset"] = p.offset
    # 2026-11 contract: fetchAll rides the wire additively (member roots
    # treat it as an override — literal wins). The β mounter drains via its
    # own loop instead, so this mostly serves the γ JSON codec (whose wire
    # response carries no has_more, making a mounter-side drain impossible).
    if getattr(p, "fetch_all", False):
        out["fetchAll"] = True
    return out


async def fetch_remote_subtree(
    *,
    scope: Any = None,
    registry: Any = None,
    rel_info: Any,
    parents: list[Any],
    selection: Any,
    paged: bool = False,
    page_params: Any = None,
) -> list[Any]:
    """Fetch a β entity-federation sub-tree (entity-first gql + Resolver entity dispatch).

    ONE nested gql to ``rel_info``'s owning service, returning target instances —
    with the whole sub-tree populated by the member — aligned to ``parents``.

    β-only (entity federation): consumed exclusively by the Resolver's
    entity-field dispatch (specs/018 US3) — both the entity-first gql BFS
    (``Resolver._bfs_dispatch_entity_fields``) and the UseCase auto-load path
    (``Resolver._batch_auto_load``) for ``REMOTE_PLAIN`` / ``REMOTE_PAGED``
    entity relationships. The gql executor used to call this directly; US3
    collapsed that into the Resolver so β federation fetch lives alongside γ.

    NOT used by γ DTO federation — that path has its own primitive,
    ``prepare_dto_loader`` (one JSON POST to the member's ``/nexusx/dto-batch``).

    Args:
        scope: the request's ``ResolveScope`` — owns the loader instances.
            Production callers always pass it.
        registry: compatibility for direct callers that have no scope: a
            single-use ``ResolveScope`` is created over it (one instance per
            call, no batching across calls).
        rel_info: the RelationshipInfo for the (non-coalesced) service-boundary
            relationship. Its ``fk_field``/``target_entity`` drive the fetch.
        parents: the source instances whose ``fk_field`` values key the fetch.
        selection: a FieldSelection over ``rel_info.target_entity`` describing the
            nested sub-tree to request. The member resolves everything under it
            (local edges + further cross-service hops).
        paged: when True, drive ``rel_info.page_loader`` (member
            ``page_by_<key>_in``, per-key ``{items, pagination}``); otherwise
            ``rel_info.loader`` (member ``by_<key>_in``, flat list).
    """
    from nexusx.loader.query_meta import generate_type_key_from_selection

    if scope is None:
        # Direct caller without a scope: one single-use scope per call.
        from nexusx.loader.scope import ResolveScope

        scope = ResolveScope(registry)
    registry = scope.catalogue

    # type_key from the selection so distinct selections get distinct loader
    # instances; the scope keys the instance by (type_key, page params,
    # selection structure), which isolates _remote_selection per sub-tree
    # (prevents races when two concurrent groups query the same remote rel
    # differently).
    loader_cls = rel_info.page_loader if paged else rel_info.loader
    target_rels = registry.get_relationships(rel_info.target_entity)
    fk_lookup = {name: info.fk_field for name, info in target_rels.items()}
    type_key = generate_type_key_from_selection(
        selection, rel_info.target_entity, fk_lookup=fk_lookup,
    )
    # Mindmap #14 修复④ (defect 1): REMOTE_PAGED selections are wrapped in
    # {items, pagination} — neither key is a target-entity field, so type_key
    # is ALWAYS None there and force_split never fires: concurrent loads with
    # different limits shared ONE instance and overwrote each other's
    # _remote_page_params. The existing per-params split (params_key — the
    # same mechanism the γ path already uses) isolates them; identical params
    # still share an instance, so batching is preserved.
    #
    # Mindmap #14 修复①: when no merged Paged arrived (the non-
    # paged path), resolve the raw selection args ONCE here —
    # the dispatch layer — so the loader never re-parses raw args (the
    # former GAP B in-loader fallback). Resolved params also join the split
    # key, so fallback-args isolation matches the merged-params isolation.
    if page_params is None:
        page_params = paged_from_selection(selection)
    # Mindmap #14 ⑤ (defect 5): clamp at the dispatch layer via the single
    # Paged.clamp — the bound used to exist only on the local PageArgs path,
    # so federation limits (e.g. limit=100000 vs a declared max of 100) were
    # forwarded to the member unclamped.
    page_params = page_params.clamp(getattr(rel_info, "max_page_size", None))
    # The scope attaches the selection and the merged Paged (executor's
    # paged_provider, or the dispatch-layer fallback above) when it creates the
    # instance; batch_load_fn reads those instead of raw
    # selection.arguments (specs/021 GAP A). Different params or sub-trees →
    # different instances → different batches.
    loader = scope.remote(
        loader_cls,
        selection=selection,
        page_params=page_params,
        type_key=type_key,
    )
    fk_values = [getattr(p, rel_info.fk_field) for p in parents]
    return cast("list[Any]", await loader.load_many(fk_values))


def prepare_dto_loader(
    *,
    dto_loader_cls: Any,
    params_key: tuple | None = None,
    page_params: Any = None,
    scope: Any = None,
    registry: Any = None,
) -> Any:
    """Prepare the γ DTO-federation loader (Core API / UseCase mode).

    γ counterpart to ``fetch_remote_subtree`` (β) — but NOT symmetric: β
    dispatch batch-loads synchronously (``fetch_remote_subtree`` calls
    ``load_many`` and returns the children, because entity BFS needs them for
    the next level), while this primitive prepares the loader and returns it
    WITHOUT loading — the actual load is driven later by the Resolver
    traversal (a ``resolve_`` method's per-node load, or ``_batch_auto_load``'s
    batch). The name ``prepare_dto_loader`` (not ``fetch_dto_subtree``) reflects
    that asymmetry. Encapsulates the γ-specific per-params loader prep
    (specs/018 US4 / T022-T024).

    Args:
        dto_loader_cls: the γ DTO RemoteLoader class (from
            ``create_dto_remote_loader``), resolved upstream via
            ``ErManager.get_dto_loader``.
        params_key: per-params identity (different page params → different
            instance → different batch).
        page_params: a ``Paged`` (or None). Attached to the instance when the
            scope creates it (``_dto_page_params``), overriding the create-time
            closure; None ⇒ member full-fetches (back-compat).
        scope: the request's ``ResolveScope`` (production callers).
        registry: compatibility for direct callers — a single-use scope is
            created over it.

    Returns:
        A prepared DataLoader instance; the caller loads from it.
    """
    if scope is None:
        from nexusx.loader.scope import ResolveScope

        scope = ResolveScope(registry)
    state = {"_dto_page_params": page_params} if page_params is not None else None
    return scope.by_class(dto_loader_cls, params_key=params_key, state=state)


def _render_value(v: Any) -> str:
    """Render a Python value as a GraphQL literal."""
    if isinstance(v, str):
        return json.dumps(v)
    if isinstance(v, bool):
        return "true" if v else "false"
    if v is None:
        return "null"
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_render_value(x) for x in v) + "]"
    if isinstance(v, uuid.UUID):
        return json.dumps(str(v))
    return str(v)


def _normalize_join_key(v: Any) -> Any:
    """Coerce a LOCAL join key into the wire form the remote echoes back.

    Symmetric with outbound ``_render_value``: UUID travels as a string over
    JSON, so the member's response carries the join key as a plain string.
    Without this, a local ``UUID`` key would miss a string-keyed bucket
    (``UUID("x") != "x"``) and silently resolve to ``None``/``[]``. int/str/bool
    already match their JSON form and pass through unchanged.

    Decimal is NOT a supported join-key type — rejected at ``federate()``
    validation (``_SUPPORTED_JOIN_TYPES``); only UUID needs normalization here.
    """
    if isinstance(v, uuid.UUID):
        return str(v)
    return v


def _is_scalar_annotation(ann: Any) -> bool:
    """True if a model field annotation is a scalar (safe as a gql leaf).

    Relationship fields on a materialized remote type — to-one (``Target | None``),
    to-many (``list[Target] | None``), and paginated (``Any | None``) — need a
    sub-selection. The default fallback selection must exclude them, or the
    rendered gql selects them as leaf scalars and the member rejects the query.
    """
    from pydantic import BaseModel as _BM

    origin = typing.get_origin(ann)
    args = typing.get_args(ann)
    # Peel Optional (X | None) — keep only the non-None arm.
    if origin in (typing.Union, types.UnionType):
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) != 1:
            return False
        ann = non_none[0]
        origin = typing.get_origin(ann)
        args = typing.get_args(ann)
    if ann is typing.Any:
        return False
    if origin is list:
        elem = args[0] if args else None
        return not (isinstance(elem, type) and issubclass(elem, _BM))
    if isinstance(ann, type) and issubclass(ann, _BM):
        return False
    return True


def _render_keys(keys: list[Any]) -> str:
    return "[" + ", ".join(_render_value(k) for k in keys) + "]"


def _render_arguments(selection: Any) -> str:
    args = getattr(selection, "arguments", None) or {}
    if not args:
        return ""
    rendered = ", ".join(f"{key}: {_render_value(value)}" for key, value in args.items())
    return f"({rendered})"


def _wire_render_name(fname: str, child: Any) -> str:
    """Field name to put on the member-bound wire for one selection node.

    specs/023 US4: aliased nodes render their ORIGINAL field name
    (``child.name``, captured by the parser) — dict keys are response keys
    (``alias or name``) since 023 and aliases must not leak onto the wire.
    Un-aliased nodes render the key: hand-built trees (e.g.
    ``Resolver._build_nested_selection``) reuse ``name`` to carry the target
    TYPE name, so only alias presence gates the substitution.
    """
    if getattr(child, "alias", None) is not None and getattr(child, "name", None):
        return child.name
    return fname


def _render_selection(sel: Any, indent: int = 6) -> str:
    """Render a FieldSelection subtree as a GraphQL selection set.

    Recurses into nested selections so the mounted service resolves its own
    subgraph (multi-hop). Dotted-name targets are never used here — only bare
    field names appear, matching the mounted service's (un-prefixed) schema.

    specs/023 US4: aliased nodes render from ``child.name`` (the original
    field name the parser captured), never from the dict key — since 023 the
    sub_fields keys are response keys (``alias or name``) and aliases must
    not leak onto the member-bound wire. Nodes WITHOUT an alias always render
    the key: hand-built trees (e.g. ``Resolver._build_nested_selection``)
    reuse ``name`` to carry the target TYPE name, not the field name.
    """
    pad = " " * indent
    lines: list[str] = []
    sub_fields = getattr(sel, "sub_fields", None) or {}
    for fname, child in sub_fields.items():
        render_name = _wire_render_name(fname, child)
        child_sub = getattr(child, "sub_fields", None) or {}
        arg_str = _render_arguments(child)
        if child_sub:
            lines.append(f"{pad}{render_name}{arg_str} {{")
            lines.append(_render_selection(child, indent + 2))
            lines.append(f"{pad}}}")
        else:
            lines.append(f"{pad}{render_name}{arg_str}")
    return "\n".join(lines)


def build_gql_query(
    *,
    typename: str,
    entry: str,
    arg_name: str,
    keys: list[Any],
    selection: Any,
    join_remote: str,
) -> str:
    """Construct the nested GraphQL query document."""
    # Field set: client selection (if any) plus the join key (needed for align).
    # specs/023 US4: aliased nodes render their ORIGINAL field name
    # (``child.name``, captured by the parser) — dict keys are response keys
    # (``alias or name``) since 023 and aliases must not leak onto the wire.
    # Un-aliased nodes render the key: hand-built trees (Resolver) reuse
    # ``name`` for the target TYPE name, so only alias presence gates this.
    sub_fields = getattr(selection, "sub_fields", None) or {}
    entries: list[tuple[str, Any]] = [
        (_wire_render_name(fname, child), child)
        for fname, child in sub_fields.items()
    ]
    rendered = [name for name, _ in entries]
    if join_remote not in rendered:
        entries.append((join_remote, None))

    pad = "  "
    body_lines: list[str] = []
    for render_name, child in entries:
        child_sub = getattr(child, "sub_fields", None) if child else None
        arg_str = _render_arguments(child) if child is not None else ""
        if child_sub:
            body_lines.append(f"{pad*2}{render_name}{arg_str} {{")
            body_lines.append(_render_selection(child, 6))
            body_lines.append(f"{pad*2}}}")
        else:
            body_lines.append(f"{pad*2}{render_name}{arg_str}")

    keys_lit = _render_keys(keys)
    return (
        f"query {{\n"
        f"{pad}{typename} {{\n"
        f"{pad*2}{entry}({arg_name}: {keys_lit}) {{\n"
        + "\n".join(body_lines)
        + f"\n{pad*2}}}\n"
        f"{pad}}}\n"
        f"}}"
    )




def _align_by_join_key(
    rows: list[Any],
    keys: list[Any],
    join_remote: str,
    is_list: bool,
    target_cls: type[BaseModel],
) -> list[Any]:
    """Bucket resolved rows by join key and align to the input key order.

    Shared by the β entity RemoteLoader (member returns ER rows) and the γ DTO
    RemoteLoader (member returns resolved DTO trees). Both validate each row
    into ``target_cls``; the only difference is upstream (gql vs JSON), not here.
    Missing keys yield ``[]`` (to-many) or ``None`` (to-one).
    """
    buckets: dict[Any, list[Any]] = {}
    for row in rows:
        row_d = coerce_to_dict(row, mode="json")
        if not isinstance(row_d, dict):
            raise RemoteQueryError(
                join_remote,
                [{
                    "message": (
                        f"Expected rows in the batch response to be objects, "
                        f"got {type(row).__name__}"
                    )
                }],
            )
        if join_remote not in row_d:
            raise RemoteQueryError(
                join_remote,
                [{
                    "message": (
                        f"Batch response row is missing required join key "
                        f"{join_remote!r}"
                    )
                }],
            )
        k = _normalize_join_key(row_d[join_remote])
        buckets.setdefault(k, []).append(row_d)

    aligned: list[Any] = []
    for key in keys:
        matches = buckets.get(_normalize_join_key(key), [])
        if is_list:
            aligned.append([target_cls.model_validate(r) for r in matches])
        else:
            aligned.append(target_cls.model_validate(matches[0]) if matches else None)
    return aligned


def _unwrap_gql_response(
    resp: Any,
    typename: str,
    entry: str,
) -> list[Any]:
    """Validate the ``{data: {Typename: {entry: [...]}}}`` envelope; return list.

    Shared by the entity RemoteLoader (rows) and the paginated RemoteLoader
    (packages). Both expect the gql batch root to return a list under
    ``data.<typename>.<entry>``; this returns that list, raising
    ``RemoteQueryError`` on any shape divergence (non-object resp, gql errors,
    missing data/typename/entry, non-list entry).
    """
    if not isinstance(resp, dict):
        raise RemoteQueryError(
            typename,
            [{"message": f"Expected object response, got {type(resp).__name__}"}],
        )
    if resp.get("errors"):
        raise RemoteQueryError(typename, resp["errors"])
    data = resp.get("data")
    if not isinstance(data, dict):
        raise RemoteQueryError(
            typename,
            [{"message": "Response is missing an object-valued 'data' field"}],
        )
    type_group = data.get(typename)
    if not isinstance(type_group, dict):
        raise RemoteQueryError(
            typename,
            [{"message": f"Response is missing data.{typename}"}],
        )
    if entry not in type_group:
        raise RemoteQueryError(
            typename,
            [{"message": f"Response is missing data.{typename}.{entry}"}],
        )
    items = type_group[entry]
    if not isinstance(items, list):
        raise RemoteQueryError(
            typename,
            [{
                "message": (
                    f"Expected data.{typename}.{entry} to be a list, "
                    f"got {type(items).__name__}"
                )
            }],
        )
    return items


def create_remote_loader(
    *,
    typename: str,
    join_remote: str,
    endpoint: str,
    target_cls: type[BaseModel],
    transport: FederationTransport,
    is_list: bool,
    arg_name: str,
) -> type[DataLoader]:  # type: ignore[type-arg]
    """Build a DataLoader subclass that fetches from a mounted service.

    Config (typename / join key / endpoint / target class / transport) is baked
    into the class — same pattern as ErManager's ``_CustomLoader``.

    Args:
        arg_name: The GraphQL argument name the member's ``by_<join_remote>_in``
            root expects. Required: ``federate()`` validates this against the
            member's introspection contract (``BatchRoot.arg_name``) at mount
            time and rejects empty values, so the loader never falls back to a
            naming convention.
    """
    entry = f"by_{join_remote}_in"
    gql_url = endpoint.rstrip("/") + "/graphql"

    class _RemoteLoader(DataLoader):  # type: ignore[type-arg]
        async def batch_load_fn(self, keys: list[Any]) -> list[Any]:
            selection = getattr(self, "_remote_selection", None)
            if selection is None:
                # Default selection: scalar fields only. Relationship fields
                # (to-one / to-many / paginated) need a sub-selection and would
                # make the member reject the query.
                from nexusx.query_parser import FieldSelection

                selection = FieldSelection(
                    name=typename,
                    sub_fields={
                        fname: FieldSelection(name=fname)
                        for fname, fi in target_cls.model_fields.items()
                        if _is_scalar_annotation(fi.annotation)
                    },
                )
            query = build_gql_query(
                typename=typename,
                entry=entry,
                arg_name=arg_name,
                keys=list(keys),
                selection=selection,
                join_remote=join_remote,
            )
            resp = await transport.post_json(gql_url, {"query": query})
            group = _unwrap_gql_response(resp, typename, entry)
            return _align_by_join_key(
                rows=list(group),
                keys=list(keys),
                join_remote=join_remote,
                is_list=is_list,
                target_cls=target_cls,
            )

    _RemoteLoader.__name__ = f"RemoteLoader_{typename}_{join_remote}"
    _RemoteLoader.__qualname__ = _RemoteLoader.__name__
    return _RemoteLoader


def set_dto_page_params(loader: Any, params: Any) -> None:
    """Set per-call page params on a DTO RemoteLoader instance (side-channel).

    Compatibility helper for callers that create loader instances themselves.
    Request paths attach the params at construction through
    ``ResolveScope.by_class(state=...)`` / ``prepare_dto_loader``.
    """
    loader._dto_page_params = params


def create_dto_remote_loader(
    *,
    typename: str,
    join_key: str,
    endpoint: str,
    target_cls: type[BaseModel],
    transport: FederationTransport,
    is_list: bool,
) -> type[DataLoader]:  # type: ignore[type-arg]
    """Build a DataLoader that fetches resolved DTO trees from a member (specs/016).

    γ-path counterpart to ``create_remote_loader``: instead of a gql nested query
    over ER rows, it POSTs a small JSON body to the member's dedicated
    ``/nexusx/dto-batch`` endpoint. The member runs its Resolver there and
    returns an already-resolved DTO tree (a flat list of dicts); the mounter
    only validates each dict into ``target_cls`` — no ``_orm_to_dto`` projection,
    because the member owns the business logic and the data is finished.

    One HTTP call per mounted DTO per γ traversal; batching across parents is the
    DataLoader's job (N+1-proof), same as the entity loader. Selection is the
    member's concern (self-contained DTO), so — unlike the entity loader — there
    is no ``_remote_selection`` side-channel: the mounter asks for the DTO and
    gets the whole resolved tree back.
    """
    url = endpoint.rstrip("/") + "/nexusx/dto-batch"

    class _DtoRemoteLoader(DataLoader):  # type: ignore[type-arg]
        async def batch_load_fn(self, keys: list[Any]) -> list[Any]:
            # Normalize keys into their JSON wire form BEFORE posting.
            # ``post_json`` serializes via standard ``json.dumps``, which rejects
            # non-native types (UUID/Decimal/datetime) — a UUID-PK parent would
            # otherwise raise ``TypeError: Object of type UUID is not JSON
            # serializable`` mid-traversal. β's gql path renders keys via
            # ``_render_value``; γ's JSON path normalizes here, symmetric with
            # ``_normalize_join_key`` applied on the response-alignment side.
            wire_keys = [_normalize_join_key(k) for k in keys]
            body: dict[str, Any] = {
                "dto": typename, "join_key": join_key, "keys": wire_keys,
            }
            # Page params: the merged Paged side-channelled by
            # prepare_dto_loader — the SINGLE merge already happened upstream
            # (Resolver._merge_paged; mindmap #14 ②). The create-time closure
            # defaults and their eff_* merge chain are gone: the only caller
            # never passed them. No side-channel ⇒ member full-fetches
            # (back-compat).
            p = getattr(self, "_dto_page_params", None)
            if p is not None:
                body.update(paged_wire_params(p))
                # γ member root takes a snake_case ``fetch_all`` parameter;
                # the wire dict carries the camelCase form (SDL-canonical).
                if "fetchAll" in body:
                    body["fetch_all"] = body.pop("fetchAll")
            resp = await transport.post_json(url, body)
            if not isinstance(resp, dict):
                raise RemoteQueryError(
                    typename,
                    [{"message": f"Expected object response, got {type(resp).__name__}"}],
                )
            if resp.get("errors"):
                raise RemoteQueryError(typename, resp["errors"])
            data = resp.get("data")
            if not isinstance(data, list):
                raise RemoteQueryError(
                    typename,
                    [{
                        "message": (
                            f"DTO batch response for {typename!r} is missing a "
                            f"list-valued 'data' field (got {type(data).__name__})"
                        )
                    }],
                )
            return _align_by_join_key(
                rows=data,
                keys=list(keys),
                join_remote=join_key,
                is_list=is_list,
                target_cls=target_cls,
            )

    _DtoRemoteLoader.__name__ = f"DtoRemoteLoader_{typename}_{join_key}"
    _DtoRemoteLoader.__qualname__ = _DtoRemoteLoader.__name__
    return _DtoRemoteLoader


def build_paginated_gql_query(
    *,
    typename: str,
    entry: str,
    arg_name: str,
    join_remote: str,
    keys: list[Any],
    items_sel: Any,
    order: str,
    direction: str | None = None,
    limit: int | None = None,
    offset: int = 0,
    want_total_count: bool = True,
) -> str:
    """Construct the paginated GraphQL query document.

    ``order`` is always sent (the caller resolves the member default when the
    query omits it); ``direction`` is sent only when the caller supplied one —
    otherwise the member applies the profile's default direction. Both are bare
    GraphQL enum literals (never quoted strings): ``order: HIGHEST_RATING``,
    ``direction: DESC``. specs/014.
    """
    keys_lit = _render_keys(keys)
    args = [f"{arg_name}: {keys_lit}"]
    if limit is not None:
        args.append(f"limit: {_render_value(limit)}")
    args.append(f"offset: {_render_value(offset)}")
    args.append(f"order: {order}")
    if direction is not None:
        args.append(f"direction: {direction}")
    items_body = _render_selection(items_sel, indent=6)
    pag_lines = ["      has_more"]
    if want_total_count:
        pag_lines.append("      total_count")
    pagination_body = "\n".join(pag_lines)
    return (
        f"query {{\n"
        f"  {typename} {{\n"
        f"    {entry}({', '.join(args)}) {{\n"
        f"      {join_remote}\n"
        f"      items {{\n{items_body}\n      }}\n"
        f"      pagination {{\n{pagination_body}\n      }}\n"
        f"    }}\n"
        f"  }}\n"
        f"}}"
    )


def create_paginated_remote_loader(
    *,
    typename: str,
    join_remote: str,
    endpoint: str,
    target_cls: type[BaseModel],
    transport: FederationTransport,
    arg_name: str,
    default_order: str,
) -> type[DataLoader]:  # type: ignore[type-arg]
    """Build a DataLoader that fetches a paginated sub-tree from a mounted service.

    Emits one ``page_by_<join_remote>_in`` gql carrying batch-level
    ``limit``/``offset`` plus the caller-chosen ``order``/``direction`` (read
    from the selection arguments at query time — NOT baked at federate time),
    then aligns the per-key packages into ``{items, pagination}`` per parent.

    ``default_order`` is the member's default profile (from
    ``BatchPageCapability.default_order``); it is sent only when the caller
    omits ``order``. specs/014.
    """

    entry = f"page_by_{join_remote}_in"
    gql_url = endpoint.rstrip("/") + "/graphql"

    class _PaginatedRemoteLoader(DataLoader):  # type: ignore[type-arg]
        async def batch_load_fn(self, keys: list[Any]) -> list[Any]:
            selection = getattr(self, "_remote_selection", None)
            items_sel = None
            want_tc = True
            if selection is not None:
                sub = getattr(selection, "sub_fields", None) or {}
                items_sel = sub.get("items")
                pag_field = sub.get("pagination")
                pag_sub = (
                    getattr(pag_field, "sub_fields", None) or {}
                    if pag_field else {}
                )
                want_tc = "total_count" in pag_sub
            if items_sel is None:
                from nexusx.query_parser import FieldSelection

                items_sel = FieldSelection(
                    name=typename,
                    sub_fields={
                        fname: FieldSelection(name=fname)
                        for fname, fi in target_cls.model_fields.items()
                        if _is_scalar_annotation(fi.annotation)
                    },
                )
            # Caller params: the Paged side-channelled by fetch_remote_subtree
            # (merged params on the paged path, or the dispatch-
            # layer fallback resolved from raw args — mindmap #14 ①). The
            # loader itself NEVER re-reads raw selection.arguments: the
            # former GAP B in-loader fallback was a second parse of the same
            # intent on a second layer.
            from nexusx.loader.pagination import (
                MAX_FETCH_ALL,
                REMOTE_FETCH_ALL_CHUNK,
                Paged,
                PaginatedPackage,
                Pagination,
            )

            p = getattr(self, "_remote_page_params", None) or Paged()
            # 2026-11 contract: volume intent is mandatory — there is no
            # default page size (the old limit=None remote full-fetch died
            # with it). Enforce mounter-side so the member never receives an
            # intent-less paginated request.
            if p.limit is None and not p.fetch_all:
                raise ValueError(
                    f"{typename}.{join_remote}: pagination intent is required "
                    "— provide `limit` or `fetchAll: true` on the relationship "
                    "field; there is no default page size"
                )
            expected_keys = {_normalize_join_key(key) for key in keys}

            def _parse_packages(packages: list[Any]) -> dict[Any, Any]:
                """Validate one member page into per-key package dicts."""
                page_buckets: dict[Any, Any] = {}
                for pkg in packages:
                    pkg_d = coerce_to_dict(pkg, mode="json")
                    if not isinstance(pkg_d, dict):
                        raise RemoteQueryError(
                            typename,
                            [{"message": f"Expected packages in {entry} to be objects"}],
                        )
                    if join_remote not in pkg_d:
                        raise RemoteQueryError(
                            typename,
                            [{"message": f"Package in {entry} is missing {join_remote!r}"}],
                        )
                    fk = _normalize_join_key(pkg_d[join_remote])
                    if fk not in expected_keys:
                        raise RemoteQueryError(
                            typename,
                            [{"message": f"Package in {entry} has unexpected key {fk!r}"}],
                        )
                    if fk in page_buckets:
                        raise RemoteQueryError(
                            typename,
                            [{"message": f"Package in {entry} repeats key {fk!r}"}],
                        )
                    items = pkg_d.get("items")
                    if not isinstance(items, list):
                        raise RemoteQueryError(
                            typename,
                            [{"message": f"Package {fk!r} has non-list 'items'"}],
                        )
                    pagination = pkg_d.get("pagination")
                    if not isinstance(pagination, dict):
                        raise RemoteQueryError(
                            typename,
                            [{"message": f"Package {fk!r} has non-object 'pagination'"}],
                        )
                    has_more = pagination.get("has_more")
                    if not isinstance(has_more, bool):
                        raise RemoteQueryError(
                            typename,
                            [{"message": f"Package {fk!r} has invalid pagination.has_more"}],
                        )
                    if want_tc:
                        total_count = pagination.get("total_count")
                        if (
                            not isinstance(total_count, int)
                            or isinstance(total_count, bool)
                            or total_count < 0
                        ):
                            raise RemoteQueryError(
                                typename,
                                [{
                                    "message": (
                                        f"Package {fk!r} has invalid "
                                        "pagination.total_count"
                                    )
                                }],
                            )
                    page_buckets[fk] = pkg_d
                return page_buckets

            async def _page_query(
                page_limit: int, page_offset: int, force_total_count: bool,
            ) -> dict[Any, Any]:
                """Execute one windowed member page and validate it."""
                wire = paged_wire_params(p)
                # order is always sent — fall back to the member default when
                # the caller omits it; direction is forwarded only when
                # supplied. specs/014.
                query = build_paginated_gql_query(
                    typename=typename, entry=entry, arg_name=arg_name,
                    join_remote=join_remote, keys=list(keys), items_sel=items_sel,
                    order=wire.get("order") or default_order,
                    direction=wire.get("direction"),
                    limit=page_limit,
                    offset=page_offset,
                    want_total_count=force_total_count,
                )
                resp = await transport.post_json(gql_url, {"query": query})
                packages = _unwrap_gql_response(resp, typename, entry)
                return _parse_packages(packages)

            if p.fetch_all:
                # fetchAll on a federation relationship = mounter-side drain
                # loop (2026-11 contract): the member keeps serving windows,
                # we merge pages until has_more=false everywhere — wire
                # unchanged. Seatbelt: member-reported total_count vs
                # MAX_FETCH_ALL — error, never truncate.
                collected: dict[Any, list] = {fk: [] for fk in expected_keys}
                totals: dict[Any, int] = {}
                page_offset = 0
                max_pages = MAX_FETCH_ALL // REMOTE_FETCH_ALL_CHUNK + 2
                for _page in range(max_pages):
                    page = await _page_query(
                        REMOTE_FETCH_ALL_CHUNK, page_offset,
                        force_total_count=True,
                    )
                    any_more = False
                    for fk, pkg_d in page.items():
                        collected[fk].extend(pkg_d.get("items") or [])
                        pagination = pkg_d.get("pagination") or {}
                        if pagination.get("has_more"):
                            any_more = True
                        total = pagination.get("total_count")
                        if (
                            isinstance(total, int)
                            and not isinstance(total, bool)
                            and total >= 0
                        ):
                            totals[fk] = total
                    over = [
                        fk for fk, t in totals.items() if t > MAX_FETCH_ALL
                    ]
                    if over:
                        raise ValueError(
                            f"fetchAll exceeded max_fetch_all={MAX_FETCH_ALL} "
                            f"for {len(over)} key(s) (e.g. {over[0]!r} with "
                            f"total_count={totals[over[0]]}); use windowed "
                            "pagination (limit/offset) instead"
                        )
                    if not any_more:
                        break
                    page_offset += REMOTE_FETCH_ALL_CHUNK
                else:
                    raise RemoteQueryError(
                        typename,
                        [{
                            "message": (
                                f"{entry}: fetchAll drain exceeded {max_pages} "
                                "pages — member never reports has_more=false"
                            )
                        }],
                    )
                drained: list[Any] = []
                for key in keys:
                    fk = _normalize_join_key(key)
                    items = [
                        target_cls.model_validate(coerce_to_dict(r, mode="json"))
                        for r in collected.get(fk, [])
                    ]
                    drain_pagination = Pagination(
                        has_more=False,
                        total_count=totals.get(fk, len(items)) if want_tc else None,
                    )
                    drained.append(PaginatedPackage(
                        items=items,
                        pagination=drain_pagination,
                    ))
                return drained

            wire = paged_wire_params(p)
            query = build_paginated_gql_query(
                typename=typename, entry=entry, arg_name=arg_name,
                join_remote=join_remote, keys=list(keys), items_sel=items_sel,
                order=wire.get("order") or default_order,
                direction=wire.get("direction"),
                limit=wire.get("limit"),
                offset=wire.get("offset", 0), want_total_count=want_tc,
            )
            resp = await transport.post_json(gql_url, {"query": query})
            packages = _unwrap_gql_response(resp, typename, entry)
            buckets: dict[Any, Any] = _parse_packages(packages)
            aligned: list[Any] = []
            for key in keys:
                pkg_d = buckets.get(_normalize_join_key(key))
                if pkg_d is None:
                    empty_pagination = Pagination(
                        has_more=False,
                        total_count=0 if want_tc else None,
                    )
                    aligned.append(
                        PaginatedPackage(items=[], pagination=empty_pagination)
                    )
                else:
                    items = [
                        target_cls.model_validate(coerce_to_dict(r, mode="json"))
                        for r in pkg_d["items"]
                    ]
                    raw_pag = pkg_d["pagination"]
                    aligned.append(PaginatedPackage(
                        items=items,
                        pagination=Pagination(
                            has_more=raw_pag["has_more"],
                            total_count=raw_pag.get("total_count") if want_tc else None,
                        ),
                    ))
            return aligned

    _PaginatedRemoteLoader.__name__ = f"PaginatedRemoteLoader_{typename}_{join_remote}"
    _PaginatedRemoteLoader.__qualname__ = _PaginatedRemoteLoader.__name__
    return _PaginatedRemoteLoader
