"""Tests for QueryExecutor — GraphQL query execution with DataLoader resolution."""

from __future__ import annotations

import pytest
from graphql import DocumentNode, parse
from sqlmodel import Field, SQLModel, select

from nexusx.decorator import mutation, query
from nexusx.execution.query_executor import QueryExecutor
from nexusx.loader.pagination import KeyedPaginatedPackage, Pagination
from nexusx.loader.registry import ErManager
from nexusx.loader.scope import ResolveScope
from nexusx.query_parser import FieldSelection, QueryParser
from nexusx.response_builder import get_relationship_names
from nexusx.utils.type_utils import get_fk_fields
from tests.conftest import (
    FixtureSprint,
    FixtureTask,
    FixtureUser,
    get_test_session_factory,
)

# ──────────────────────────────────────────────────────────
# Helper: build executor + parse selections
# ──────────────────────────────────────────────────────────


def _make_executor(
    entities=None, session_factory=None
) -> QueryExecutor:
    if entities is None:
        entities = [FixtureUser, FixtureSprint, FixtureTask]
    if session_factory is None:
        session_factory = get_test_session_factory()
    registry = ErManager(
        entities=entities,
        session_factory=session_factory,
    )
    return QueryExecutor(registry)


def _get_bound_method(entity_cls, method_name: str):
    """Get the bound classmethod from a @query/@mutation decorated method.

    getattr on a classmethod returns a bound method where cls is already
    bound, so the executor can call method(**args) without passing cls.
    """
    return getattr(entity_cls, method_name)


def _parse(query_str: str) -> tuple[DocumentNode, dict[str, FieldSelection]]:
    """Parse query string once; return (document, selections) for executor."""
    document = parse(query_str)
    return document, QueryParser().parse_document(document)


# ──────────────────────────────────────────────────────────
# Tests
# ──────────────────────────────────────────────────────────


class TestResolveResultFederationBranching:
    """H2 regression: federation pagination-root routing is decided by the
    ``is_pagination_root`` flag (derived from ``func._pagination_root`` before
    the method runs), NOT by sniffing the result shape. A plain query that
    happens to return ``list[dict]`` rows carrying ``items``+``pagination``
    keys must NOT be misrouted into the pagination-root branch (which would
    flatten ``items`` and drop the row structure)."""

    async def test_non_pagination_root_passes_rows_verbatim(
        self, monkeypatch
    ) -> None:
        executor = _make_executor()
        calls: list = []

        async def fake_bfs(nodes, entity, sel, scope=None):
            calls.append(list(nodes))

        monkeypatch.setattr(executor, "_dispatch_entity_fields", fake_bfs)

        field_sel = FieldSelection(
            name="X",
            sub_fields={
                "items": FieldSelection(name="items"),
                "pagination": FieldSelection(name="pagination"),
            },
        )
        rows = [
            KeyedPaginatedPackage(
                fk_field="id", items=[{"k": 1}], pagination=Pagination(has_more=False)
            ),
            KeyedPaginatedPackage(
                fk_field="id", items=[{"k": 2}], pagination=Pagination(has_more=False)
            ),
        ]

        # Not a pagination root → rows go through verbatim. Before the fix this
        # duck-typed into the pagination-root branch and flattened `items`.
        await executor._resolve_result(
            rows, FixtureUser, field_sel, is_pagination_root=False
        )
        assert calls == [rows]

    async def test_pagination_root_flattens_items(self, monkeypatch) -> None:
        executor = _make_executor()
        calls: list = []

        async def fake_bfs(nodes, entity, sel, scope=None):
            calls.append(list(nodes))

        monkeypatch.setattr(executor, "_dispatch_entity_fields", fake_bfs)

        field_sel = FieldSelection(
            name="X",
            sub_fields={
                "items": FieldSelection(name="items"),
                "pagination": FieldSelection(name="pagination"),
            },
        )
        rows = [
            KeyedPaginatedPackage(
                fk_field="id", items=[{"k": 1}], pagination=Pagination(has_more=False)
            ),
            KeyedPaginatedPackage(
                fk_field="id", items=[{"k": 2}], pagination=Pagination(has_more=False)
            ),
        ]

        # Pagination root → BFS recurses into the flattened items only.
        await executor._resolve_result(
            rows, FixtureUser, field_sel, is_pagination_root=True
        )
        assert calls == [[{"k": 1}, {"k": 2}]]


