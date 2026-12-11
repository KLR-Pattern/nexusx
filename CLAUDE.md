# CLAUDE.md

## 项目定位

nexusx：MCP/Agent-first 的 Python 全栈框架，以 SQLModel 实体为单一真相源，自动生成批量关系加载查询图（DataLoader）并派生 GraphQL、REST、JSON-RPC、MCP 与 CLI 接口。
- **Entity-first GraphQL 模式**：按实体分组的 SDL 自动生成（`{Entity}Query` / `{Entity}Mutation`）+ 请求级 `ResolveScope` 批量关系加载 + Federation 跨服务组合 + MCP 服务集成
- **Core API / UseCase 模式**：`DefineSubset` DTO + `ErManager` / `ComposedErManager` + `Resolver` 模型驱动遍历 + `UseCaseService` 多端暴露（MCP / FastAPI / JSON-RPC / CLI / Voyager）

## 技术栈

- Python >= 3.10, < 3.15
- 核心依赖：sqlmodel, pydantic >= 2.0, graphql-core, fastapi, aiodataloader, jinja2
- 可选依赖：fastmcp >= 4.1 (MCP 服务), httpx >= 0.27 (Federation), typer >= 0.12 (CLI)
- 构建工具：hatchling
- 测试：pytest + pytest-asyncio (`asyncio_mode=auto`)
- Lint：ruff (line-length=100, rules: E/F/I/UP/B, ignore B008)
- 类型检查：mypy (`scripts/check-mypy.sh` 对核心模块强制 `--strict`)
- 版本：7.1.0

## 目录结构

```
src/nexusx/                    # 主包
├── annotation_utils.py        # 零内部依赖的类型注解反射叶子模块
├── decorator.py               # @query / @mutation 装饰器
├── handler.py                 # GraphQLHandler — 查询执行与版本化缓存入口
├── sdl_generator.py           # SQLModel → GraphQL SDL
├── introspection.py           # GraphQL __schema / __type 内省支持
├── query_parser.py            # GraphQL 查询 → FieldSelection 树
├── standard_queries.py        # AutoQueryConfig 自动生成 by_id / by_filter / 联邦 batch roots
├── resolver.py                # Resolver — Core API 模型驱动遍历与 BFS 关系调度引擎
├── subset.py                  # DefineSubset / SubsetConfig — DTO 生成
├── context.py                 # ExposeAs / SendTo / Collector / AutoLoad — 跨层数据流
├── relationship.py            # RelationshipBase & 自定义非 ORM 关系定义
├── response_builder.py        # 基于动态 Pydantic 模型的响应序列化
├── core_builder.py            # 选择集模型构建器
├── er_diagram.py              # Mermaid ER 图生成
├── graphiql.py                # GraphiQL UI
├── type_converter.py          # Python 类型 → GraphQL 类型映射
├── execution/                 # GraphQL 查询执行器与参数构建器
├── loader/                    # DataLoader 关系加载层
│   ├── registry.py            #   ErManager + 5 种关系变体 (Local/Custom/RemotePlain/RemotePaged/RemoteCoalesced)
│   ├── scope.py               #   ResolveScope — 请求级 DataLoader 实例隔离表
│   ├── factories.py           #   M2O / O2M / M2M / 分页窗口 DataLoader 工厂
│   ├── join_conditions.py     #   primaryjoin / secondaryjoin 额外过滤条件提取与分表路由
│   ├── ordering.py            #   OrderTerm / PageOrder / BatchPageConfig / Direction 排序解析
│   ├── pagination.py          #   Pagination / PaginatedPackage / PageArgs / Paged
│   ├── composed.py            #   ComposedErManager（同进程多 engine 组合）
│   └── query_meta.py          #   SQL 列裁剪元数据
├── federation/                # 跨服务联邦（ER 内省、RemoteService、RemoteRelationship、DTO 联邦）
├── discovery/                 # 实体发现
├── scanning/                  # @query/@mutation 方法扫描（共享 iter_entity_callables）
├── use_case/                  # UseCase 服务层（MCP / FastAPI / JSON-RPC / CLI / Compose GraphQL）
├── mcp/                       # Entity-first GraphQL MCP 服务（Application / Single / Multi-app）
├── voyager/                   # ER 图与 UseCase 架构可视化 UI
└── utils/                     # 命名、分页 schema 判据、类型兼容工具
```

