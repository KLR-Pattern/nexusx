"""Page-loader batches are isolated per window and per request.

A paginated relationship's DataLoader instance is request-scoped state: one
aiodataloader batch queue carries one window. These tests pin the invariant
that two loads of the same paginated relationship with different page args
never share a batch — wherever the two loads come from:

* one query, two paths to the same relationship at the same BFS level
  (``posts.items[].author.posts(limit: 9)`` and ``reviews.items[].author.posts(limit: 5)``)
  — deterministic;
* two requests in flight on one handler (the documented
  ``Resolver = er.create_resolver()`` singleton usage) — the interleaving is
  pinned with a barrier inside ``get_all`` so both requests are past their
  cache reset and suspended in the same tick when they fetch the loader;
* the same single-request case through a ``ComposedErManager`` (its loader
  lookup delegates to the member);
* the loader itself: a batch carrying different page args must raise instead
  of silently applying the first command's window (defence in depth).

Before the request-scoped ``ResolveScope`` (issue #164) the instances lived in
the process-level ``ErManager._loader_instances``; two same-tick loads shared
one instance, were merged into one batch, and ``batch_load_fn`` applied
``first_cmd.page_args`` to both — one caller silently received the other's
window. The homogeneous-batch test passes before and after: it validates the
fixture, so a regression here fails for the right reason.
"""

import asyncio
from typing import Optional

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Field, Relationship, SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession

from nexusx import ComposedErManager, ErManager, GraphQLHandler, query
from nexusx.loader.pagination import PageArgs, PageLoadCommand

# ──────────────────────────────────────────────────────────
# Fixtures — one user with 12 posts + 1 review, one user with 2 posts
# ──────────────────────────────────────────────────────────


class IsoBase(SQLModel):
    pass


class IsoPost(IsoBase, table=True):
    __tablename__ = "iso_post"

    id: int | None = Field(default=None, primary_key=True)
    author_id: int = Field(foreign_key="iso_user.id")
    author: Optional["IsoUser"] = Relationship(back_populates="posts")


class IsoReview(IsoBase, table=True):
    __tablename__ = "iso_review"

    id: int | None = Field(default=None, primary_key=True)
    author_id: int = Field(foreign_key="iso_user.id")
    author: Optional["IsoUser"] = Relationship(back_populates="reviews")


class IsoUserTag(IsoBase, table=True):
    __tablename__ = "iso_user_tag"

    user_id: int = Field(foreign_key="iso_user.id", primary_key=True)
    tag_id: int = Field(foreign_key="iso_tag.id", primary_key=True)


class IsoTag(IsoBase, table=True):
    __tablename__ = "iso_tag"

    id: int | None = Field(default=None, primary_key=True)
    users: list["IsoUser"] = Relationship(
        back_populates="tags",
        link_model=IsoUserTag,
    )


class IsoUser(IsoBase, table=True):
    __tablename__ = "iso_user"

    id: int | None = Field(default=None, primary_key=True)
    name: str = ""

    # Both lists declare order_by → both are local paginated relationships.
    posts: list[IsoPost] = Relationship(
        back_populates="author",
        sa_relationship_kwargs={"order_by": "IsoPost.id"},
    )
    reviews: list[IsoReview] = Relationship(
        back_populates="author",
        sa_relationship_kwargs={"order_by": "IsoReview.id"},
    )
    tags: list[IsoTag] = Relationship(
        back_populates="users",
        link_model=IsoUserTag,
        sa_relationship_kwargs={"order_by": "IsoTag.id"},
    )

    @query
    async def get_all(cls) -> list["IsoUser"]:
        async with SESSION_FACTORY() as session:
            rows = list((await session.exec(select(cls))).all())
        # Test-controlled barrier (see ``_arm_gate``). It sits AFTER the query and
        # the session close on purpose: from here until the page loader's
        # ``load_many`` there is no I/O await, so once the requests are released
        # their BFS jobs run in the same tick and land in one aiodataloader batch
        # deterministically (the natural race only hits this ~2 runs out of 3).
        if _GATE["event"] is not None:
            _GATE["arrived"] += 1
            if _GATE["arrived"] >= _GATE["expected"]:
                _GATE["event"].set()
            await _GATE["event"].wait()
        return rows


IsoBase.model_rebuild()

engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    poolclass=StaticPool,
)
SESSION_FACTORY = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
handler = GraphQLHandler(base=IsoBase, session_factory=SESSION_FACTORY)

ENTITIES = [IsoUser, IsoPost, IsoReview, IsoTag, IsoUserTag]

# Barrier state shared with ``IsoUser.get_all`` (module-level because the method
# is defined at import time).
_GATE: dict = {"event": None, "expected": 0, "arrived": 0}


def _arm_gate(expected: int) -> None:
    """Pin ``expected`` requests at the barrier. Must be called inside the loop."""
    _GATE.update(event=asyncio.Event(), expected=expected, arrived=0)


def _disarm_gate() -> None:
    _GATE.update(event=None, expected=0, arrived=0)


