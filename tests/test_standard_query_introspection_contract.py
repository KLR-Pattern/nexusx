"""The roots ``add_standard_queries`` generates are honest about themselves (#168 E1).

* ``page_by_<key>_in`` annotates its return as ``list[KeyedPaginatedPackage]``;
* every generated root exposes matching ``__annotations__`` and ``__signature__``;
* calling ``add_standard_queries`` (or constructing a second ``GraphQLHandler``)
  with a new session factory binds each caller to its own database engine.
"""

import inspect

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import Field, SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from nexusx import AutoQueryConfig, BatchPageConfig, GraphQLHandler, OrderTerm, PageOrder
from nexusx.annotation_utils import unwrap_func
from nexusx.loader.pagination import KeyedPaginatedPackage
from nexusx.standard_queries import add_standard_queries
from tests.conftest import get_test_session_factory


class SqBase(SQLModel):
    pass


class SqReview(SqBase, table=True):
    __tablename__ = "sq_review"
    __federation_keys__ = ["product_id"]
    __pagination_orders__ = BatchPageConfig(
        default_order="NEWEST",
        orders={"NEWEST": PageOrder([OrderTerm("id", "desc")])},
    )

    id: int | None = Field(default=None, primary_key=True)
    product_id: int
    rating: int = 0


class SqNoteBase(SQLModel):
    pass


class SqNote(SqNoteBase, table=True):
    """A second entity so the session-factory test does not share class state."""

    __tablename__ = "sq_note"

    id: int | None = Field(default=None, primary_key=True)
    body: str = ""


SqBase.model_rebuild()
SqNoteBase.model_rebuild()


def _generated_review_roots() -> dict[str, object]:
    add_standard_queries([SqReview], AutoQueryConfig(), get_test_session_factory())
    return {
        name: unwrap_func(getattr(SqReview, name))
        for name in ("by_id", "by_filter", "by_product_id_in", "page_by_product_id_in")
    }


def test_page_root_return_annotation_is_the_typed_package():
    roots = _generated_review_roots()
    assert roots["page_by_product_id_in"].__annotations__["return"] == list[KeyedPaginatedPackage]


def test_every_generated_root_declares_what_its_signature_exposes():
    for name, func in _generated_review_roots().items():
        annotated = set(func.__annotations__) - {"return"}
        signed = set(inspect.signature(func).parameters) - {"cls"}
        assert annotated == signed, f"{name}: annotations {sorted(annotated ^ signed)} mismatch"


async def test_standard_queries_follow_the_session_factory_that_added_them(tmp_path):
    async def _db(tag: str, body: str):
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/{tag}.db")
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with factory() as session:
            session.add(SqNote(id=1, body=body))
            await session.commit()
        return engine, factory

    first_engine, first = await _db("first", "from-first")
    second_engine, second = await _db("second", "from-second")
    try:
        h1 = GraphQLHandler(
            base=SqNoteBase, session_factory=first, auto_query_config=AutoQueryConfig(),
        )
        h2 = GraphQLHandler(
            base=SqNoteBase, session_factory=second, auto_query_config=AutoQueryConfig(),
        )
        row = await SqNote.by_id(id=1)
        assert row is not None and row.body == "from-second", (
            "the roots added last must query the session factory that added them, "
            f"got {row.body if row else None!r}"
        )
        # Both handlers keep their own bound roots and query their own engines concurrently.
        r1 = await h1.execute("{ SqNote { by_id(id: 1) { body } } }")
        r2 = await h2.execute("{ SqNote { by_id(id: 1) { body } } }")
        assert r1["data"]["SqNote"]["by_id"]["body"] == "from-first"
        assert r2["data"]["SqNote"]["by_id"]["body"] == "from-second"
    finally:
        await first_engine.dispose()
        await second_engine.dispose()
