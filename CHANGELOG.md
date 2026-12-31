# Changelog

## Unreleased

### Added

- **`UseCaseAppConfig.exclude_methods` hides methods per surface.** Entries are `"ServiceName"` (whole service) or `"ServiceName.method_name"` (single method); unknown services or methods fail at config construction. The filter applies uniformly to the FastAPI router, JSON-RPC, CLI, the legacy `ServiceIntrospector`, and the compose GraphQL MCP schema (excluded methods and their unreferenced DTO types disappear from `describe_compose_schema` / `describe_compose_method` / `render_sdl`) plus an explicit executor guard (`METHOD_EXCLUDED`) so `compose_query` cannot invoke an excluded method by name. Because every surface factory takes its own `UseCaseAppConfig`, a service can stay public on REST while hidden from MCP. A service whose every method is excluded behaves as if it were not configured at all — absent from the MCP app directory (instructions), `describe_compose_schema`, the legacy introspector listing, and the executor's "Available" names (direct mention returns `service_not_found` without leaking hidden names). `enable_mutation=False` remains a capability toggle: a mutation-only service stays listed with its per-method error. The compose schema carries the `ExposurePolicy` it was built with, so the executor reuses it instead of re-parsing `exclude_methods` per query.

## 7.3.0

### Added

- **`__typename` resolves end-to-end on the entity-first GraphQL path** (port of pydantic-resolve #334): selecting `__typename` on the root `Query` / `Mutation` types, `{Entity}Query` / `{Entity}Mutation` group types, entity DTOs, nested relationships, paginated `{Target}Result` wrappers (and their nested `Pagination` objects), and root `page_by_<key>_in` packages now returns the GraphQL type name of the selection's object type. Previously validation skipped the field but serialization silently dropped it — validation passed, output lacked the key. Aliases on `__typename` (`t: __typename`) are honored (via synthetic response-model fields with `serialization_alias`; other nested aliases still reject per FR-009), and `response_builder`'s final dump now uses `by_alias=True` (a no-op for regular subset fields, which carry no aliases). Apollo/urql cache normalization rely on `__typename`.

### Fixed

- **Introspection routing on the UseCase compose surface is root-level only** (port of pydantic-resolve #334): `is_introspection_query` and `execute_compose_query` treated *any* `__`-prefixed field at *any* depth as an introspection query, so a data query carrying `__typename` deeper in the tree was hijacked — via the demo HTTP server's `is_introspection_query` → `compose_introspect` dispatch it never even reached the executor. Routing now reads the operation's root fields from the AST (`nexusx/utils/root_fields.py`, root-level fragment spreads expanded, aliases and comments immune) and only root-level `__schema` / `__type` count. On the compose surface `__typename` is rejected upfront with its own actionable hint (it is not a compose field surface).
- **`compose_introspect` dispatches from the AST root fields instead of substring matching**: `{ __type(name: "__schema") { name } }` no longer also emits a full `__schema` payload; root-field aliases are honored as response keys (`{ s: __schema { ... } }` answers under `s`, for all three fields); `{ __typename }` no longer leaks a spurious `"__type": null` (the `"__type" in "__typename"` substring bug); `__schema` in a comment or an unparseable query no longer dispatches. `query=None` still returns the full schema for GraphiQL's bare GET.
- **The compose output DTO surface honors `Field(exclude=True)` and `@computed_field`** (port of pydantic-resolve #333): output OBJECT types now mirror the serialized surface (`model_dump()` / FastAPI `response_model`) — excluded fields are omitted from the SDL / introspection payload and rejected at projection (previously advertised and selectable), and `@computed_field` properties are included and selectable, including computed fields returning nested DTOs (registered for sub-selection). Input OBJECT types keep the `model_fields` surface and never expose computed fields. nexusx's own `DefineSubset` `excluded_fields` produces `exclude=True` DTOs, so the advertised-vs-returned mismatch was reachable today. **SDL surface change**.
- **`Resolver` flattens nested lists at every runtime child-collection seam** (port of pydantic-resolve #331): a `resolve_*` method returning `list[list[Model]]` (or a nested runtime value under a `list[X]` field, or a nested root list) previously dropped the inner models silently — their `resolve_*` / `post_*` hooks never ran. Leaf models are now collected depth-first, left-to-right into the same BFS level; only `list` is recursive (aligned with the static annotation shelling), a top-level tuple keeps its one-level behavior, traversal is iterative (deep nesting cannot hit `RecursionError`), and a per-path cycle guard makes self-referencing lists terminate.

### Notes

- **minor**: `__typename` additions and the compose DTO-surface changes are SDL/response-surface visible — the repo convention bumps minor for those; the introspection and nested-list fixes alone would be patches.
- `is_introspection_query` keeps its signature and export; its semantics narrowed from "references any `__`-prefixed field anywhere" to "operation root selects `__schema` / `__type`". The entity-first `GraphQLHandler` path already dispatched root-level introspection from the AST and is unchanged.
- Compose (`compose_query` / `apply_selection`) still does not resolve `__typename` — it is not a compose field surface; the entity-first path owns the feature.
## 7.2.0

### Changed

- **UseCase compose MCP publishes the app directory in initialization `instructions` and no longer exposes the `list_apps` tool (#174).** `create_use_case_graphql_mcp_server` now appends app metadata (`name`, `description`, service count) to the MCP initialize `instructions` (caller-supplied `instructions` come first) and exposes three tools: `describe_compose_schema`, `describe_compose_method`, and `compose_query`.
- **`app_name` is optional when the server exposes a single UseCase app (#174).** Omitted on `describe_compose_schema`, `describe_compose_method`, or `compose_query`, it defaults to that app; multi-app servers still require it and return `app_name_required` when omitted. Explicit unknown app names still return `app_not_found` (case-insensitive lookup preserved).

## 7.1.3

### Fixed

- **A dual-use input rename silently *overwrote* a same-named user class's registry entry instead of raising** (#173). `_register_input_object`'s rename-on-conflict branch produced `{Name}Input` from the bare name but never checked whether the renamed target was already claimed. When a user-authored `GaugeInput` registered before a dual-use `Gauge` (method declaration order decides), the stub assignment clobbered the user's entry: `build_compose_schema` succeeded with zero errors while the schema described the dual-use model's fields wherever the user class's args referenced it - an order-dependent lying schema (the reverse order already raised `DuplicateTypeError`). Both collision sites now raise `DuplicateTypeError` with an actionable dual-use hint, with identical guidance for both declaration orders: the rename target is checked after the rename fires, and the bare-name guard's message explains when the existing entry is itself a rename product. Found by replaying the pydantic-resolve dual-use collision analysis (pydantic-resolve #327 / 6.4.0 fixed the skip-variant of the same family; the other two defect families are architecturally absent here because compose TypeRefs are materialized at registration time with the rename already applied).

### Notes

- Only colliding schemas change behaviour: builds that previously produced a wrong schema now fail at startup with both classes named. Non-colliding schemas (dual-use rename, dedup, enum registration) are unchanged.

## 7.1.2

### Fixed

- **`import nexusx` no longer requires the optional `fastmcp` extra.** `use_case/compose_mcp_server.py` and `mcp/annotations.py` imported `fastmcp` / `mcp.types` at module level, so a plain `pip install nexusx` failed on the very first import (`ModuleNotFoundError: No module named 'fastmcp'`) even though fastmcp is declared as an optional dependency. Those names are now resolved lazily (once, cached) at the call sites that actually need them, and the failure moved to call time with an actionable message: `... requires fastmcp (an optional dependency of nexusx): pip install 'nexusx[fastmcp]'`.
- **The package ships `py.typed` (PEP 561).** Without the marker every downstream mypy/pyright run reported `Skipping analyzing "nexusx": module is installed, but missing library stubs or py.typed marker` and gave up on the whole package, making the framework's `--strict`-checked annotations invisible to users. `src/nexusx/py.typed` is now part of the wheel (asserted in CI).
- **`@query` / `@mutation` preserve the decorated method's signature.** Both decorators were typed `(Callable[..., Any]) -> classmethod[Any, Any, Any]`, collapsing every parameter and the return type to `Any` — `await User.get_all(limit="x")` type-checked. They are now `ParamSpec`-based: the bound attribute types as `(limit: int = 10) -> Coroutine[..., list[User]]`, and wrong arguments are rejected at the call site.
- **`Loader` is typed and its marker is public.** `def Loader(dependency=None)` carried no annotations and returned the unexported `Depends`. It now takes `AsyncBatchLoadFn | type[DataLoader] | str | None` and returns `LoaderDep` (exported from the package root); `Depends` remains as an alias of the same class. `AsyncBatchLoadFn` is exported for annotating batch functions.

### Added

- `LoaderDep`, `AsyncBatchLoadFn` in `nexusx.__all__`.
- `tests/test_packaging.py` (marker present, marker in the built wheel), `tests/test_optional_deps_isolation.py` (import graph verified in a subprocess with `fastmcp` / `mcp` / `typer` / `httpx` blocked), `tests/test_public_typing.py` (mypy-driven signature contract for the decorators).
- Docs: [Type coverage](docs/api/api_core.md#type-coverage) explains which modules are `--strict` and which still expose `Any`.

### Notes

- No runtime, schema, or protocol behaviour changed. `typing.get_type_hints()` must not be called on the decorators (the `classmethod[...]` annotation is string-only, as before).

## 7.1.1

### Fixed

- **Resolver traversal of member-side paginated relationships inside federated sub-trees** (#165 / #168 A2): `Resolver._build_nested_selection` now wraps paginated relationships in `{ items { ... } pagination { has_more } }` with volume arguments from `Annotated[list[...], Paged(...)]`, fails fast on the mounter when pagination intent is missing, and `_orm_to_dto` unwraps nested `{items, pagination}` packages. Member-side federation batch roots (`by_<key>_in`) retain pagination-intent validation (`PAGINATION_INTENT_REQUIRED`) while still exempting unknown DTO-computed fields.
- **Outer-Optional `Annotated[...] | None` metadata loss** (#170 §1): `Paged`, `ExposeAs`, `SendTo`, `AutoLoad`, `SubsetMeta._merge_overrides`, and `Resolver._extract_dto_cls_and_cardinality` now preserve metadata and auto-loading when `| None` / `Optional[...]` wraps `Annotated[...]` on the outside (`annotation_utils.iter_annotation_metadata`; `ExposeInfo`, `SendToInfo`, `AutoLoadInfo` frozen).
- **Top-level `RemotePagedRelationship` DTO auto-load** (#170 §2): `Resolver._batch_auto_load` honors `Paged(...)` on `RemotePagedRelationship` fields instead of falling back to an unpaged full fetch, and rejects unpaged declarations on the mounter.
- **Standard-query session-factory isolation & introspection metadata** (#168 E1): `add_standard_queries` and `GraphQLHandler` bind generated roots per handler/call instead of freezing the first `session_factory` onto the entity class; `page_by_<key>_in` is annotated `list[KeyedPaginatedPackage]`; `by_filter` exposes a matching `__signature__` and `limit` annotation; γ DTO batch roots lazily construct and reuse one `Resolver` class on first call so `GraphQLHandler` construction leaves `ErManager` unfrozen.
- **`SDLGenerator.generate_operation_sdl` pagination rendering** (#168 D2): `SDLGenerator(..., loader_registry=er)` renders paginated relationship arguments and `*Result` types without requiring a prior `generate()` call.
- **Pagination package shape & validation** (#168 A3 / #170 §3): federation page loaders return `Pagination` models; `KeyedPaginatedPackage` requires a non-empty `fk_field`; `PageLoadCommand` validates sort direction; local paginated loaders reject unknown `order` profile names; `_PagedOverride.from_dict` ignores `bool` values disguised as `int`.
- **Resolver cache scoping** (#168 B4 / B5): `_registry_cache(None, ...)` uses a weak-referenceable sentinel so registry-less Resolvers share one cache bucket; `_clear_resolver_caches()` clears `Resolver._dto_cls_cache` and `_dto_fields_cache`.

### Changed (internal, behaviour-preserving)

- `CustomRelationship` is now its own `RelationshipInfo` variant (`can_paginate=False`) instead of `LocalRelationship(direction="CUSTOM")` (#168 A4).
- Extracted `nexusx.loader.ordering` and `nexusx.loader.join_conditions` (both held to `mypy --strict`), removing upward imports from `loader.factories` into `standard_queries` and private helper imports from `loader.registry` into `loader.factories` (#168 A5 / ARCH_1).
- `annotation_utils.core_types` sees through SQLAlchemy `Mapped[...]`; all remaining inline `__func__` unwraps use `annotation_utils.unwrap_func` (#168 C1 / C2).
- CI enforces `ruff check src/ tests/` and adds `loader.{join_conditions,ordering,scope}` to `scripts/check-mypy.sh` (23 strict modules green).

## 7.1.0

### Fixed

- `limit: 0` on a local paginated relationship (O2M and M2M) no longer reports `has_more: true` — the peek-by-1 window still fetched one row and `1 > 0` claimed a next page for an empty one. The member-side `page_by_<key>_in` root already had this guard (specs/021 GAP E); the two local loaders now match it.
- `Resolver` caches that read the registry (`should_traverse`, traversable fields) are now scoped per `ErManager` instead of per class. With two ErManagers in one process (ComposedErManager, multi-app, federation tests), the first registry's answer used to freeze in a class-keyed cache and the second registry's relationships were never traversed.
- A paginated field (or `page_by_<key>_in` root) queried without `limit` or `fetchAll` is rejected **before** execution with `extensions.code = "PAGINATION_INTENT_REQUIRED"` and a path pointing at the field — previously the user's method ran and the loader's `ValueError` surfaced as `RESOLVER_ERROR`. The SDL advertises the three args as optional; this check keeps schema and execution honest.
- `GraphQLHandler.execute`'s top-level catch-all now returns `extensions.code = "INTERNAL_ERROR"` like every other error path, so agents never hit a `KeyError` on `extensions`.
- Paged relationship loaders are no longer shared between callers with different page args. `Resolver._load_entity_field_paginated` fetched the page loader from `ErManager` with `type_key` only, so two loads of the same relationship with different `limit`/`offset` that reached the same aiodataloader tick (two paths at one BFS level of a single query, or two concurrent requests on one handler) were merged into one batch and one caller silently received the other's window. Reproduced deterministically by `tests/test_page_loader_batch_isolation.py` (single request 3/3; concurrent requests pinned with a barrier inside `get_all`).

### Changed (internal, behaviour-preserving)

- **Loader instances are request-scoped state and now live in a `ResolveScope`** (`nexusx.loader.scope`) instead of the process-level `ErManager._loader_instances`. `Resolver` owns one (reset per `resolve()`); `QueryExecutor.execute_query` creates one per call (or takes `scope=` to share across calls of one logical request). The scope asks the registry for relationship metadata and loader **classes** only; an instance's identity is `(loader class, type_key, page params, selection structure)`, so two page windows or two remote sub-trees can never share a batch queue by construction.
- Request paths no longer call `ErManager.clear_cache()` / `get_loader()` and no longer attach per-call state through the `set_query_meta` / `set_remote_selection` / `set_remote_page_params` / `set_dto_page_params` side-channels — `_query_meta`, `_remote_selection`, `_remote_page_params`, `_dto_page_params` are attached when the scope creates the instance. `ErManager.split_mode` is the public spelling of `_split_mode`; `find_relationship_by_name()` (ErManager + ComposedErManager + `LoaderRegistry`) is the class-level counterpart of `get_loader_by_name()`.
- `fetch_remote_subtree(scope=…)` / `prepare_dto_loader(scope=…)` take the request scope; the `registry=` form still works for direct callers (a single-use scope is created per call).
- Defence in depth: both local page loaders (`create_page_one_to_many_loader`, `create_page_many_to_many_loader`) raise `ValueError` on a batch that mixes page args / order / direction instead of applying the first command's window.
- `ErManager.get_loader` / `get_loader_by_name` / `get_loader_for_entity` / `clear_cache` (and the `ComposedErManager` counterparts) remain as a process-scoped **compatibility** cache for callers that fetch instances from the registry directly; no production path uses them.
- One leaf module `nexusx.annotation_utils` for every `Optional` / `list` / `Annotated` / `Mapped` unwrapping (`is_optional`, `unwrap_optional`, `unwrap_optional_strict`, `is_union`, `is_list`, `is_list_annotation`, `list_inner`, `strip_annotated`, `is_mapped_wrapper`, `unwrap_mapped`, `core_types`, `is_pydantic`, `safe_issubclass`, `unwrap_func`, `map_annotation`); the 20+ private copies are gone. `introspector._collect_core_types` used to keep `NoneType` in its result — the skip-`None` rule is now the only one.
- One `dir(entity)` scan (`scanning.method_scanner.iter_entity_callables` / `iter_operations`) shared by `MethodScanner`, `SDLGenerator`, `EntityDiscovery`, `pagination_schema` and voyager.
- `utils.naming.{pascal_case, snake_case}` and `use_case.context.{is_from_context_annotation, unwrap_from_context}` replace their copies. **Fix on the way:** the CLI used to unwrap *any* subscripted annotation (a `list[int]` parameter became `int` for Typer); only the `Annotated` shell is stripped now.
- `RelationshipInfo` is an `ABC` (instantiating it raises `TypeError`), `direction` is a `Literal` with the same five values, `loader` is **required** on the three loading variants, every variant has `loader_classes()`, and `plain_loader_of()` / `page_capability_of()` replace the 20 `getattr(rel_info, …)` reads. `BatchPageCapability` / `PageOrderDescriptor` are defined in `loader.pagination` (federation wire unchanged; `federation.contract` re-exports). `Relationship` and `RemoteRelationship` share `RelationshipBase`.
- `compose_schema.FieldInfo` → `ComposeField`, `voyager.type.FieldInfo` → `VoyagerField` (old names are aliases until 8.0).
- `response_builder`'s process-level model cache is keyed by the registry; `context` annotation caches are weak; `subset.py` imports `federation.remote_ref` / `loader.pagination` directly.

### Added

- `Decimal` is a named custom scalar on both GraphQL paths (compose used to reject it generically; entity-first silently mapped it to `String`). Wire value unchanged (string).
- `ErManager.session_factory`, `ErManager.dto_batch_roots`, `ErManager.register_dto_batch_roots()`; `nexusx.use_case.create_use_case_router` export.
- `mypy --strict` is enforced in CI (`scripts/check-mypy.sh`) for the cleared modules: `annotation_utils`, `decorator`, `relationship`, `context`, `discovery`, `scanning`, `utils/*`, `loader/*`. Whole-package errors 487 → 132.

### Docs

- `decorator.py` / `how_it_works.md` / `llms-full.txt` / package docstring synced with the 7.0 contract: verbatim method names on `{Entity}Query` group types (no `{entityName}{methodName}`), `sa_relationship_kwargs={"order_by": ...}` as the pagination opt-in (SQLModel's `Relationship` has no `order_by` kwarg), no `enable_pagination`, `limit`-or-`fetchAll` intent rule.

### Deprecated (removal in 8.0)

- `QueryParser.parse_document` (merged-operations hazard — use `parse_operations` / `parse`), `QueryParser.validate_no_aliases`, `utils.naming.to_camel_case`, one-argument `ErManager.get_dto_loader(<field_name>)`, the `FieldInfo` aliases above.
- `UseCaseService` now logs a warning (instead of silently skipping) for a sync `@query` / `@mutation` method.

### Removed (dead code)

- `execution.FieldTreeBuilder`, `utils.schema_helpers.collect_enum_types`, `utils.type_utils.get_return_entity_type`, `QueryParser(entity_field_names=)` (never read), two empty `if TYPE_CHECKING: pass` blocks, two wrapper layers around `is_active_paginated_relationship`.

## 7.0.0

### Breaking
- `enable_pagination` removed everywhere — declaring `order_by` IS the pagination opt-in; ordered lists now render `{items, pagination}` + volume args.
- Hidden default page size removed — paginated field queries must declare `limit` or `fetchAll` (no silent 20-item truncation).

### Added
- `fetchAll: Boolean` on paginated fields (local + federation + member roots): overrides `limit`/`offset`, bounded by `max_fetch_all` (default 10000; errors, never truncates).
- Relationship variants: `RelationshipInfo` base + `LocalRelationship` / `RemotePlainRelationship` / `RemotePagedRelationship` / `RemoteCoalescedRelationship`; `RelationshipKind` deleted; polymorphic `can_paginate` / `is_paginated`; illegal states raise `TypeError` at construction. All variants are frozen — mutating one (e.g. smuggling a `page_loader` onto a coalesced rel) raises `FrozenInstanceError`.
- MCP `instructions` auto-append the pagination volume contract when the schema has Result-wrapped fields (single/multi-app factories; γ use-case surface stays pass-through); tool descriptions keep examples + pointer only.


## 6.9.1

### Fixed

- Auto-fit the Related Entities sub-graph in the Voyager sidebar. d3-graphviz only
  honors `fit` when a width/height is set, so the component now mirrors
  `GraphUI.render()` (`.width("100%").height("100%").fit(true)` + `resetZoom()`)
  and re-centers on every tab/entity switch. Previously the sub-graph rendered at
  its natural size and overflowed the sidebar, requiring a manual zoom-out.

## 6.9.0

### Fixed

- Restore `AutoLoad(origin=...)` for DTO fields whose names differ from their
  registered relationships. Type checks and manual resolver priority remain unchanged.
- Preserve required SQL columns when fields use one relationship with different DTO types.
- Apply pagination defaults by DTO field name so aliases retain separate limits and offsets.
- Add regression tests and document relationship overrides in the Core API guide.

### Also in this release

**specs/019 可组合 ErManager（同进程多 engine 组合）**

新增 `ComposedErManager`：把多个自洽的 `ErManager`（各自单 engine）组合成一个
「按 entity 委托的查询代理 + 跨边界关系叠加层」，满足 `LoaderRegistry` 协议。
`create_resolver()` 产出单一总代理 Resolver，跨 engine resolve 对用户透明。
本质是「同进程版的 federation」（与 specs/012 跨进程 federation 对偶）。

### Features

- **`ComposedErManager`**（阶段1，`src/nexusx/loader/composed.py`）：按 entity
  委托 + 跨边界关系在组合体层 `cross_relationships` 集中声明（成员无感，单独使用
  纯粹）+ `_fed_registry` 只读聚合视图。
- **`LoaderRegistry` Protocol**：从 `= ErManager` 别名升级为正式
  `@runtime_checkable` Protocol，显式化 Resolver/ER 图 的查询接口契约。
- **`GraphQLHandler` / `Application` 的 `er_manager=` 注入**（阶段2）：新增可选
  `er_manager=` + `entities=`（与 `base=` 互斥），entity-first 路径支持多 engine。
  关系解析走 `er_manager.create_resolver()`，关系解析层 0 改动。

### Notes

- **纯 additive / 非 breaking**：`ErManager` / `Resolver` / `ErDiagram` 0 改动；
  全量 1505 passed 零回归。
- **federation 正交可叠加**（FR-017）：mutating 操作（`federate`/`initialize`）落子
  `ErManager`，组合体只查询委托 + `_fed_registry` 聚合；子 member 各自 federate，
  物化的 remote type 经组合体委托可见。`get_loader` 动态查找 federate 后新增的 loader
  （如 `RemoteLoader`）——US5 测试矩阵兜住的组合性漏洞。

**specs/018 DTO-first gql execution**

把 entity-first gql 的 serialize 统一到 `response_builder` 心智模型(从 gql
selection 动态构建 DTO schema → Resolver 解析),删除 legacy dict-based
`_serialize` 路径,Resolver 接管 β federation dispatch。

### Breaking Changes

- **`use_response_builder` flag 移除**(Phase 7 T028):entity-first gql 的
  serialize 现在唯一走 `response_builder.build_response_model`。
  `GraphQLHandler(use_response_builder=...)` 参数不再接受——移除该参数即可
  (flag 是 018 新增、从未 release,移除不影响存量用户)。迁移见
  [docs/migration/018-dto-first.md](docs/migration/018-dto-first.md)。

### Features

- **Resolver 接管 β federation dispatch**(US3):`fetch_remote_subtree` 的调用
  从 `QueryExecutor._bfs_resolve` 收敛到 `Resolver._bfs_dispatch_entity_fields`。
  entity-first gql 的关系解析统一走 Resolver,executor 退化成
  "parse gql + dispatch method + build_response_model + Resolver.resolve"。
- **fetch primitive 对称**(US4):新增 `fetch_dto_subtree`(γ DTO federation),
  `fetch_remote_subtree` docstring 改 β-only;两者成为 Resolver 内部对称 primitive。
- **pagination 进 DTO field metadata**(US2 + 019):`reviews(limit: 5)` 在
  `build_response_model` 阶段标 `Annotated[..., PAGED_MARKER]`(占位符);真实
  limit/offset/order/direction 由 executor 注入的 `paged_provider` 闭包在 resolve
  时算(rel default + gql merge),Resolver 不读 gql args(依赖反转)。

### Performance

- **`build_response_model` LRU 缓存**(T026 + 019):按
  `(entity, field_tree, federation_namespace, paged 字段名集合)` 缓存动态 model
  class(LRU 上限 1024)。paged 字段标 `PAGED_MARKER` 占位符(019),cache key
  无视 paged 值——动态 limit 不再碎片化(018 旧 pm repr 方案 100 独特 limit 撑
  100 个 model,019 占位符恒定 1 个)。缓存前 create_model 占 flag-on 73% cumtime
  (慢 10–30×);缓存后典型场景延迟与 legacy 持平。详见
  [specs/018-dto-first-gql-execution/benchmark-baseline.md](specs/018-dto-first-gql-execution/benchmark-baseline.md)。

### Internal

- `QueryExecutor` 删除 `_serialize_relationship_value` / `_bfs_resolve` /
  `_build_field_jobs` / `_load_field*`(搬迁到 Resolver 或被 response_builder 取代)。
- **019 paged provider**:Resolver 删 `_extract_entity_page_args` /
  `_extract_entity_order_direction`;paged 参数经 `paged_provider` 闭包注入
  (executor 构造,per-call 透传 `_bfs_dispatch_entity_fields`,不挂 cached resolver
  实例)。model 用 `PAGED_MARKER` 占位符,cache key 的 paged 维改成
  `frozenset(字段名)`(无视值,零碎片化)。
- **020 删 PAGED_MARKER(纯减法)**:019 的占位符经审查功能性无人读(dispatch 用
  `rel_info.page_loader`,cache key 用 `field_tree` repr 已区分 paged 形状)。删
  `PAGED_MARKER` + `pagination_metadata` 参数链 + `_restrict_metadata` +
  `_field_sel_to_pagination_metadata` + dead plug point(`_extract_paged_metadata` /
  `_resolve_paged_for_dynamic_field`)。model paged 字段回到 plain `result_type`,
  build_response_model / serialize_with_model 删 `pagination_metadata` 参数。
  1444 passed 零回归。
