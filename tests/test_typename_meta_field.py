"""``__typename`` meta-field resolution, end-to-end (port of pydantic-resolve #334).

The meta-field is valid on any selection set and resolves to the GraphQL type
name of the selection's object type — root ``Query``/``Mutation``, entity
group types, entity DTOs, nested relationships, paginated ``{Target}Result``
wrappers with their ``Pagination`` objects, and root ``page_by_*`` packages.
Aliases on ``__typename`` are honored (``t: __typename``) while other nested
aliases still reject. Apollo/urql cache normalization relies on ``__typename``.
"""

from typing import Optional

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import Field, Relationship, SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from nexusx import (
    AutoQueryConfig,
    BatchPageConfig,
    GraphQLHandler,
    OrderTerm,
    PageOrder,
    mutation,
)

# ──────────────────────────────────────────────────────────
# Test entities
# ──────────────────────────────────────────────────────────


class TNBase(SQLModel):
    pass


class TNPost(TNBase, table=True):
    __tablename__ = "tn_post"
    # federation keys + page orders mount the page_by_<key>_in root.
    __federation_keys__ = ["author_id"]
    __pagination_orders__ = BatchPageConfig(
        default_order="BY_ID",
        orders={"BY_ID": PageOrder([OrderTerm("id", "asc")])},
    )

    id: int | None = Field(default=None, primary_key=True)
    title: str
    author_id: int = Field(foreign_key="tn_user.id")
    author: Optional["TNUser"] = Relationship(back_populates="posts")


class TNUser(TNBase, table=True):
    __tablename__ = "tn_user"

    id: int | None = Field(default=None, primary_key=True)
    name: str
    posts: list[TNPost] = Relationship(  # type: ignore[type-arg]
        back_populates="author",
        sa_relationship_kwargs={"order_by": "TNPost.id"},
    )

    @mutation
    async def rename(cls, id: int, name: str) -> "TNUser":
        """Mutation so the Mutation root type exists."""
        return TNUser(id=id, name=name)


# ──────────────────────────────────────────────────────────
# Shared session + seed
# ──────────────────────────────────────────────────────────

_engine = create_async_engine("sqlite+aiosqlite:///:memory:")
_sf = async_sessionmaker(_engine, class_=AsyncSession, expire_on_commit=False)
_seeded = False


async def _seed() -> None:
    global _seeded
    if _seeded:
        return
    async with _engine.begin() as c:
        await c.run_sync(SQLModel.metadata.create_all)
    async with _sf() as s:
        s.add(TNUser(id=1, name="Alice"))
        s.add(TNPost(id=1, author_id=1, title="A1"))
        s.add(TNPost(id=2, author_id=1, title="A2"))
        await s.commit()
    _seeded = True


def _make_handler() -> GraphQLHandler:
    return GraphQLHandler(
        base=TNBase,
        session_factory=_sf,
        auto_query_config=AutoQueryConfig(),
    )


@pytest.fixture
async def handler() -> GraphQLHandler:
    await _seed()
    return _make_handler()


# ──────────────────────────────────────────────────────────
# Root / group level
# ──────────────────────────────────────────────────────────


class TestRootAndGroupTypename:
    async def test_query_root(self, handler) -> None:
        r = await handler.execute("{ __typename }")
        assert r["data"] == {"__typename": "Query"}

    async def test_mutation_root(self, handler) -> None:
        r = await handler.execute("mutation { __typename }")
        assert r["data"] == {"__typename": "Mutation"}

    async def test_query_root_alias(self, handler) -> None:
        r = await handler.execute("{ t: __typename }")
        assert r["data"] == {"t": "Query"}

    async def test_entity_group(self, handler) -> None:
        r = await handler.execute("{ TNUser { __typename } }")
        assert r["data"] == {"TNUser": {"__typename": "TNUserQuery"}}

    async def test_entity_group_alias_on_group_and_typename(
        self, handler
    ) -> None:
        r = await handler.execute("{ u: TNUser { t: __typename } }")
        assert r["data"] == {"u": {"t": "TNUserQuery"}}

    async def test_typename_alongside_introspection(self, handler) -> None:
        r = await handler.execute(
            "{ __typename __schema { queryType { name } } }"
        )
        assert r["data"]["__typename"] == "Query"
        assert r["data"]["__schema"]["queryType"]["name"] == "Query"


