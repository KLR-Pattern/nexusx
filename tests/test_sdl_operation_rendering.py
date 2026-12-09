"""``SDLGenerator.generate_operation_sdl`` renders the same schema as ``generate``.

It is the third render path (MCP ``get_query_schema``), but it reads instance
state that only ``generate()`` assigns (``_loader_registry``,
``_fed_order_field_name``) and takes no registry at construction. On a fresh
generator a paginated relationship therefore renders as a flat list with no
volume arguments — an agent reading the operation SDL cannot tell the field is
paginated, and a query built from it is rejected by the executor.
"""

from typing import Optional

import pytest
from sqlmodel import Field, Relationship, SQLModel

from nexusx import ErManager, query
from nexusx.sdl_generator import SDLGenerator
from tests.conftest import get_test_session_factory


class SdlBase(SQLModel):
    pass


class SdlPost(SdlBase, table=True):
    __tablename__ = "sdl_post"

    id: int | None = Field(default=None, primary_key=True)
    author_id: int = Field(foreign_key="sdl_user.id")
    author: Optional["SdlUser"] = Relationship(back_populates="posts")


class SdlUser(SdlBase, table=True):
    __tablename__ = "sdl_user"

    id: int | None = Field(default=None, primary_key=True)
    name: str = ""
    posts: list[SdlPost] = Relationship(
        back_populates="author",
        sa_relationship_kwargs={"order_by": "SdlPost.id"},
    )

    @query
    async def get_all(cls) -> list["SdlUser"]:
        return []


SdlBase.model_rebuild()


@pytest.mark.xfail(


    strict=True, reason="#168 D2 — generate_operation_sdl depends on state set only by generate()"


)
def test_operation_sdl_renders_pagination_without_a_prior_generate_call():
    er = ErManager(
        entities=[SdlUser, SdlPost], session_factory=get_test_session_factory(),
    )
    # The registry is a construction input, not a side effect of generate().
    generator = SDLGenerator([SdlUser, SdlPost], loader_registry=er)
    sdl = generator.generate_operation_sdl("SdlUser", "get_all", "Query")
    assert "posts(limit: Int" in sdl, sdl
    assert "SdlPostResult!" in sdl, sdl