class TestQueryExecutorBasic:
    @pytest.mark.usefixtures("test_db")
    async def test_execute_simple_query(self):
        """Basic query execution should return data in correct format."""
        executor = _make_executor()
        session_factory = get_test_session_factory()

        class UserQuery(SQLModel, table=False):
            @query
            async def get_all(cls):
                async with session_factory() as session:
                    return list((await session.exec(select(FixtureUser))).all())

        method = _get_bound_method(UserQuery, "get_all")
        query_methods = {"FixtureUser": {"get_all": (FixtureUser, method)}}
        document, parsed = _parse("{ FixtureUser { get_all { id name } } }")

        result = await executor.execute_query(
            document,
            None,
            None,
            parsed,
            query_methods,
            {},
            [FixtureUser, FixtureSprint, FixtureTask],
        )

        assert "data" in result
        assert "FixtureUser" in result["data"]
        users = result["data"]["FixtureUser"]["get_all"]
        assert len(users) == 2
        names = {u["name"] for u in users}
        assert "Alice" in names or "Bob" in names

    @pytest.mark.usefixtures("test_db")
    async def test_execute_mutation(self):
        """Mutation execution should work via mutation_methods."""
        executor = _make_executor()
        session_factory = get_test_session_factory()

        class UserMutation(SQLModel, table=False):
            @mutation
            async def create(cls, name: str):
                async with session_factory() as session:
                    user = FixtureUser(name=name, email=f"{name}@test.com")
                    session.add(user)
                    await session.commit()
                    await session.refresh(user)
                    return user

        method = _get_bound_method(UserMutation, "create")
        mutation_methods = {"FixtureUser": {"create": (FixtureUser, method)}}
        document, parsed = _parse('mutation { FixtureUser { create(name: "Eve") { id name } } }')

        result = await executor.execute_query(
            document,
            None,
            None,
            parsed,
            {},
            mutation_methods,
            [FixtureUser, FixtureSprint, FixtureTask],
        )

        assert "data" in result
        assert result["data"]["FixtureUser"]["create"]["name"] == "Eve"

    async def test_execute_returns_error_on_unknown_field(self):
        """Querying an unknown field should produce an error entry."""
        executor = _make_executor()
        document = parse("{ nonexistent { id } }")

        result = await executor.execute_query(
            document,
            None,
            None,
            {},
            {},
            {},
            [FixtureUser],
        )

        assert "errors" in result
        assert any("nonexistent" in e["message"] for e in result["errors"])

    async def test_execute_handles_exception_in_method(self):
        """Exception in query method should be captured in errors."""
        executor = _make_executor()

        class FailQuery(SQLModel, table=False):
            @query
            async def boom(cls):
                raise RuntimeError("kaboom")

        method = _get_bound_method(FailQuery, "boom")
        query_methods = {"FixtureUser": {"boom": (FixtureUser, method)}}
        document, parsed = _parse("{ FixtureUser { boom { id } } }")

        result = await executor.execute_query(
            document,
            None,
            None,
            parsed,
            query_methods,
            {},
            [FixtureUser],
        )

        assert "errors" in result
        assert any("kaboom" in e["message"] for e in result["errors"])

    async def test_execute_resolver_error_nulls_group_with_code(self):
        """Resolver failure nulls the entity group and tags RESOLVER_ERROR.

        Contract: a failed method must not leave a misleading ``Entity: {}``
        in data (GraphQL null propagation, group granularity), and the error
        carries ``extensions.code`` for machine-side classification.
        """
        executor = _make_executor()

        class FailQuery(SQLModel, table=False):
            @query
            async def boom(cls):
                raise RuntimeError("kaboom")

        method = _get_bound_method(FailQuery, "boom")
        query_methods = {"FixtureUser": {"boom": (FixtureUser, method)}}
        document, parsed = _parse("{ FixtureUser { boom { id } } }")

        result = await executor.execute_query(
            document,
            None,
            None,
            parsed,
            query_methods,
            {},
            [FixtureUser],
        )

        # specs/023 D4: the failed method nulls only its own key.
        assert result["data"] == {"FixtureUser": {"boom": None}}
        err = result["errors"][0]
        assert err["message"] == "kaboom"
        assert err["path"] == ["FixtureUser", "boom"]
        assert err["extensions"] == {"code": "RESOLVER_ERROR"}

    async def test_execute_resolver_error_keeps_healthy_sibling(
        self,
    ):
        """specs/023 D4: a failed method nulls only its own response key.

        Query groups keep executing siblings past a failure — already
        computed results are never erased (replaces pre-023 whole-group
        nulling).
        """
        executor = _make_executor()

        class MixedQuery(SQLModel, table=False):
            @query
            async def ok(cls) -> list[FixtureUser]:
                return []

            @query
            async def boom(cls):
                raise RuntimeError("kaboom")

        query_methods = {
            "FixtureUser": {
                "ok": (FixtureUser, _get_bound_method(MixedQuery, "ok")),
                "boom": (FixtureUser, _get_bound_method(MixedQuery, "boom")),
            }
        }
        document, parsed = _parse("{ FixtureUser { boom { id } ok { id } } }")

        result = await executor.execute_query(
            document,
            None,
            None,
            parsed,
            query_methods,
            {},
            [FixtureUser],
        )

        assert result["data"] == {"FixtureUser": {"boom": None, "ok": []}}
        assert result["errors"][0]["extensions"] == {"code": "RESOLVER_ERROR"}

    async def test_execute_handles_exception_in_method_logs_traceback(self, caplog):
        """When a resolver raises, the full traceback must reach the logger.

        Regression test for the silent-server-bug issue: per-field except at
        query_executor.py:149 used to swallow exceptions into the response
        ``errors`` list with NO log call, making resolver bugs invisible to
        log-based monitoring (Sentry/Loki/CloudWatch).

        The response still has ``{message, path}`` (GraphQL-spec compliant),
        but the server log must also contain the traceback and exception type
        for ops debugging.
        """
        import logging

        # Force the nexusx.execution.query_executor logger to emit at DEBUG
        # so caplog captures it regardless of root config.
        executor = _make_executor()

        class FailQuery(SQLModel, table=False):
            @query
            async def boom(cls):
                # Programming bug — simulates real production resolver errors
                raise AttributeError(
                    "object of type 'NoneType' has no attribute 'split'"
                )

        method = _get_bound_method(FailQuery, "boom")
        query_methods = {"FixtureUser": {"boom": (FixtureUser, method)}}
        document, parsed = _parse("{ FixtureUser { boom { id } } }")

        with caplog.at_level(
            logging.ERROR,
            logger="nexusx.execution.query_executor",
        ):
            result = await executor.execute_query(
                document,
                None,
                None,
                parsed,
                query_methods,
                {},
                [FixtureUser],
            )

        # Response shape unchanged — still GraphQL-spec compliant.
        assert "errors" in result
        err = result["errors"][0]
        assert "NoneType" in err["message"]
        assert err["path"] == ["FixtureUser", "boom"]

        # Server log must contain the traceback and exception type — these
        # are what ops searches for when triaging "API returned errors".
        log_text = caplog.text
        assert "AttributeError" in log_text, (
            "Exception type missing from log — silent server bug. "
            "query_executor.py must call logger.exception on resolver errors."
        )
        assert "Traceback" in log_text, (
            "Stack trace missing from log — only the message string was "
            "logged. Use logger.exception(...) not logger.error(str(e))."
        )
        assert "split" in log_text, (
            "Exception message missing from log — full context needed."
        )

    async def test_execute_query_with_no_data_returns_empty(self):
        """Query with no matching methods should return empty data."""
        executor = _make_executor()
        document = parse("{ users { id } }")

        result = await executor.execute_query(
            document,
            None,
            None,
            {},
            {},
            {},
            [FixtureUser],
        )

        assert result.get("data") is None or result == {}

    @pytest.mark.usefixtures("test_db")
    async def test_execute_clears_cache_per_request(self):
        """Each execute_query call should clear DataLoader cache."""
        executor = _make_executor()
        session_factory = get_test_session_factory()
        call_count = 0

        class TaskQuery(SQLModel, table=False):
            @query
            async def get_all(cls):
                nonlocal call_count
                call_count += 1
                async with session_factory() as session:
                    return list((await session.exec(select(FixtureTask))).all())

        method = _get_bound_method(TaskQuery, "get_all")
        query_methods = {"FixtureTask": {"get_all": (FixtureTask, method)}}
        document, parsed = _parse("{ FixtureTask { get_all { id title } } }")

        entities = [FixtureTask, FixtureUser, FixtureSprint]
        await executor.execute_query(
            document, None, None,
            parsed, query_methods, {}, entities,
        )
        await executor.execute_query(
            document, None, None,
            parsed, query_methods, {}, entities,
        )

        assert call_count == 2


