"""``SDLGenerator.generate_operation_sdl`` renders the same schema as ``generate`` (#168 D2).

It is the third render path (MCP ``get_query_schema``), taking ``loader_registry``
at construction so paginated relationships render with volume arguments and
Result types without requiring a prior ``generate()`` call.
"""

from typing import Optional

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


def test_operation_sdl_renders_pagination_without_a_prior_generate_call():
    er = ErManager(
        entities=[SdlUser, SdlPost], session_factory=get_test_session_factory(),
    )
    generator = SDLGenerator([SdlUser, SdlPost], loader_registry=er)
    sdl = generator.generate_operation_sdl("SdlUser", "get_all", "Query")
    assert sdl is not None
    assert "posts(limit: Int" in sdl, sdl
    assert "SdlPostResult!" in sdl, sdl
