"""Regression tests for post-7.1.0 review findings (#170):

1. Outer-Optional ``Annotated[...] | None`` preserves metadata and auto-loading
   across ``Paged``, ``ExposeAs``, ``SendTo``, and ``AutoLoad``.
2. Core API ``_batch_auto_load`` honors ``Paged(...)`` on a top-level
   ``RemotePagedRelationship`` instead of falling back to an unpaged full fetch.
3. ``_PagedOverride.from_dict`` rejects ``bool`` values disguised as ``int``
   (``isinstance(True, int)``).
4. Local paginated DataLoaders raise ``ValueError`` on an unknown ``order``
   profile name (matching federation / DTO batch roots).
"""

from contextlib import asynccontextmanager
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

from nexusx import (
    AutoQueryConfig,
    BatchPageConfig,
    Collector,
    DefineSubset,
    ErManager,
    ExposeAs,
    GraphQLHandler,
    OrderTerm,
    PageOrder,
    SendTo,
)
from nexusx.context import AutoLoad
from nexusx.federation import RemoteRelationship, RemoteService
from nexusx.federation.http import GraphQLTransport
from nexusx.federation.introspect import build_federable_app
from nexusx.loader.factories import create_page_one_to_many_loader
from nexusx.loader.pagination import PageArgs, Paged, PageLoadCommand, _PagedOverride
from tests.conftest import FixtureTask, FixtureUser, get_test_session_factory

rp_reviews = RemoteService("rp_reviews", url="http://test/rp_reviews")


# ──────────────────────────────────────────────────────────
# 1. Outer-Optional Annotated[...] | None (#170 §1)
# ──────────────────────────────────────────────────────────


class OuterOptBase(SQLModel):
    pass


class OuterOptItem(OuterOptBase, table=True):
    __tablename__ = "outer_opt_item"

    id: int | None = Field(default=None, primary_key=True)
    box_id: int = Field(foreign_key="outer_opt_box.id")
    label: str
    box: Optional["OuterOptBox"] = Relationship(back_populates="items")


class OuterOptBox(OuterOptBase, table=True):
    __tablename__ = "outer_opt_box"

    id: int | None = Field(default=None, primary_key=True)
    title: str
    items: list[OuterOptItem] = Relationship(
        back_populates="box",
        sa_relationship_kwargs={"order_by": "OuterOptItem.id"},
    )


OuterOptBase.model_rebuild()


class OuterOptItemDTO(DefineSubset):
    __subset__ = (OuterOptItem, ("id", "label"))
    label: Annotated[str, SendTo("labels")] | None = None
    full_label: str = ""

    def post_full_label(self, ancestor_context=None):
        prefix = (ancestor_context or {}).get("box_title", "?")
        return f"{prefix}:{self.label}"


class OuterOptBoxDTO(DefineSubset):
    __subset__ = (OuterOptBox, ("id", "title"))
    title: Annotated[str, ExposeAs("box_title")] | None = None
    # Both Paged and AutoLoad wrapped inside outer `| None`.
    top_items: Annotated[list[OuterOptItemDTO], AutoLoad("items"), Paged(limit=2)] | None = None
    collected_labels: list[str] = []

    def post_collected_labels(self, collector=Collector("labels")):
        return collector.values()