class TestQueryExecutorSerialization:
    async def test_serialize_none_result(self):
        """Query returning None should serialize to null."""
        executor = _make_executor()

        class NoneQuery(SQLModel, table=False):
            @query
            async def get_one(cls):
                return None

        method = _get_bound_method(NoneQuery, "get_one")
        query_methods = {"FixtureUser": {"get_one": (FixtureUser, method)}}
        document, parsed = _parse("{ FixtureUser { get_one { id } } }")

        result = await executor.execute_query(
            document, None, None, parsed, query_methods, {}, [FixtureUser]
        )

        assert result["data"]["FixtureUser"]["get_one"] is None

    @pytest.mark.usefixtures("test_db")
    async def test_serialize_list_result(self):
        """Query returning a list should serialize to list of dicts."""
        executor = _make_executor()
        session_factory = get_test_session_factory()

        class UserQuery(SQLModel, table=False):
            @query
            async def get_all(cls):
                async with session_factory() as session:
                    return list((await session.exec(select(FixtureUser))).all())

        method = _get_bound_method(UserQuery, "get_all")
        query_methods = {"FixtureUser": {"get_all": (FixtureUser, method)}}
        document, parsed = _parse("{ FixtureUser { get_all { id name } } }")

        entities = [FixtureUser, FixtureSprint, FixtureTask]
        result = await executor.execute_query(
            document, None, None,
            parsed, query_methods, {}, entities,
        )

        users = result["data"]["FixtureUser"]["get_all"]
        assert isinstance(users, list)
        assert len(users) == 2
        assert all(isinstance(u, dict) for u in users)

    @pytest.mark.usefixtures("test_db")
    async def test_execute_with_relationships_resolved(self):
        """Query with nested relationship should resolve via DataLoader."""
        executor = _make_executor()
        session_factory = get_test_session_factory()

        class TaskQuery(SQLModel, table=False):
            @query
            async def get_all(cls):
                async with session_factory() as session:
                    return list((await session.exec(select(FixtureTask))).all())

        method = _get_bound_method(TaskQuery, "get_all")
        query_methods = {"FixtureTask": {"get_all": (FixtureTask, method)}}
        document, parsed = _parse(
            "{ FixtureTask { get_all { id title owner { id name } } } }"
        )

        result = await executor.execute_query(
            document,
            None,
            None,
            parsed,
            query_methods,
            {},
            [FixtureTask, FixtureUser, FixtureSprint],
        )

        tasks = result["data"]["FixtureTask"]["get_all"]
        assert len(tasks) == 4
        for task in tasks:
            assert "owner" in task
            assert task["owner"] is not None
            assert "name" in task["owner"]


# ──────────────────────────────────────────────────────────
# Split loader by type — GraphQL e2e tests
# ──────────────────────────────────────────────────────────


def _make_split_executor(session_factory=None) -> QueryExecutor:
    """Build executor with split_loader_by_type=True."""
    if session_factory is None:
        session_factory = get_test_session_factory()
    registry = ErManager(
        entities=[FixtureUser, FixtureSprint, FixtureTask],
        session_factory=session_factory,
        split_loader_by_type=True,
    )
    return QueryExecutor(registry)


