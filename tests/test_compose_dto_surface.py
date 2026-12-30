"""Compose output DTO surface: ``Field(exclude=True)`` and ``@computed_field``.

Port of pydantic-resolve #333: output OBJECT types mirror the serialized DTO
surface (``model_dump()`` / FastAPI ``response_model``) — excluded fields are
omitted from the SDL and rejected at projection; computed-field properties are
included in the SDL and selectable (including computed fields returning nested
DTOs, which register for sub-selection). Input OBJECT types keep the
``model_fields`` surface and never expose computed fields.
"""

from __future__ import annotations

import pytest
from pydantic import BaseModel, Field, computed_field

from nexusx.decorator import query
from nexusx.use_case.business import UseCaseService
from nexusx.use_case.compose_executor import execute_compose_query
from nexusx.use_case.compose_schema import build_compose_schema
from nexusx.use_case.types import UseCaseAppConfig


class OwnerRef(BaseModel):
    name: str


class Board(BaseModel):
    id: int
    title: str
    # Serialized output omits this (model_dump / response_model parity).
    secret: str = Field(exclude=True)
    tags: list[str] = Field(default_factory=list)

    @computed_field
    @property
    def slug(self) -> str:
        return f"board-{self.id}"

    @computed_field
    @property
    def owner(self) -> OwnerRef:
        return OwnerRef(name="root")


class BoardService(UseCaseService):
    @query
    async def list_boards(cls) -> list[Board]:
        return [
            Board(id=1, title="alpha", secret="s1"),
            Board(id=2, title="beta", secret="s2"),
        ]


class AdminService(UseCaseService):
    """Makes ``Board`` dual-use (return + arg) so the input side renames."""

    @query
    async def create_board(cls, board: Board) -> Board:
        return board


@pytest.fixture
def app() -> UseCaseAppConfig:
    return UseCaseAppConfig(name="boards", services=[BoardService, AdminService])


@pytest.fixture
def schema(app: UseCaseAppConfig):
    return build_compose_schema(app)


# ──────────────────────────────────────────────────────────────────────
# Schema surface (OBJECT vs INPUT_OBJECT)
# ──────────────────────────────────────────────────────────────────────


class TestObjectSurface:
    def test_excluded_field_omitted_computed_included(self, schema) -> None:
        board = schema.registry["Board"]
        assert board.kind == "OBJECT"
        names = [f.name for f in board.fields]
        # model_fields order (secret skipped), computed fields appended.
        assert names == ["id", "title", "tags", "slug", "owner"]

    def test_computed_field_type_refs(self, schema) -> None:
        board = schema.registry["Board"]
        by_name = {f.name: f for f in board.fields}
        assert by_name["slug"].type_ref.of_type.name == "String"
        # Computed field returning a nested DTO registers it for sub-selection.
        assert by_name["owner"].type_ref.of_type.name == "OwnerRef"
        assert "OwnerRef" in schema.registry

    def test_method_sdl_omits_excluded_and_defines_computed(self, schema) -> None:
        sdl = schema.render_method_sdl("BoardService", "list_boards")
        assert sdl is not None
        assert "secret" not in sdl
        assert "slug: String!" in sdl
        assert "owner: OwnerRef!" in sdl
        assert "type OwnerRef {" in sdl

    def test_introspection_omits_excluded(self, schema) -> None:
        from nexusx.use_case.compose_executor import compose_introspect

        result = compose_introspect(
            schema, '{ __type(name: "Board") { fields { name } } }'
        )
        payload = result["data"]["__type"]
        assert payload is not None
        names = [f["name"] for f in payload["fields"]]
        assert "secret" not in names
        assert "slug" in names
        assert "owner" in names


class TestInputSurface:
    def test_dual_use_input_keeps_model_fields_surface(self, schema) -> None:
        board_input = schema.registry["BoardInput"]
        assert board_input.kind == "INPUT_OBJECT"
        names = [f.name for f in board_input.input_fields]
        # Input keeps the full model_fields surface — exclude is an
        # output-serialization concept, and computed fields never appear.
        assert names == ["id", "title", "secret", "tags"]
        assert "slug" not in names
        assert "owner" not in names


# ──────────────────────────────────────────────────────────────────────
# Projection (compose_query)
# ──────────────────────────────────────────────────────────────────────


class TestProjection:
    async def test_computed_fields_selectable(self, app, schema) -> None:
        result = await execute_compose_query(
            app,
            schema,
            "{ BoardService { list_boards { id slug owner { name } } } }",
        )
        assert result["errors"] == []
        boards = result["data"]["BoardService"]["list_boards"]
        assert [b.slug for b in boards] == ["board-1", "board-2"]
        assert boards[0].owner.name == "root"
        # Only the selected fields come back.
        assert set(boards[0].model_dump().keys()) == {"id", "slug", "owner"}
        assert boards[0].model_dump()["owner"] == {"name": "root"}

    async def test_excluded_field_rejected_as_unknown(self, app, schema) -> None:
        result = await execute_compose_query(
            app,
            schema,
            "{ BoardService { list_boards { id secret } } }",
        )
        assert result["data"] == {"BoardService": {"list_boards": None}}
        assert len(result["errors"]) == 1
        assert "Unknown field 'secret'" in result["errors"][0]["message"]
        assert result["errors"][0]["extensions"]["code"] == "QUERY_FAILED"

    async def test_input_object_ignores_extra_computed_key(
        self, app, schema
    ) -> None:
        # Computed fields are output-only; the input surface is the contract
        # (TestInputSurface). An extra key in an input object literal is
        # ignored by pydantic's default extra=ignore — it does not leak into
        # the validated argument.
        result = await execute_compose_query(
            app,
            schema,
            '{ AdminService { create_board(board: {id: 1, title: "t", '
            'secret: "s", slug: "board-1"}) { id } } }',
        )
        assert result["errors"] == []
        assert result["data"]["AdminService"]["create_board"].id == 1
