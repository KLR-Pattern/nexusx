"""``PaginatedPackage`` has one shape, whatever produced it.

A page is ``PaginatedPackage(items, pagination)`` and ``pagination`` is a
``Pagination`` model — that is what the local page loaders and the
``page_by_<key>_in`` roots return. The federation page loaders still put a bare
``dict`` there, so every consumer duck-types (``hasattr(pagination,
"model_dump")``, ``coerce_to_dict(...)``). These tests pin the single-shape
contract and two "illegal states" around it: a keyed package always knows its
join key, and a page command never carries an unknown sort direction.
"""

import pytest
from pydantic import create_model

from nexusx.federation.remote_loader import create_paginated_remote_loader
from nexusx.loader.factories import create_page_one_to_many_loader
from nexusx.loader.pagination import (
    KeyedPaginatedPackage,
    PageArgs,
    Paged,
    PageLoadCommand,
    PaginatedPackage,
    Pagination,
)
from nexusx.loader.scope import ResolveScope
from nexusx.query_parser import FieldSelection
from tests.conftest import FixtureTask, FixtureUser, get_test_session_factory


class _FakeTransport:
    """Stand-in for FederationTransport returning one canned member page."""

    def __init__(self, response):
        self.response = response

    async def post_json(self, url, body):
        return self.response

    async def get_json(self, url):
        return {}

    async def close(self):
        pass


PagReview = create_model(
    "PagReview",
    product_id=(int | None, None),
    title=(str | None, None),
)

_PAGE_RESPONSE = {"data": {"PagReview": {"page_by_product_id_in": [
    {
        "product_id": 1,
        "items": [{"product_id": 1, "title": "R1"}],
        "pagination": {"has_more": False, "total_count": 1},
    },
]}}}


def _items_selection() -> FieldSelection:
    return FieldSelection(
        name="PagReview",
        sub_fields={
            "items": FieldSelection(name="items", sub_fields={
                "title": FieldSelection(name="title"),
            }),
            "pagination": FieldSelection(name="pagination", sub_fields={
                "has_more": FieldSelection(name="has_more"),
                "total_count": FieldSelection(name="total_count"),
            }),
        },
    )


class TestPaginationModelEverywhere:
    @pytest.mark.usefixtures("test_db")
    async def test_local_page_loader_returns_a_pagination_model(self):
        loader_cls = create_page_one_to_many_loader(
            source_kls=FixtureUser, rel_name="tasks", target_kls=FixtureTask,
            target_fk_col_name="owner_id", sort_field="id", pk_col_name="id",
            session_factory=get_test_session_factory(),
        )
        page_args = PageArgs(limit=1)
        packages = await loader_cls().batch_load_fn([
            PageLoadCommand(fk_value=1, page_args=page_args),
            PageLoadCommand(fk_value=999, page_args=page_args),
        ])
        assert all(isinstance(p, PaginatedPackage) for p in packages)
        assert all(isinstance(p.pagination, Pagination) for p in packages)

    @pytest.mark.xfail(strict=True, reason="#168 A3 — federation page loader returns a dict")
    async def test_federation_page_loader_returns_a_pagination_model(self):
        loader_cls = create_paginated_remote_loader(
            typename="PagReview", join_remote="product_id", endpoint="http://test",
            target_cls=PagReview, transport=_FakeTransport(_PAGE_RESPONSE),
            arg_name="product_id_list", default_order="NEWEST",
        )
        loader = ResolveScope().remote(
            loader_cls, selection=_items_selection(), page_params=Paged(limit=5),
        )
        results = await loader.load_many([1])
        assert isinstance(results[0], PaginatedPackage)
        assert isinstance(results[0].pagination, Pagination)


@pytest.mark.xfail(
    strict=True, reason="#168 A3 — keyed package without a key / unknown direction accepted"
)
class TestIllegalStatesAroundThePackage:
    def test_keyed_package_always_knows_its_join_key(self):
        with pytest.raises(TypeError):
            KeyedPaginatedPackage(items=[], pagination=Pagination())  # no fk_field

    def test_page_command_rejects_an_unknown_sort_direction(self):
        with pytest.raises(ValueError):
            PageLoadCommand(
                fk_value=1, page_args=PageArgs(limit=1), direction="sideways",
            )