@pytest_asyncio.fixture(scope="module", autouse=True)
async def _seed():
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)
    async with SESSION_FACTORY() as session:
        session.add(
            IsoUser(
                id=1,
                name="u1",
                posts=[IsoPost(id=i, author_id=1) for i in range(1, 13)],
                reviews=[IsoReview(id=1, author_id=1)],
                tags=[IsoTag(id=i) for i in range(1, 13)],
            )
        )
        session.add(
            IsoUser(
                id=2,
                name="u2",
                posts=[IsoPost(id=i, author_id=2) for i in range(13, 15)],
                tags=[IsoTag(id=i) for i in range(13, 15)],
            )
        )
        await session.commit()
    yield
    await engine.dispose()


# ──────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────

_PAGE = "posts(limit: %d) { items { id } pagination { has_more total_count } }"

# Two paths to User.posts at the same BFS level (posts.items[].author and
# reviews.items[].author both yield User at level 2 → two jobs for ``posts`` at
# level 3, run in one asyncio.gather), with different limits.
QUERY_TWO_PATHS = (
    "{ IsoUser { get_all { id "
    f"posts(limit: 1) {{ items {{ id author {{ {_PAGE % 9} }} }} }} "
    f"reviews(limit: 1) {{ items {{ author {{ {_PAGE % 5} }} }} }} "
    "} } }"
)


def _ids(page: dict) -> list[int]:
    return [item["id"] for item in page["items"]]


def _user(result: dict, uid: int = 1) -> dict:
    assert not result.get("errors"), result.get("errors")
    return next(u for u in result["data"]["IsoUser"]["get_all"] if u["id"] == uid)


def _assert_window(page: dict, limit: int, *, total: int = 12) -> None:
    assert _ids(page) == list(range(1, limit + 1))
    assert page["pagination"] == {"has_more": total > limit, "total_count": total}


# ──────────────────────────────────────────────────────────
# End to end
# ──────────────────────────────────────────────────────────


class TestSingleRequest:
    async def test_two_paths_to_one_relationship_keep_their_own_windows(self):
        """Deterministic: the limit=5 path must not receive the limit=9 window."""
        res = await handler.execute(QUERY_TWO_PATHS)
        user = _user(res)
        _assert_window(user["posts"]["items"][0]["author"]["posts"], 9)
        _assert_window(user["reviews"]["items"][0]["author"]["posts"], 5)


class TestConcurrentRequests:
    async def test_requests_on_one_handler_keep_their_own_windows(self):
        """Two requests in flight on one handler (the documented singleton usage)."""
        _arm_gate(expected=2)
        try:
            r2, r7 = await asyncio.wait_for(
                asyncio.gather(
                    handler.execute("{ IsoUser { get_all { id " + _PAGE % 2 + " } } }"),
                    handler.execute("{ IsoUser { get_all { id " + _PAGE % 7 + " } } }"),
                ),
                timeout=15,
            )
        finally:
            _disarm_gate()
        _assert_window(_user(r2)["posts"], 2)
        _assert_window(_user(r7)["posts"], 7)


class TestComposedManager:
    async def test_two_paths_keep_their_own_windows_through_composed_manager(self):
        """The composed manager's lookup delegates to the member; same invariant."""
        er = ErManager(session_factory=SESSION_FACTORY, entities=ENTITIES)
        composed = ComposedErManager(members=[er])
        composed_handler = GraphQLHandler(
            er_manager=composed,
            entities=ENTITIES,
            session_factory=SESSION_FACTORY,
        )
        res = await composed_handler.execute(QUERY_TWO_PATHS)
        user = _user(res)
        _assert_window(user["posts"]["items"][0]["author"]["posts"], 9)
        _assert_window(user["reviews"]["items"][0]["author"]["posts"], 5)


# ──────────────────────────────────────────────────────────
# Loader level: the guard behind the scope
# ──────────────────────────────────────────────────────────


def _page_loader(rel_name: str):
    """The real wired page loader instance for ``IsoUser.<rel_name>``."""
    rel_info = handler.er.get_relationship(IsoUser, rel_name)
    assert rel_info is not None and rel_info.is_paginated, rel_info
    return rel_info.page_loader()


@pytest.mark.parametrize("rel_name", ["posts", "tags"])  # O2M and M2M page loaders
async def test_mixed_page_args_in_one_batch_are_rejected(rel_name: str):
    """A batch carrying different page args must raise, not use the first command's."""
    loader = _page_loader(rel_name)
    with pytest.raises(ValueError):
        await loader.batch_load_fn(
            [
                PageLoadCommand(fk_value=1, page_args=PageArgs(limit=2)),
                PageLoadCommand(fk_value=1, page_args=PageArgs(limit=7)),
            ]
        )


@pytest.mark.parametrize("rel_name", ["posts", "tags"])
async def test_several_keys_with_the_same_window_are_served(rel_name: str):
    """Fixture sanity: one window for several keys is the normal, supported batch."""
    loader = _page_loader(rel_name)
    packages = await loader.batch_load_fn(
        [
            PageLoadCommand(fk_value=1, page_args=PageArgs(limit=2)),
            PageLoadCommand(fk_value=2, page_args=PageArgs(limit=2)),
        ]
    )
    assert [(len(p.items), p.pagination.has_more, p.pagination.total_count) for p in packages] == [
        (2, True, 12),  # user 1: 12 rows
        (2, False, 2),  # user 2: 2 rows
    ]