class TestQueryExecutorSplitMode:
    """GraphQL end-to-end tests for split_loader_by_type."""

    @pytest.mark.usefixtures("test_db")
    async def test_split_mode_returns_correct_results(self):
        """Split mode should execute a relationship query correctly."""
        executor = _make_split_executor()
        session_factory = get_test_session_factory()

        class TaskQuery(SQLModel, table=False):
            @query
            async def get_all(cls):
                async with session_factory() as session:
                    return list((await session.exec(select(FixtureTask))).all())

        method = _get_bound_method(TaskQuery, "get_all")
        query_methods = {"FixtureTask": {"get_all": (FixtureTask, method)}}
        document, parsed = _parse(
            "{ FixtureTask { get_all { id title owner { id name } } } }"
        )

        result = await executor.execute_query(
            document,
            None, None, parsed, query_methods, {},
            [FixtureTask, FixtureUser, FixtureSprint],
        )

        tasks = result["data"]["FixtureTask"]["get_all"]
        assert len(tasks) == 4
        for task in tasks:
            assert task["owner"] is not None
            assert "id" in task["owner"]
            assert "name" in task["owner"]

    @pytest.mark.usefixtures("test_db")
    async def test_split_mode_separate_loaders_for_different_selections(self):
        """Two root queries accessing the same relationship with different
        field selections should create separate loader instances in split mode,
        each with its own _query_meta."""
        executor = _make_split_executor()
        session_factory = get_test_session_factory()
        registry = executor._registry

        class TaskQuery(SQLModel, table=False):
            @query
            async def get_all(cls):
                async with session_factory() as session:
                    return list((await session.exec(select(FixtureTask))).all())

            @query
            async def get_all_alt(cls):
                async with session_factory() as session:
                    return list((await session.exec(select(FixtureTask))).all())

        method = _get_bound_method(TaskQuery, "get_all")
        method_alt = _get_bound_method(TaskQuery, "get_all_alt")
        query_methods = {"FixtureTask": {
            "get_all": (FixtureTask, method),
            "get_all_alt": (FixtureTask, method_alt),
        }}
        gql = "{ FixtureTask { get_all { owner { id name } } get_all_alt { owner { id email } } } }"
        document, parsed = _parse(gql)

        # Loader instances are request-scoped (issue #164): pass a scope so the
        # test can inspect the instances this request used.
        scope = ResolveScope(registry, split_by_type=True)
        result = await executor.execute_query(
            document, None, None, parsed, query_methods, {},
            [FixtureTask, FixtureUser, FixtureSprint],
            scope=scope,
        )

        # Verify results are correct for both methods in the group
        for task in result["data"]["FixtureTask"]["get_all"]:
            assert task["owner"] is not None
            assert "name" in task["owner"]
        for task in result["data"]["FixtureTask"]["get_all_alt"]:
            assert task["owner"] is not None
            assert "email" in task["owner"]

        # The request scope holds 2 separate loader instances for owner M2O
        rel_info = registry.get_relationship(FixtureTask, "owner")
        loader_cls = rel_info.loader
        inner = {k: v for k, v in scope.instances().items() if k[0] is loader_cls}
        assert len(inner) == 2

        # Identity is (class, type_key, params_key, selection_key); params None.
        type_keys = {k[1] for k in inner}
        assert frozenset({"id", "name"}) in type_keys
        assert frozenset({"id", "email"}) in type_keys

        # Each loader has its own _query_meta matching its type_key
        for (_cls, tk, _params, _sel), loader in inner.items():
            meta_fields = set(loader._query_meta["fields"])
            assert meta_fields == tk

    @pytest.mark.usefixtures("test_db")
    async def test_split_mode_nested_relationships(self):
        """Split mode with nested relationships (sprint -> tasks -> owner)."""
        executor = _make_split_executor()
        session_factory = get_test_session_factory()

        class SprintQuery(SQLModel, table=False):
            @query
            async def get_all(cls):
                async with session_factory() as session:
                    return list((await session.exec(select(FixtureSprint))).all())

        method = _get_bound_method(SprintQuery, "get_all")
        query_methods = {"FixtureSprint": {"get_all": (FixtureSprint, method)}}
        # 2026-11 契约：FixtureSprint.tasks 有 order_by → 分页字段（量意图强制）
        document, parsed = _parse(
            "{ FixtureSprint { get_all { id name "
            "tasks(fetchAll: true) { items { id title owner { id name } } } } } }"
        )

        result = await executor.execute_query(
            document,
            None, None, parsed, query_methods, {},
            [FixtureTask, FixtureUser, FixtureSprint],
        )

        sprints = result["data"]["FixtureSprint"]["get_all"]
        assert len(sprints) == 2
        for sprint in sprints:
            assert "tasks" in sprint
            for task in sprint["tasks"]["items"]:
                assert task["owner"] is not None
                assert "name" in task["owner"]

    @pytest.mark.usefixtures("test_db")
    async def test_default_mode_single_loader_with_merged_fields(self):
        """Default mode uses a single loader instance per class within the request
        whose _query_meta fields reflect the queried selection."""
        session_factory = get_test_session_factory()
        registry = ErManager(
            entities=[FixtureUser, FixtureSprint, FixtureTask],
            session_factory=session_factory,
            # split_loader_by_type=False (default)
        )
        executor = QueryExecutor(registry)

        class TaskQuery(SQLModel, table=False):
            @query
            async def get_all(cls):
                async with session_factory() as session:
                    return list((await session.exec(select(FixtureTask))).all())

        method = _get_bound_method(TaskQuery, "get_all")
        query_methods = {"FixtureTask": {"get_all": (FixtureTask, method)}}
        document, parsed = _parse("{ FixtureTask { get_all { owner { id name } } } }")

        scope = ResolveScope(registry)
        await executor.execute_query(
            document,
            None, None, parsed, query_methods, {},
            [FixtureTask, FixtureUser, FixtureSprint],
            scope=scope,
        )

        # Default mode: one instance per loader_cls within the request
        rel_info = registry.get_relationship(FixtureTask, "owner")
        loader_cls = rel_info.loader
        instances = [v for k, v in scope.instances().items() if k[0] is loader_cls]
        assert len(instances) == 1
        meta_fields = set(instances[0]._query_meta["fields"])
        assert meta_fields == {"id", "name"}


# ──────────────────────────────────────────────────────────
# Additional coverage tests
# ──────────────────────────────────────────────────────────


class TestResolveResultEdgeCases:
    """_resolve_result edge cases.

    The field-job BFS (_build_field_jobs / _load_field*) moved into the
    Resolver (specs/018 US3 / T016); its tests now live in
    test_resolver_beta_dispatch.py. Only _resolve_result stays here.
    """

    @pytest.mark.usefixtures("test_db")
    async def test_resolve_result_with_none(self):
        """_resolve_result should handle None result gracefully."""
        executor = _make_executor()
        # Should not raise
        await executor._resolve_result(None, FixtureUser, FieldSelection(name="root"))