# ──────────────────────────────────────────────────────────
# Entity DTO / nested relationship level
# ──────────────────────────────────────────────────────────


class TestEntityTypename:
    async def test_entity_dto_level(self, handler) -> None:
        r = await handler.execute(
            "{ TNUser { by_filter { __typename id } } }"
        )
        rows = r["data"]["TNUser"]["by_filter"]
        assert all(row["__typename"] == "TNUser" for row in rows)
        assert set(rows[0].keys()) == {"__typename", "id"}

    async def test_entity_dto_level_alias(self, handler) -> None:
        r = await handler.execute(
            "{ TNUser { by_filter { t: __typename id } } }"
        )
        rows = r["data"]["TNUser"]["by_filter"]
        assert all(row["t"] == "TNUser" for row in rows)

    async def test_nested_to_one_relationship(self, handler) -> None:
        r = await handler.execute(
            "{ TNPost { by_filter { id author { __typename name } } } }"
        )
        rows = r["data"]["TNPost"]["by_filter"]
        assert rows[0]["author"] == {"__typename": "TNUser", "name": "Alice"}

    async def test_paginated_relationship_full_stack(self, handler) -> None:
        """Result wrapper + items + Pagination all resolve __typename."""
        r = await handler.execute(
            "{ TNUser { by_filter { id "
            "posts(limit: 2) { __typename "
            "items { __typename title } "
            "pagination { __typename has_more } } } } }"
        )
        posts = r["data"]["TNUser"]["by_filter"][0]["posts"]
        assert posts["__typename"] == "TNPostResult"
        assert posts["items"][0]["__typename"] == "TNPost"
        assert posts["pagination"]["__typename"] == "Pagination"
        assert posts["pagination"]["has_more"] is False

    async def test_paginated_pagination_only_typename(self, handler) -> None:
        """``pagination`` selected with only __typename still materializes."""
        r = await handler.execute(
            "{ TNUser { by_filter { id "
            "posts(limit: 1) { items { title } pagination { __typename } } } } }"
        )
        posts = r["data"]["TNUser"]["by_filter"][0]["posts"]
        assert posts["pagination"] == {"__typename": "Pagination"}

    async def test_root_page_by_package(self, handler) -> None:
        r = await handler.execute(
            "{ TNPost { page_by_author_id_in(author_id_list: [1], order: BY_ID, limit: 2) { "
            "__typename "
            "items { __typename id } "
            "pagination { __typename has_more } "
            "} } }"
        )
        packages = r["data"]["TNPost"]["page_by_author_id_in"]
        # package_name = {Entity}{PascalField}PagePackage (standard_queries).
        assert packages[0]["__typename"] == "TNPostAuthorIdPagePackage"
        assert packages[0]["items"][0]["__typename"] == "TNPost"
        assert packages[0]["pagination"]["__typename"] == "Pagination"


# ──────────────────────────────────────────────────────────
# Regression guards: unrelated aliases still reject; introspection intact
# ──────────────────────────────────────────────────────────


class TestRegressions:
    async def test_non_typename_nested_alias_still_rejects(
        self, handler
    ) -> None:
        r = await handler.execute(
            "{ TNUser { by_filter { t: name } } }"
        )
        assert "errors" in r
        assert "aliases are not supported" in r["errors"][0]["message"]

    async def test_introspection_still_routes(self, handler) -> None:
        r = await handler.execute("{ __schema { queryType { name } } }")
        assert r["data"]["__schema"]["queryType"]["name"] == "Query"