class TestOuterOptionalAnnotated:
    async def test_paged_expose_sendto_and_autoload_work_under_outer_optional(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
        sf = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(SQLModel.metadata.create_all)
            async with sf() as session:
                session.add(
                    OuterOptBox(
                        id=1,
                        title="B1",
                        items=[
                            OuterOptItem(id=i, box_id=1, label=f"L{i}")
                            for i in range(1, 5)
                        ],
                    )
                )
                await session.commit()

            er = ErManager(entities=[OuterOptBox, OuterOptItem], session_factory=sf)
            ResolverCls = er.create_resolver()
            resolved = await ResolverCls().resolve([OuterOptBoxDTO(id=1, title="B1")])
            box = resolved[0]
            assert box.top_items is not None
            assert [it.label for it in box.top_items] == ["L1", "L2"]
            assert [it.full_label for it in box.top_items] == ["B1:L1", "B1:L2"]
            assert box.collected_labels == ["L1", "L2"]
        finally:
            await engine.dispose()


# ──────────────────────────────────────────────────────────
# 2. Top-level RemotePagedRelationship DTO auto-load (#170 §2)
# ──────────────────────────────────────────────────────────


class RpCatalogBase(SQLModel):
    pass


class RpReviewsBase(SQLModel):
    pass


class RpReview(RpReviewsBase, table=True):
    __tablename__ = "rp_review_170"
    __federation_keys__ = ["product_id"]
    __pagination_orders__ = BatchPageConfig(
        default_order="HIGHEST",
        orders={"HIGHEST": PageOrder([OrderTerm("rating", "desc")])},
    )

    id: int | None = Field(default=None, primary_key=True)
    product_id: int
    title: str
    rating: int


class RpProduct(RpCatalogBase, table=True):
    __tablename__ = "rp_product_170"

    id: int | None = Field(default=None, primary_key=True)
    name: str
    __relationships__ = [
        RemoteRelationship(
            fk="id",
            target=list[rp_reviews.RpReview],
            name="reviews",
            join_remote="product_id",
        ),
    ]


RpCatalogBase.model_rebuild()
RpReviewsBase.model_rebuild()


class RpReviewDTO(DefineSubset):
    __subset__ = (rp_reviews.RpReview, ("id", "title", "rating", "product_id"))


class RpProductDTO(DefineSubset):
    __subset__ = (RpProduct, ("id", "name"))
    reviews: Annotated[list[RpReviewDTO], Paged(limit=2)] | None = None


class RpProductDTOUnpaged(DefineSubset):
    """``reviews`` is a ``RemotePagedRelationship`` (the member declares
    ``__pagination_orders__``): without a declared window there is no legal
    fetch — the mounter must say so instead of falling back to the unpaged
    ``by_product_id_in`` root and returning every row (#170 §2)."""

    __subset__ = (RpProduct, ("id", "name"))
    reviews: list[RpReviewDTO] | None = None


@asynccontextmanager
async def _remote_paged_stack():
    """catalog mounts ``rp_reviews`` over ASGI; product 1 has five reviews
    (R1..R5, rating 10..50). Yields the catalog's Resolver class."""
    cat_engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    rev_engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    cat_sf = async_sessionmaker(cat_engine, class_=AsyncSession, expire_on_commit=False)
    rev_sf = async_sessionmaker(rev_engine, class_=AsyncSession, expire_on_commit=False)
    async with cat_engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    async with rev_engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    async with cat_sf() as session:
        session.add(RpProduct(id=1, name="P1"))
        await session.commit()
    async with rev_sf() as session:
        for i in range(1, 6):
            session.add(RpReview(id=i, product_id=1, title=f"R{i}", rating=i * 10))
        await session.commit()

    rev_h = GraphQLHandler(
        base=RpReviewsBase,
        session_factory=rev_sf,
        auto_query_config=AutoQueryConfig(),
        service_name="rp_reviews",
    )
    cat_h = GraphQLHandler(
        base=RpCatalogBase,
        session_factory=cat_sf,
        auto_query_config=AutoQueryConfig(),
        service_name="rp_catalog",
    )
    composite = Starlette(routes=[Mount("/rp_reviews", app=build_federable_app(rev_h))])
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=composite), base_url="http://test"
    )
    try:
        await cat_h.er.initialize(transport=GraphQLTransport(client=client))
        yield cat_h.er.create_resolver()
    finally:
        await client.aclose()
        await cat_engine.dispose()
        await rev_engine.dispose()


@pytest_asyncio.fixture(scope="module")
async def remote_paged_resolver():
    """One federation for the whole module.

    Module-scoped on purpose: the module-level ``RpReviewDTO`` has a RemoteRef
    source, which binds to the ``RpReview`` class materialized by the FIRST
    ``initialize()`` in the process. A second federation materializes a new
    class, the DTO no longer matches it, and its ``reviews`` field is skipped
    silently — so both tests share this stack (one Resolver instance per call).
    """
    async with _remote_paged_stack() as ResolverCls:
        yield ResolverCls


class TestTopLevelRemotePagedAutoLoad:
    async def test_dto_paged_is_honored_on_remote_paged_relationship(self, remote_paged_resolver):
        out = await remote_paged_resolver().resolve([RpProductDTO(id=1, name="P1")])
        assert out[0].reviews is not None
        # Ordered by HIGHEST rating desc, windowed to Paged(limit=2) -> R5, R4.
        assert [r.title for r in out[0].reviews] == ["R5", "R4"]

    async def test_remote_paged_dto_field_without_paged_fails_on_the_mounter(
        self, remote_paged_resolver
    ):
        """The same field without ``Paged(...)`` used to fall through to the
        member's unpaged root and return all five rows, silently."""
        with pytest.raises(ValueError, match="pagination intent is required"):
            await remote_paged_resolver().resolve([RpProductDTOUnpaged(id=1, name="P1")])


# ──────────────────────────────────────────────────────────
# 3 & 4. Pagination validation edge cases (#170 §3)
# ──────────────────────────────────────────────────────────


class TestPaginationValidationEdges:
    def test_paged_override_ignores_boolean_limit_and_offset(self):
        assert _PagedOverride.from_dict({"limit": True}) is None
        ov = _PagedOverride.from_dict({"limit": 5, "offset": False})
        assert ov is not None
        assert ov.limit == 5
        assert ov.offset is None

    @pytest.mark.usefixtures("test_db")
    async def test_local_page_loader_rejects_unknown_order_profile(self):
        loader_cls = create_page_one_to_many_loader(
            source_kls=FixtureUser,
            rel_name="tasks",
            target_kls=FixtureTask,
            target_fk_col_name="owner_id",
            sort_field="id",
            pk_col_name="id",
            session_factory=get_test_session_factory(),
        )
        with pytest.raises(ValueError, match="Unknown order profile"):
            await loader_cls().batch_load_fn(
                [PageLoadCommand(fk_value=1, page_args=PageArgs(limit=1), order="BOGUS")]
            )