## 开发命令

```bash
./scripts/check-ci.sh                                       # 本地执行与 CI 一致的完整检查
uv run pytest                                              # 运行测试
uv run ruff check src/ tests/                              # Lint 检查
uv run ruff check --fix src/ tests/                        # Lint 修复
./scripts/check-mypy.sh                                    # Strict 模块类型检查
uv run mypy src/                                           # 全量包类型检查
uv run python -m demo.app                                  # 启动 GraphQL demo
uv run uvicorn demo.core_api.app:app --port 8001           # 启动 Core API demo
uv run --with fastmcp python -m demo.mcp_server            # 启动 MCP demo (stdio, GraphQL)
uv run --with fastmcp python -m demo.use_case.mcp_server   # 启动 UseCase MCP demo (stdio)
uv run uvicorn demo.use_case.fastapi:app --port 8007       # 启动 UseCase FastAPI demo
```

## 核心约定（7.x 契约）

### GraphQL 模式

#### 实体分组与字段命名规则
根 `Query` / `Mutation` 按实体名分组，方法名在 `{Entity}Query` / `{Entity}Mutation` 内**保持 Python 原样命名**（不加实体前缀、不转 camelCase）：
- `User.get_all` → `{ User { get_all { id name } } }`
- `Post.create` → `mutation { Post { create(...) { id } } }`

#### 分页与必选量意图（Volume Intent）
- **无全局分页开关**：列表关系只要声明 `sa_relationship_kwargs={"order_by": ...}`（联邦远端声明 `__pagination_orders__`），即自动渲染为 `{Target}Result!`（`{ items { ... } pagination { has_more total_count } }`）。
- **无隐式默认页大小**：查询任何分页关系或 `page_by_<key>_in` 根时，**必须显式提供 `limit` 或 `fetchAll: true`**，否则在执行前返回 `extensions.code = "PAGINATION_INTENT_REQUIRED"`。`fetchAll: true` 受 `MAX_FETCH_ALL`（默认 10000）安全上限保护，超限直接报错、绝不静默截断。

#### 请求级 DataLoader 作用域（ResolveScope）
- DataLoader 实例属于单次请求 / 单次 `resolve()` 的 `ResolveScope`，以 `(loader_cls, type_key, params_key, selection_key)` 为键隔离，严禁跨请求共享可变批次状态。

### Core API 模式

#### DefineSubset 与跨层注解规则
- `__subset__` 接受元组 `(Entity, ('field1', 'field2'))` 或 `SubsetConfig` 对象；主键与外键自动纳入并隐藏（`exclude=True`）。
- 关系字段类型必须是 DTO（`DefineSubset` 子类），禁止直接写 SQLModel 实体类。
- `Paged(...)` / `ExposeAs(...)` / `SendTo(...)` / `AutoLoad(...)` 支持内层或外层 `Optional`（如 `Annotated[list[CommentDTO], Paged(limit=5)] | None = None` 或 `Annotated[list[CommentDTO] | None, Paged(limit=5)] = None`）。

## 常见陷阱

1. **session_factory 必须提供**：否则 DataLoader 与自动查询无法访问数据库。
2. **有序列表即分页**：声明了 `order_by` 的列表关系在 GraphQL 中必须用 `{ items { ... } }` 包裹并传 `limit` 或 `fetchAll: true`；在联邦 Core API DTO 上需标注 `Annotated[list[ChildDTO], Paged(...)]`。
3. **by_id 只支持单主键**：复合主键实体的 `by_id` 不会被自动生成。
4. **`@query`/`@mutation` 第一个参数必须是 `cls`**：装饰器会将其包装为 `classmethod`。
5. **`ErManager.create_resolver()` 返回的是类而非实例**：调用方式为 `ResolverCls = er.create_resolver(); await ResolverCls().resolve(dtos)`。
6. **`ErManager` 的 `base` 和 `entities` 互斥**：不能同时传入。
