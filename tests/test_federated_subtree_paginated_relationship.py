"""A federated sub-tree fetched through the Resolver (Core API) must be able to
contain a member-side paginated relationship.

Entity-first GraphQL passes the client's selection — with its arguments and its
``{items pagination}`` wrapper — straight through to the member. The Resolver
path builds the nested selection itself (``Resolver._build_nested_selection``)
and today builds a flat, argument-less tree, so a member relationship that is
paginated (any list with ``order_by`` — the common setup) is rendered as a plain
field set and the member rejects the whole sub-tree.

Contract pinned here:

* the nested selection for a paginated relationship carries the
  ``{items pagination}`` wrapper, and the volume intent comes from the DTO
  field's ``Annotated[list[X], Paged(...)]`` — the declaration channel the Core
  API already uses for local pagination;
* with no ``Paged`` on such a field the mounter fails with its own clear error
  instead of sending a query the member must reject;
* a member-side batch root reports a missing volume intent as
  ``PAGINATION_INTENT_REQUIRED`` like every other path, not as ``RESOLVER_ERROR``.

Topology: catalog mounts ``fsreviews``; ``FspProduct.reviews`` is a plain
``RemoteRelationship`` (member ``by_product_id_in``); on the member,
``FspReview.comments`` is a local paginated relationship. The entity-first path
over the same topology is covered by ``test_federation_nested_local_pagination``.
"""

import re
from typing import Annotated, Optional

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Field, Relationship, SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession
from starlette.applications import Starlette
from starlette.routing import Mount

from nexusx import AutoQueryConfig, DefineSubset, ErManager, GraphQLHandler
from nexusx.federation import RemoteRelationship, RemoteService
from nexusx.federation.http import GraphQLTransport
from nexusx.federation.introspect import build_federable_app
from nexusx.federation.remote_loader import RemoteQueryError
from nexusx.loader.pagination import Paged
from tests.conftest import FixtureSprint, FixtureTask, FixtureUser, get_test_session_factory

fsreviews = RemoteService("fsreviews", url="http://test/fsreviews")


# ──────────────────────────────────────────────────────────
# Topology
# ──────────────────────────────────────────────────────────


class FspCatalogBase(SQLModel):
    pass


class FspReviewsBase(SQLModel):
    pass


class FspComment(FspReviewsBase, table=True):
    __tablename__ = "fsp_comment"

    id: int | None = Field(default=None, primary_key=True)
    review_id: int = Field(foreign_key="fsp_review.id")
    text: str
    review: Optional["FspReview"] = Relationship(back_populates="comments")


class FspReview(FspReviewsBase, table=True):
    __tablename__ = "fsp_review"
    __federation_keys__ = ["product_id"]

    id: int | None = Field(default=None, primary_key=True)
    product_id: int
    title: str
    # order_by ⇒ local paginated relationship on the member.
    comments: list[FspComment] = Relationship(
        back_populates="review",
        sa_relationship_kwargs={"order_by": "FspComment.id"},
    )


class FspProduct(FspCatalogBase, table=True):
    __tablename__ = "fsp_product"

    id: int | None = Field(default=None, primary_key=True)
    name: str
    __relationships__ = [
        RemoteRelationship(
            fk="id", target=list[fsreviews.FspReview],
            name="reviews", join_remote="product_id",
        ),
    ]


FspCatalogBase.model_rebuild()
FspReviewsBase.model_rebuild()


# ──────────────────────────────────────────────────────────
# Mounter-side DTOs (RemoteRef sources: resolved at federate time)
# ──────────────────────────────────────────────────────────


class FspCommentDTO(DefineSubset):
    __subset__ = (fsreviews.FspComment, ("id", "text"))


class FspReviewDTO(DefineSubset):
    """``comments`` declares its window the Core API way."""

    __subset__ = (fsreviews.FspReview, ("id", "title", "product_id"))
    comments: Annotated[list[FspCommentDTO], Paged(limit=2)] | None = None


class FspReviewDTOUnpaged(DefineSubset):
    """Same field without a ``Paged`` — the mounter must say so, not the member."""

    __subset__ = (fsreviews.FspReview, ("id", "title", "product_id"))
    comments: list[FspCommentDTO] | None = None


class FspProductDTO(DefineSubset):
    __subset__ = (FspProduct, ("id", "name"))
    reviews: list[FspReviewDTO] | None = None


class FspProductDTOUnpaged(DefineSubset):
    __subset__ = (FspProduct, ("id", "name"))
    reviews: list[FspReviewDTOUnpaged] | None = None


def _engine():
    return create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)


