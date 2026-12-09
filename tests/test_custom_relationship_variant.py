"""A user-declared relationship is its own variant, not a local SQL one.

``Relationship(fk=…, target=…, loader=fn)`` on an entity is an opaque batch
function: it has no SQL behind it, so "can this relationship window at all?"
has no meaning for it. Today ``_build_custom_relationship_info`` models it as
``LocalRelationship(direction="CUSTOM")`` — ``can_paginate`` is inherited as
``True``, and three consumers special-case ``direction == "CUSTOM"`` to
compensate. The variant layer's own rule is "the type is the discriminator";
this test pins the fifth variant.
"""

import pytest
from sqlmodel import Field, SQLModel

import nexusx.loader.registry
from nexusx import ErManager, Relationship
from tests.conftest import get_test_session_factory


class CuBase(SQLModel):
    pass


class CuTag(CuBase, table=True):
    __tablename__ = "cu_tag"

    id: int | None = Field(default=None, primary_key=True)
    name: str = ""


async def _tags_by_user(keys: list[int]) -> list[list[CuTag]]:
    return [[CuTag(id=1, name="a")] for _ in keys]


class CuUser(CuBase, table=True):
    __tablename__ = "cu_user"

    id: int | None = Field(default=None, primary_key=True)
    name: str = ""
    __relationships__ = [
        Relationship(fk="id", target=list[CuTag], name="tags", loader=_tags_by_user),
    ]


@pytest.mark.xfail(


    strict=True, reason="#168 A4 — custom relationships are LocalRelationship(direction='CUSTOM')"


)
def test_custom_relationship_is_its_own_variant():
    CustomRelationship = getattr(nexusx.loader.registry, "CustomRelationship", None)
    assert CustomRelationship is not None, (
        "a user-declared loader is not a local SQL relationship; it should not be "
        "LocalRelationship(direction='CUSTOM')"
    )
    er = ErManager(entities=[CuUser, CuTag], session_factory=get_test_session_factory())
    rel_info = er.get_relationship(CuUser, "tags")
    assert isinstance(rel_info, CustomRelationship)
    # An opaque loader cannot window — the inherited `True` is wrong.
    assert rel_info.can_paginate is False
    assert rel_info.is_paginated is False
