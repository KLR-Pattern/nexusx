"""nexusx - GraphQL SDL generation and Core API response building.

This package provides:
- Automatic GraphQL SDL generation from SQLModel classes
- @query/@mutation decorators for defining GraphQL operations
- DataLoader-based relationship resolution
- Per-relationship pagination support
- DefineSubset for creating independent DTO models from SQLModel entities
- ErManager for entity-relationship management and Resolver creation

Example (GraphQL mode):
    ```python
    from sqlmodel import SQLModel, Field, Relationship, select
    from nexusx import query, mutation, GraphQLHandler

    class User(SQLModel, table=True):
        id: int = Field(primary_key=True)
        name: str
        posts: list["Post"] = Relationship(
            back_populates="author",
            # order_by on a list relationship opts it into pagination
            # ({items, pagination} + limit/offset/fetchAll args).
            sa_relationship_kwargs={"order_by": "Post.id"},
        )

        @query
        async def get_users(cls, limit: int = 10) -> list['User']:
            stmt = select(cls).limit(limit)
            result = await session.exec(stmt)
            return list(result.all())

    handler = GraphQLHandler(
        base=User,
        session_factory=async_session,
    )
    ```

Example (Core API mode):
    ```python
    from sqlmodel import SQLModel
    from nexusx import DefineSubset, ErManager, Loader

    class UserDTO(DefineSubset):
        __subset__ = (User, ('id', 'name'))

    class PostDTO(DefineSubset):
        __subset__ = (Post, ('id', 'title', 'author_id'))
        author: UserDTO | None = None

        def resolve_author(self, loader=Loader('author')):
            return loader.load(self.author_id)

    er = ErManager(base=SQLModel, session_factory=async_session)
    Resolver = er.create_resolver()
    result = await Resolver().resolve([PostDTO(...) for p in posts])
    ```
"""

from __future__ import annotations

from nexusx.context import AutoLoad, Collector, ExposeAs, SendTo
from nexusx.decorator import mutation, query
from nexusx.er_diagram import ErDiagram
from nexusx.federation import RemoteRef, RemoteRelationship, RemoteService
from nexusx.handler import GraphQLHandler
from nexusx.loader import ComposedErManager, ErManager
from nexusx.relationship import Relationship
from nexusx.resolver import AsyncBatchLoadFn, Loader, LoaderDep
from nexusx.standard_queries import (
    AutoQueryConfig,
    BatchPageConfig,
    OrderTerm,
    PageOrder,
    add_standard_queries,
)
from nexusx.subset import DefineSubset, SubsetConfig, build_dto_select
from nexusx.use_case import (
    ComposeSchema,
    ComposeSchemaError,
    FromContext,
    SelectionError,
    UseCaseAppConfig,
    UseCaseService,
    build_compose_schema,
    compose_introspect,
    create_use_case_cli,
    create_use_case_graphql_mcp_server,
    create_use_case_jsonrpc_router,
)
from nexusx.use_case import (
    create_router as create_use_case_router,
)
from nexusx.voyager import create_use_case_voyager

__all__ = [
    # Version
    # Decorators
    "query",
    "mutation",
    # Core classes
    "GraphQLHandler",
    "ErManager",
    "ComposedErManager",
    # Standard queries
    "AutoQueryConfig",
    "BatchPageConfig",
    "OrderTerm",
    "PageOrder",
    "add_standard_queries",
    # Core API mode (use case response building)
    "DefineSubset",
    "SubsetConfig",
    "Loader",
    "LoaderDep",
    "AsyncBatchLoadFn",
    "ExposeAs",
    "SendTo",
    "Collector",
    "AutoLoad",
    # Custom relationships
    "Relationship",
    # Federation (cross-service)
    "RemoteRelationship",
    "RemoteRef",
    "RemoteService",
    "ErDiagram",
    # Query builder
    "build_dto_select",
    # UseCase mode — service / config / annotations
    "UseCaseService",
    "UseCaseAppConfig",
    "FromContext",
    "SelectionError",
    # UseCase GraphQL MCP (3.0+)
    "create_use_case_graphql_mcp_server",
    "build_compose_schema",
    "ComposeSchema",
    "ComposeSchemaError",
    "compose_introspect",
    # Orthogonal UseCase surfaces (unchanged in 3.0)
    "create_use_case_cli",
    "create_use_case_jsonrpc_router",
    "create_use_case_router",
    # Voyager visualization
    "create_use_case_voyager",
]