class TestQueryExecutorPagination:
    @pytest.mark.usefixtures("test_db")
    async def test_paginated_query_e2e(self):
        """End-to-end paginated query should return items + pagination metadata."""
        executor = _make_executor()
        session_factory = get_test_session_factory()

        class SprintQuery(SQLModel, table=False):
            @query
            async def get_all(cls):
                async with session_factory() as session:
                    return list((await session.exec(select(FixtureSprint))).all())

        method = _get_bound_method(SprintQuery, "get_all")
        query_methods = {"FixtureSprint": {"get_all": (FixtureSprint, method)}}
        gql = (
            "{ FixtureSprint { get_all { id name tasks(limit: 5) { items { id title } "
            "pagination { total_count has_more } } } } }"
        )
        document, parsed = _parse(gql)

        result = await executor.execute_query(
            document, None, None, parsed, query_methods, {},
            [FixtureTask, FixtureUser, FixtureSprint],
        )

        sprints = result["data"]["FixtureSprint"]["get_all"]
        assert len(sprints) == 2
        for sprint in sprints:
            page = sprint["tasks"]
            assert "items" in page
            assert len(page["items"]) == 2
            assert "pagination" in page
            assert page["pagination"]["total_count"] == 2

    @pytest.mark.usefixtures("test_db")
    async def test_paginated_query_respects_limit(self):
        """limit argument should be propagated to paginated loader."""
        executor = _make_executor()
        session_factory = get_test_session_factory()

        class SprintQuery(SQLModel, table=False):
            @query
            async def get_all(cls):
                async with session_factory() as session:
                    return list((await session.exec(select(FixtureSprint))).all())

        method = _get_bound_method(SprintQuery, "get_all")
        query_methods = {"FixtureSprint": {"get_all": (FixtureSprint, method)}}
        gql = (
            "{ FixtureSprint { get_all { id name tasks(limit: 1) { items { id title } "
            "pagination { total_count has_more } } } } }"
        )
        document, parsed = _parse(gql)

        result = await executor.execute_query(
            document, None, None, parsed, query_methods, {},
            [FixtureTask, FixtureUser, FixtureSprint],
        )

        sprints = result["data"]["FixtureSprint"]["get_all"]
        for sprint in sprints:
            page = sprint["tasks"]
            assert len(page["items"]) == 1
            assert page["pagination"]["total_count"] == 2
            # limit=1, offset=0, total=2 → 1 item remains → has_more=True.
            assert page["pagination"]["has_more"] is True

    @pytest.mark.usefixtures("test_db")
    async def test_custom_relationship_with_pagination_enabled(self):
        """Custom relationships should query normally on the paged path."""
        from nexusx.relationship import Relationship

        session_factory = get_test_session_factory()

        # Custom loader: given FixtureSprint ids, return their tasks
        async def _load_sprint_tasks(keys):
            async with session_factory() as session:
                result = await session.exec(
                    select(FixtureTask).where(FixtureTask.sprint_id.in_(keys))
                )
                tasks = list(result.all())
            grouped = {k: [] for k in keys}
            for t in tasks:
                grouped[t.sprint_id].append(t)
            return [grouped[k] for k in keys]

        # Add custom relationship to FixtureSprint at runtime
        FixtureSprint.__relationships__ = [
            Relationship(
                fk="id",
                target=list[FixtureTask],
                name="custom_tasks",
                loader=_load_sprint_tasks,
            )
        ]

        try:
            executor = _make_executor(
                entities=[FixtureSprint, FixtureTask],
                session_factory=session_factory,
            )

            class SprintQuery(SQLModel, table=False):
                @query
                async def get_all(cls):
                    async with session_factory() as session:
                        return list((await session.exec(select(FixtureSprint))).all())

            method = _get_bound_method(SprintQuery, "get_all")
            query_methods = {"FixtureSprint": {"get_all": (FixtureSprint, method)}}
            # Custom relationship field — no pagination wrapper, just a plain list
            gql = "{ FixtureSprint { get_all { id name custom_tasks { id title } } } }"
            document, parsed = _parse(gql)

            result = await executor.execute_query(
                document, None, None, parsed, query_methods, {},
                [FixtureSprint, FixtureTask],
            )

            sprints = result["data"]["FixtureSprint"]["get_all"]
            assert len(sprints) == 2
            for sprint in sprints:
                assert "custom_tasks" in sprint
                assert isinstance(sprint["custom_tasks"], list)
                assert len(sprint["custom_tasks"]) == 2
        finally:
            del FixtureSprint.__relationships__


class TestQueryExecutorSerializationExtras:
    def test_serialize_without_field_sel_uses_model_dump(self):
        """_serialize with no sub_fields should fall back to model_dump."""
        executor = _make_executor()
        user = FixtureUser(id=1, name="Alice", email="alice@test.com")
        result = executor._serialize(user, FixtureUser, None)
        assert isinstance(result, dict)
        assert result["id"] == 1

    def test_serialize_none_result(self):
        """_serialize with None result should return None."""
        executor = _make_executor()
        assert executor._serialize(None, FixtureUser, None) is None

    def test_serialize_list_result(self):
        """_serialize with list result should return list of dicts."""
        executor = _make_executor()
        users = [
            FixtureUser(id=1, name="Alice", email="a@t.com"),
            FixtureUser(id=2, name="Bob", email="b@t.com"),
        ]
        result = executor._serialize(users, FixtureUser, None)
        assert isinstance(result, list)
        assert len(result) == 2

    def test_serialize_item_returns_none_for_none(self):
        """_serialize_item should return None-filtered result (via _serialize)."""
        executor = _make_executor()
        # _serialize handles None at top level
        assert executor._serialize(None, FixtureUser, None) is None

    def test_serialize_item_passes_through_dict(self):
        """_serialize_item should pass through dict values."""
        executor = _make_executor()
        assert executor._serialize_item({"id": 1}, FixtureUser, None) == {"id": 1}

    def test_get_fk_fields(self):
        """get_fk_fields (type_utils, shared) should return FK field names."""
        fk_fields = get_fk_fields(FixtureTask)
        assert "sprint_id" in fk_fields
        assert "owner_id" in fk_fields

    def test_get_relationship_names(self):
        """get_relationship_names (response_builder, shared) should return
        relationship field names."""
        rel_names = get_relationship_names(FixtureTask)
        assert "sprint" in rel_names
        assert "owner" in rel_names


