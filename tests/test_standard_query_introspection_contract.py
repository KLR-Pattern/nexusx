"""The roots ``add_standard_queries`` generates are honest about themselves.

Each generated root is a classmethod with hand-written ``__annotations__`` and
(usually) a ``__signature__``. Three things reviewers kept tripping over:

* ``page_by_<key>_in`` annotates its return as ``list[dict]`` while it returns
  ``list[KeyedPaginatedPackage]`` — the type system cannot see the package;
* the four roots do not agree on whether ``__signature__`` is written at all
  (``by_filter`` has none), and ``by_filter``'s annotations do not mention its
  ``limit`` parameter;
* the roots are attached to the **entity class** once, with the first caller's
  session factory captured in the closure — a second handler over the same
  entities (multi-app, or just a second test) silently queries the first
  handler's engine.
"""

import inspect

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import Field, SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from nexusx import AutoQueryConfig, BatchPageConfig, OrderTerm, PageOrder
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


class SqNote(SqBase, table=True):
    """A second entity so the session-factory test does not share class state."""

    __tablename__ = "sq_note"

    id: int | None = Field(default=None, primary_key=True)
    body: str = ""


SqBase.model_rebuild()

_E1 = "#168 E1 — generated roots: wrong annotations, first session factory captured"
pytestmark = pytest.mark.xfail(strict=True, reason=_E1)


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
        add_standard_queries([SqNote], AutoQueryConfig(), first)
        add_standard_queries([SqNote], AutoQueryConfig(), second)
        row = await SqNote.by_id(id=1)
        assert row is not None and row.body == "from-second", (
            "the roots added last must query the session factory that added them, "
            f"got {row.body if row else None!r}"
        )
    finally:
        await first_engine.dispose()
        await second_engine.dispose()