# Module-scoped on purpose: ``add_standard_queries`` attaches the generated roots
# to the ENTITY CLASS once (``hasattr`` guard) with the first handler's session
# factory captured in the closure — a second handler over the same entities in a
# later test would silently query the first handler's (disposed) engine. One
# fixture instance keeps the member's roots bound to a live engine.
@pytest_asyncio.fixture(scope="module")
async def federation():
    cat_engine, rev_engine = _engine(), _engine()
    cat_sf = async_sessionmaker(cat_engine, class_=AsyncSession, expire_on_commit=False)
    rev_sf = async_sessionmaker(rev_engine, class_=AsyncSession, expire_on_commit=False)
    async with cat_engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    async with rev_engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    async with cat_sf() as session:
        session.add(FspProduct(id=1, name="P1"))
        await session.commit()
    async with rev_sf() as session:
        session.add(
            FspReview(
                id=1, product_id=1, title="R1",
                comments=[FspComment(id=i, review_id=1, text=f"C{i}") for i in range(1, 6)],
            )
        )
        await session.commit()

    reviews_handler = GraphQLHandler(
        base=FspReviewsBase, session_factory=rev_sf,
        auto_query_config=AutoQueryConfig(), service_name="fsreviews",
    )
    catalog_handler = GraphQLHandler(
        base=FspCatalogBase, session_factory=cat_sf,
        auto_query_config=AutoQueryConfig(), service_name="catalog",
    )
    composite = Starlette(routes=[Mount("/fsreviews", app=build_federable_app(reviews_handler))])
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=composite), base_url="http://test",
    )
    transport = GraphQLTransport(client=client)
    await catalog_handler.er.initialize(transport=transport)

    from types import SimpleNamespace

    yield SimpleNamespace(er=catalog_handler.er, reviews_handler=reviews_handler)
    await client.aclose()
    await cat_engine.dispose()
    await rev_engine.dispose()


# ──────────────────────────────────────────────────────────
# Selection compiler (unit)
# ──────────────────────────────────────────────────────────


@pytest.mark.xfail(


    strict=True, reason="#168 A2 / #165 — nested selection has no pagination channel"


)
class TestNestedSelection:
    def _resolver(self):
        er = ErManager(
            entities=[FixtureUser, FixtureSprint, FixtureTask],
            session_factory=get_test_session_factory(),
        )
        return er.create_resolver()()

    def test_paginated_relationship_is_wrapped_in_items_and_pagination(self):
        """A materialized target's paginated relationship renders as a package,
        not as a flat field set the member's ``{Target}Result`` type rejects."""
        sel = self._resolver()._build_nested_selection(target_cls=FixtureUser, dto_cls=None)
        tasks = sel.sub_fields["tasks"]  # FixtureUser.tasks declares order_by ⇒ paginated
        assert {"items", "pagination"} <= set(tasks.sub_fields), tasks.sub_fields

    def test_volume_intent_comes_from_the_dto_fields_paged(self):
        class TaskDTO(DefineSubset):
            __subset__ = (FixtureTask, ("id", "title"))

        class UserDTO(DefineSubset):
            __subset__ = (FixtureUser, ("id", "name"))
            tasks: Annotated[list[TaskDTO], Paged(limit=3)] | None = None

        sel = self._resolver()._build_nested_selection(target_cls=FixtureUser, dto_cls=UserDTO)
        tasks = sel.sub_fields["tasks"]
        assert {"items", "pagination"} <= set(tasks.sub_fields), tasks.sub_fields
        assert tasks.arguments.get("limit") == 3


# ──────────────────────────────────────────────────────────
# End to end through the Resolver
# ──────────────────────────────────────────────────────────


@pytest.mark.xfail(


    strict=True, reason="#168 A2 / #165 — Resolver path vs member-side paginated relationship"


)
class TestResolverPath:
    async def test_traverses_a_member_side_paginated_relationship(self, federation):
        Resolver = federation.er.create_resolver()
        resolved = await Resolver().resolve([FspProductDTO(id=1, name="P1")])
        review = resolved[0].reviews[0]
        # Paged(limit=2) over five comments, in the member's declared order.
        assert [c.text for c in review.comments] == ["C1", "C2"]

    async def test_paginated_remote_field_without_paged_fails_on_the_mounter(self, federation):
        Resolver = federation.er.create_resolver()
        with pytest.raises(Exception) as info:
            await Resolver().resolve([FspProductDTOUnpaged(id=1, name="P1")])
        assert not isinstance(info.value, RemoteQueryError), (
            "the mounter must reject an intent-less paginated remote field itself; "
            f"got a member-side error: {info.value!r}"
        )
        assert re.search(r"paged|limit|fetchAll|intent", str(info.value), re.I), str(info.value)


@pytest.mark.xfail(


    strict=True, reason="#168 A2 / #165 — member batch roots skip pagination-intent validation"


)
class TestMemberSideBatchRoot:
    async def test_missing_volume_intent_is_reported_with_its_own_code(self, federation):
        res = await federation.reviews_handler.execute(
            "{ FspReview { by_product_id_in(product_id_list: [1]) "
            "{ id title comments { id text } } } }"
        )
        codes = {e.get("extensions", {}).get("code") for e in (res.get("errors") or [])}
        assert "PAGINATION_INTENT_REQUIRED" in codes, res.get("errors")