# ──────────────────────────────────────────────────────────
# specs/023 US2: aliased query methods (entity-first path)
# ──────────────────────────────────────────────────────────


class _AliasStats:
    calls: list[str] = []


class AliasProbe(SQLModel, table=False):
    """Static @query with call recording — no DB roundtrip needed."""

    @query
    async def probe(cls, tag: str = "x"):
        """Probe."""
        _AliasStats.calls.append(f"probe:{tag}")
        return [
            FixtureUser(id=1, name=tag, email=f"{tag}@t"),
            FixtureUser(id=2, name=f"{tag}2", email=f"{tag}2@t"),
        ]


class TestAliasQuerySemantics:
    @pytest.mark.usefixtures("test_db")
    async def test_two_aliases_both_execute_and_keyed_by_alias(self):
        """a/b aliases of one method → 2 executions, 2 response keys."""
        _AliasStats.calls.clear()
        executor = _make_executor()
        method = _get_bound_method(AliasProbe, "probe")
        query_methods = {"AliasProbe": {"probe": (FixtureUser, method)}}
        document, parsed = _parse(
            '{ AliasProbe { a: probe(tag: "hi") { id name } '
            'b: probe(tag: "lo") { id name } } }'
        )
        result = await executor.execute_query(
            document, None, None, parsed, query_methods,
            {}, [FixtureUser],
        )
        assert result.get("errors") is None or result["errors"] == []
        data = result["data"]["AliasProbe"]
        assert set(data) == {"a", "b"}
        assert {row["name"] for row in data["a"]} == {"hi", "hi2"}
        assert {row["name"] for row in data["b"]} == {"lo", "lo2"}
        assert sorted(_AliasStats.calls) == ["probe:hi", "probe:lo"]

    @pytest.mark.usefixtures("test_db")
    async def test_projection_isolated_per_alias(self):
        """Each alias serializes only the sub-fields it declared."""
        _AliasStats.calls.clear()
        executor = _make_executor()
        method = _get_bound_method(AliasProbe, "probe")
        query_methods = {"AliasProbe": {"probe": (FixtureUser, method)}}
        document, parsed = _parse(
            '{ AliasProbe { a: probe(tag: "p") { id } '
            'b: probe(tag: "p") { id name } } }'
        )
        result = await executor.execute_query(
            document, None, None, parsed, query_methods,
            {}, [FixtureUser],
        )
        data = result["data"]["AliasProbe"]
        assert set(data["a"][0]) == {"id"}
        assert set(data["b"][0]) == {"id", "name"}

    @pytest.mark.usefixtures("test_db")
    async def test_same_method_same_args_runs_twice(self):
        """FR-011 query half: no method-level dedup on the entity-first path."""
        _AliasStats.calls.clear()
        executor = _make_executor()
        method = _get_bound_method(AliasProbe, "probe")
        query_methods = {"AliasProbe": {"probe": (FixtureUser, method)}}
        document, parsed = _parse(
            '{ AliasProbe { a: probe(tag: "s") { id } b: probe(tag: "s") { id } } }'
        )
        result = await executor.execute_query(
            document, None, None, parsed, query_methods,
            {}, [FixtureUser],
        )
        assert "errors" not in result
        assert _AliasStats.calls == ["probe:s", "probe:s"]

    @pytest.mark.asyncio
    async def test_handler_level_alias_allowed(self):
        """T012: GraphQLHandler must stop rejecting aliases (query level)."""
        from nexusx.handler import GraphQLHandler

        _AliasStats.calls.clear()

        class AliasEntity(SQLModel, table=True):
            __tablename__ = "alias_entity_probe"
            id: int | None = Field(default=None, primary_key=True)
            name: str

            @query
            async def probe(cls, tag: str = "x"):
                """Probe."""
                _AliasStats.calls.append(f"probe:{tag}")
                return [cls(id=1, name=tag)]

        handler = GraphQLHandler(
            er_manager=ErManager(
                session_factory=get_test_session_factory(),
                entities=[AliasEntity],
            )
        )
        result = await handler.execute(
            '{ AliasEntity { a: probe(tag: "h") { id name } '
            'b: probe(tag: "l") { id name } } }'
        )
        assert result.get("errors") is None or result["errors"] == []
        assert set(result["data"]["AliasEntity"]) == {"a", "b"}
        assert result["data"]["AliasEntity"]["a"][0]["name"] == "h"
        assert result["data"]["AliasEntity"]["b"][0]["name"] == "l"


class TestMutationThreeState:
    """specs/023 US3: entity-first mutation aliases + three-state feedback,
    aligned with the compose path (clarify Q1: both paths unified)."""

    async def test_aliased_mutations_all_execute_and_keyed_by_alias(self):
        executor = _make_executor()
        calls: list[str] = []

        class M(SQLModel, table=False):
            @mutation
            async def write(cls, tag: str = "x"):
                """Write."""
                calls.append(tag)
                return FixtureUser(id=len(calls), name=tag, email=f"{tag}@t")

        mutation_methods = {"FixtureUser": {"write": (FixtureUser, _get_bound_method(M, "write"))}}
        document, parsed = _parse(
            'mutation { FixtureUser { '
            'a: write(tag: "1") { id } b: write(tag: "2") { id } '
            'c: write(tag: "3") { id } } }'
        )
        result = await executor.execute_query(
            document, None, None, parsed, {}, mutation_methods, [FixtureUser],
        )
        assert result.get("errors") is None or result["errors"] == []
        data = result["data"]["FixtureUser"]
        assert list(data) == ["a", "b", "c"]  # declaration order
        assert [data[k]["id"] for k in "abc"] == [1, 2, 3]
        assert calls == ["1", "2", "3"]

    async def test_mutation_failure_keeps_prior_and_skips_rest(self):
        executor = _make_executor()
        calls: list[str] = []

        class M(SQLModel, table=False):
            @mutation
            async def flaky(cls, tag: str = "x"):
                """Flaky."""
                calls.append(tag)
                if tag == "fail":
                    raise RuntimeError("exploded")
                return FixtureUser(id=1, name=tag, email=f"{tag}@t")

        mutation_methods = {"FixtureUser": {"flaky": (FixtureUser, _get_bound_method(M, "flaky"))}}
        document, parsed = _parse(
            'mutation { FixtureUser { '
            'first: flaky(tag: "ok") { id } '
            'bad: flaky(tag: "fail") { id } '
            'last: flaky(tag: "never") { id } } }'
        )
        result = await executor.execute_query(
            document, None, None, parsed, {}, mutation_methods, [FixtureUser],
        )
        data = result["data"]["FixtureUser"]
        assert data["first"]["id"] == 1  # prior result survives
        assert data["bad"] is None
        assert data["last"] is None  # fail-stop
        codes = [e["extensions"]["code"] for e in result["errors"]]
        assert codes == ["RESOLVER_ERROR", "SKIPPED_PRIOR_FAILURE"]
        assert calls == ["ok", "fail"]  # 'never' never executed


