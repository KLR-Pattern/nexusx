"""``ErManager`` freezes on first use — never while a ``GraphQLHandler`` is built.

``create_resolver()`` freezes the registry by contract, so
``add_virtual_entities()`` cannot change loader wiring once requests run. Both
request paths reach it lazily: entity-first at the first ``execute_query``,
the γ DTO batch roots at their first ``by_<key>_in`` call. Building the batch
roots' Resolver class inside ``GraphQLHandler.__init__`` froze the manager at
construction time for a while, which turned the legal sequence
``handler = GraphQLHandler(...)`` → ``handler.er.add_virtual_entities(...)``
into a ``RuntimeError`` (#169 review).
"""

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Field, SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from nexusx import AutoQueryConfig, DefineSubset, GraphQLHandler, SubsetConfig


class FtBase(SQLModel):
    pass


class FtNote(FtBase, table=True):
    __tablename__ = "ft_note"
    __federation_keys__ = ["id"]

    id: int | None = Field(default=None, primary_key=True)
    body: str = ""


FtBase.model_rebuild()


class FtNoteDTO(DefineSubset):
    __subset__ = SubsetConfig(kls=FtNote, fields=["id", "body"], federation_public=True)


class FtVirtual(BaseModel):
    x: int = 0


def _stack():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, session_factory


async def _create_tables(engine):
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)


class TestFreezeTiming:
    async def test_handler_construction_leaves_the_registry_unfrozen(self):
        engine, session_factory = _stack()
        try:
            await _create_tables(engine)
            handler = GraphQLHandler(
                base=FtBase, session_factory=session_factory, auto_query_config=AutoQueryConfig(),
            )
            # The γ batch roots are registered at startup …
            assert "FtNoteDTO" in handler.er.dto_batch_roots
            # … but building them must not count as "first use".
            assert handler.er.frozen is False
            handler.er.add_virtual_entities([FtVirtual])  # legal until the first request
            assert handler.er.has_entity(FtVirtual)
        finally:
            await engine.dispose()

    async def test_dto_batch_root_freezes_on_its_first_call(self):
        engine, session_factory = _stack()
        try:
            await _create_tables(engine)
            async with session_factory() as session:
                session.add(FtNote(id=1, body="b"))
                await session.commit()
            handler = GraphQLHandler(
                base=FtBase, session_factory=session_factory, auto_query_config=AutoQueryConfig(),
            )
            by_key_in, join_key = handler.er.dto_batch_roots["FtNoteDTO"]
            assert handler.er.frozen is False

            rows = await by_key_in([1])

            assert [r["body"] for r in rows] == ["b"]
            assert rows[0][join_key] == 1
            assert handler.er.frozen is True
        finally:
            await engine.dispose()