class TestFederationRemoteFieldAliasRejected:
    """specs/023 FR-009: aliases on remote-relationship (or any nested
    relationship) fields are rejected pre-execution — the wire gate's
    mounter-side complement."""

    async def test_relationship_field_alias_rejected_before_execution(self):
        executor = _make_executor()
        calls: list[str] = []

        class P(SQLModel, table=False):
            @query
            async def get(cls):
                """Get."""
                calls.append("ran")
                return [FixtureUser(id=1, name="A", email="a@t")]

        query_methods = {"FixtureUser": {"get": (FixtureUser, _get_bound_method(P, "get"))}}
        # 'tasks' is a relationship field on FixtureUser; aliasing it is
        # rejected at validation time (before the method ever runs).
        document, parsed = _parse("{ FixtureUser { get { id t: tasks { id } } } }")
        result = await executor.execute_query(
            document, None, None, parsed, query_methods, {}, [FixtureUser],
        )
        assert calls == []  # rejected before execution
        assert any("aliases are not supported" in e["message"]
                   for e in result["errors"])
        # The rejected method is skipped: the group serializes as an empty
        # object (NOT null — group-level nulling was dropped in specs/023 D4).
        assert result["data"] == {"FixtureUser": {}}


class TestErrorPathResponseKeys:
    """specs/023 P2: error paths use RESPONSE keys (alias or name), matching
    the data dict keys, per the GraphQL spec — clients locate errors inside
    the data they actually received. Messages keep ORIGINAL names (better for
    humans looking up the schema); only ``path`` carries response keys."""

    @pytest.mark.usefixtures("test_db")
    async def test_validation_error_path_uses_method_alias(self):
        executor = _make_executor()

        class P(SQLModel, table=False):
            @query
            async def get(cls):
                """Get."""
                return [FixtureUser(id=1, name="A", email="a@t")]

        query_methods = {"FixtureUser": {"get": (FixtureUser, _get_bound_method(P, "get"))}}
        document, parsed = _parse("{ FixtureUser { a: get { id bogus } } }")
        result = await executor.execute_query(
            document, None, None, parsed, query_methods, {}, [FixtureUser],
        )
        assert [e["path"] for e in result["errors"]] == [
            ["FixtureUser", "a", "bogus"],
        ]

    @pytest.mark.usefixtures("test_db")
    async def test_resolver_error_path_uses_group_alias(self):
        executor = _make_executor()

        class P(SQLModel, table=False):
            @query
            async def boom(cls):
                """Boom."""
                raise RuntimeError("kaboom")

        query_methods = {"FixtureUser": {"boom": (FixtureUser, _get_bound_method(P, "boom"))}}
        document, parsed = _parse("{ t: FixtureUser { b: boom { id } } }")
        result = await executor.execute_query(
            document, None, None, parsed, query_methods, {}, [FixtureUser],
        )
        assert list(result["data"]) == ["t"]  # data keyed by response key
        err = result["errors"][0]
        assert err["path"] == ["t", "b"]
        assert err["extensions"]["code"] == "RESOLVER_ERROR"

    async def test_unknown_method_error_path_uses_aliases(self):
        executor = _make_executor()
        query_methods = {"FixtureUser": {}}
        document, parsed = _parse("{ t: FixtureUser { a: nope { id } } }")
        result = await executor.execute_query(
            document, None, None, parsed, query_methods, {}, [FixtureUser],
        )
        assert "nope" in result["errors"][0]["message"]  # original name
        assert result["errors"][0]["path"] == ["t", "a"]  # response keys
class TestOperationScopeFailStop:
    """specs/023 FR-006 (review follow-up): mutation fail-stop propagates
    across entity-group boundaries (GraphQL mutations are serial at
    operation level). Later groups' mutations are skipped and marked
    SKIPPED_PRIOR_FAILURE; query groups are unaffected."""

    async def test_later_group_mutations_skipped_after_earlier_failure(self):
        executor = _make_executor()
        calls: list[str] = []

        class Bad(SQLModel, table=False):
            @mutation
            async def bad(cls):
                """Bad."""
                calls.append("bad")
                raise RuntimeError("boom")

        class Write(SQLModel, table=False):
            @mutation
            async def write(cls):
                """Write."""
                calls.append("write")
                return FixtureUser(id=9, name="w", email="w@t")

        mutation_methods = {
            "FixtureUser": {
                "bad": (FixtureUser, _get_bound_method(Bad, "bad")),
                "write": (FixtureUser, _get_bound_method(Write, "write")),
            }
        }
        document, parsed = _parse(
            "mutation { a: FixtureUser { bad { id } } "
            "b: FixtureUser { write { id } } }"
        )
        result = await executor.execute_query(
            document, None, None, parsed, {}, mutation_methods, [FixtureUser],
        )
        assert result["data"] == {
            "a": {"bad": None},
            "b": {"write": None},
        }
        assert [
            (e["extensions"]["code"], e["path"]) for e in result["errors"]
        ] == [
            ("RESOLVER_ERROR", ["a", "bad"]),
            ("SKIPPED_PRIOR_FAILURE", ["b", "write"]),
        ]
        assert calls == ["bad"]  # 'write' never executed

    @pytest.mark.usefixtures("test_db")
    async def test_query_groups_unaffected_by_abort_flag(self):
        """The abort flag only gates mutations — a query group in the same
        document still runs (FR-005: queries have no fail-stop)."""
        executor = _make_executor()
        calls: list[str] = []

        class Bad(SQLModel, table=False):
            @mutation
            async def bad(cls):
                """Bad."""
                calls.append("bad")
                raise RuntimeError("boom")

        class Get(SQLModel, table=False):
            @query
            async def get(cls):
                """Get."""
                calls.append("get")
                return [FixtureUser(id=1, name="A", email="a@t")]

        query_methods = {
            "FixtureUser": {"get": (FixtureUser, _get_bound_method(Get, "get"))}
        }
        mutation_methods = {
            "FixtureUser": {"bad": (FixtureUser, _get_bound_method(Bad, "bad"))}
        }
        document, parsed = _parse(
            "mutation { FixtureUser { bad { id } } } "
            "query { q: FixtureUser { get { id } } }"
        )
        # (the alias keeps the two operations' top-level keys distinct —
        # parse_document merges all operations into one response-key dict)
        result = await executor.execute_query(
            document, None, None, parsed, query_methods,
            mutation_methods, [FixtureUser],
        )
        assert calls == ["bad", "get"]  # the query ran despite the abort
        assert result["data"]["q"] == {"get": [{"id": 1}]}
        assert result["errors"][0]["extensions"]["code"] == "RESOLVER_ERROR"


class TestOperationSelection:
    """issue #142: exactly ONE operation executes per request, selected per
    the GraphQL spec. Same-name groups in different operations keep their
    own projections — on ≤6.1.2 the later operation's tree silently
    overwrote the earlier one's and the executor serialized with the WRONG
    projection (field leakage)."""

    def _setup(self):
        executor = _make_executor()
        calls: list[str] = []

        class P(SQLModel, table=False):
            @query
            async def get(cls):
                """Get."""
                calls.append("get")
                return [FixtureUser(id=1, name="A", email="secret@t")]

            @mutation
            async def get_m(cls):
                """Mutation flavor (the M operation's method)."""
                calls.append("get_m")
                return [FixtureUser(id=1, name="A", email="secret@t")]

        query_methods = {
            "FixtureUser": {"get": (FixtureUser, _get_bound_method(P, "get"))}
        }
        mutation_methods = {
            "FixtureUser": {"get_m": (FixtureUser, _get_bound_method(P, "get_m"))}
        }
        return executor, calls, query_methods, mutation_methods

    def _parse_ops(self, query: str):
        from nexusx.query_parser import QueryParser

        return parse(query), QueryParser().parse_operations(parse(query))

    @pytest.mark.usefixtures("test_db")
    async def test_named_operation_keeps_projection_isolated(self):
        """The exact issue #142 scenario: two operations select the same
        group with different projections; selecting the mutation must not
        leak the query's email field into its response."""
        executor, calls, qm, mm = self._setup()
        document, ops = self._parse_ops(
            "mutation M { FixtureUser { get_m { id } } } "
            "query Q { FixtureUser { get { id email } } }"
        )
        result = await executor.execute_query(
            document, None, "M", None, qm, mm, [FixtureUser],
            parsed_operations=ops,
        )
        assert result.get("errors", []) == []
        assert result["data"] == {"FixtureUser": {"get_m": [{"id": 1}]}}
        assert calls == ["get_m"]  # only M ran — Q's get never executed

    async def test_multiple_operations_without_name_is_an_error(self):
        executor, calls, qm, mm = self._setup()
        document, ops = self._parse_ops(
            "{ FixtureUser { get { id } } } { FixtureUser { get { id } } }"
        )
        result = await executor.execute_query(
            document, None, None, None, qm, {}, [FixtureUser],
            parsed_operations=ops,
        )
        assert "Must provide operation name" in result["errors"][0]["message"]
        assert calls == []  # nothing executed

    async def test_unknown_operation_name_is_an_error(self):
        executor, calls, qm, mm = self._setup()
        document, ops = self._parse_ops("query Q { FixtureUser { get { id } } }")
        result = await executor.execute_query(
            document, None, "Nope", None, qm, {}, [FixtureUser],
            parsed_operations=ops,
        )
        assert "Unknown operation named 'Nope'" in result["errors"][0]["message"]
        assert calls == []

    @pytest.mark.usefixtures("test_db")
    async def test_single_anonymous_operation_runs_as_before(self):
        """The overwhelmingly common case — zero behavior change."""
        executor, calls, qm, mm = self._setup()
        document, ops = self._parse_ops("{ FixtureUser { get { id name } } }")
        result = await executor.execute_query(
            document, None, None, None, qm, {}, [FixtureUser],
            parsed_operations=ops,
        )
        assert result.get("errors", []) == []
        assert result["data"]["FixtureUser"]["get"] == [
            {"id": 1, "name": "A"}
        ]
        assert calls == ["get"]

    @pytest.mark.usefixtures("test_db")
    async def test_legacy_path_still_executes_all_definitions(self):
        """parsed_selections without parsed_operations keeps the legacy
        all-definitions behavior (direct callers / existing tests)."""
        executor, calls, qm, mm = self._setup()
        document = parse("{ FixtureUser { get { id } } }")
        from nexusx.query_parser import QueryParser

        parsed = QueryParser().parse_document(document)
        result = await executor.execute_query(
            document, None, None, parsed, qm, {}, [FixtureUser],
        )
        assert result.get("errors", []) == []
        assert calls == ["get"]
