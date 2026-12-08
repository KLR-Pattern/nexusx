"""T015 — Resolver entity-field dispatch (specs/018 US3).

The level-by-level BFS + β ``fetch_remote_subtree`` dispatch moved from
``QueryExecutor`` into ``Resolver._bfs_dispatch_entity_fields`` (US3 / T016).
This file covers:

  (a) local relationship → registry loader (NOT fetch_remote_subtree)
  (b) β remote (REMOTE_PLAIN / REMOTE_PAGED) → fetch_remote_subtree
  (c) REMOTE_COALESCED → skipped (no job produced)

Plus migrated tests for ``_extract_entity_page_args`` /
``_build_entity_field_jobs`` — these methods moved house (executor →
resolver), so their tests moved with them verbatim.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiodataloader import DataLoader

from nexusx.loader import query_meta as qm
from nexusx.loader.registry import (
    ErManager,
    LocalRelationship,
    RemoteCoalescedRelationship,
    RemotePagedRelationship,
    RemotePlainRelationship,
)
from nexusx.query_parser import FieldSelection
from nexusx.resolver import Resolver, _EntityFieldJob
from tests.conftest import (
    FixtureSprint,
    FixtureTask,
    FixtureUser,
    get_test_session_factory,
)


def _make_resolver(entities=None, session_factory=None):
    """Build a real ErManager-backed Resolver (for migrated edge-case tests)."""
    if entities is None:
        entities = [FixtureUser, FixtureSprint, FixtureTask]
    if session_factory is None:
        session_factory = get_test_session_factory()
    registry = ErManager(
        entities=entities,
        session_factory=session_factory,
    )
    return registry.create_resolver()()


def _fake_rel(variant, **over):
    """A real relationship-variant instance for routing tests (2026-11 variants:
    routing branches on isinstance, so fakes must be the real dataclasses)."""
    base = dict(
        name="rel",
        direction="ONETOMANY",
        fk_field="x_id",
        target_entity=type("Target", (), {}),
        is_list=False,
    )
    if variant is RemotePagedRelationship:
        base.update(loader=object(), page_loader=object(), page_capability=object())
    elif variant is RemotePlainRelationship:
        base.update(loader=object(), target_service="svc")
    elif variant is RemoteCoalescedRelationship:
        base.update(target_service="svc", paginated=False)
    else:
        base.update(loader=object())
    base.update(over)
    return variant(**base)


# ── Migrated from test_query_executor.py (methods moved into Resolver) ──


class TestPageArgsValidation:
    def test_rejects_negative_values(self):
        """Negative pagination arguments fail fast (PageArgs validator).

        specs/019: ``_extract_entity_page_args`` removed; the limit>=0 /
        offset>=0 check lives in ``PageArgs.__post_init__``, invoked from
        ``_load_entity_field_paginated`` via ``PageArgs(limit=job.paged.limit, ...)``.
        """
        from nexusx.loader.pagination import PageArgs

        with pytest.raises(ValueError, match="limit must be greater than or equal to 0"):
            PageArgs(limit=-1)
        with pytest.raises(ValueError, match="offset must be greater than or equal to 0"):
            PageArgs(offset=-1)


class TestBuildEntityFieldJobsEdgeCases:
    def test_empty_sub_fields_returns_no_jobs(self):
        """child_sel with empty sub_fields should produce no jobs."""
        resolver = _make_resolver()
        rel_info = resolver._registry.get_relationship(FixtureTask, "owner")
        assert rel_info is not None

        child_sel = FieldSelection(name="owner")
        jobs = resolver._build_entity_field_jobs(
            [FixtureTask(id=1, title="T", sprint_id=1, owner_id=1)],
            FixtureTask,
            FieldSelection(name="root", sub_fields={"owner": child_sel}),
        )
        assert jobs == []

    def test_all_none_fk_values_returns_no_jobs(self):
        """Parents with all-None FK values should produce no jobs."""
        resolver = _make_resolver()
        task = FixtureTask(id=99, title="orphan", sprint_id=1, owner_id=None)
        jobs = resolver._build_entity_field_jobs(
            [task],
            FixtureTask,
            FieldSelection(
                name="root",
                sub_fields={
                    "owner": FieldSelection(
                        name="owner", sub_fields={"id": FieldSelection(name="id")}
                    )
                },
            ),
        )
        assert jobs == []

    def test_pagination_items_without_sub_fields_produces_job(self):
        """Paginated field with only pagination selected still produces a job
        because child_sel.sub_fields is non-empty (has 'pagination')."""
        resolver = _make_resolver()
        child_sel = FieldSelection(
            name="tasks", sub_fields={"pagination": FieldSelection(name="pagination")},
        )
        jobs = resolver._build_entity_field_jobs(
            [FixtureSprint(id=1, name="S1")],
            FixtureSprint,
            FieldSelection(name="root", sub_fields={"tasks": child_sel}),
        )
        assert len(jobs) == 1

    def test_coalesced_remote_is_skipped(self):
        """(c) REMOTE_COALESCED produces no job — data already on the instance,
        resolved by the owning service within the parent fetch."""
        coalesced = _fake_rel(RemoteCoalescedRelationship, name="coalesced_rel")
        registry = SimpleNamespace(get_relationship=lambda e, f: coalesced)
        resolver = Resolver(loader_registry=registry)
        sel = FieldSelection(
            name="root",
            sub_fields={
                "coalesced_rel": FieldSelection(
                    name="coalesced_rel",
                    sub_fields={"id": FieldSelection(name="id")},
                )
            },
        )
        jobs = resolver._build_entity_field_jobs(
            [SimpleNamespace(x_id=1)], type("P", (), {}), sel,
        )
        assert jobs == []


# ── T015 route-branch coverage: (a) local / (b) β remote ────────────────


class TestEntityFieldBatchRouting:
    """``_load_entity_field_batch`` routing — the US3 invariant that β
    ``fetch_remote_subtree`` lives inside the Resolver, not the executor."""

    @pytest.mark.asyncio
    async def test_local_rel_does_not_call_fetch_remote_subtree(self, monkeypatch):
        """(a) A LOCAL relationship routes through the request scope's loader
        and never reaches ``fetch_remote_subtree``."""
        import nexusx.federation.remote_loader as rl

        fetch_calls: list = []

        async def spy_fetch(**kwargs):
            fetch_calls.append(kwargs)
            return []

        monkeypatch.setattr(rl, "fetch_remote_subtree", spy_fetch)
        # Neutralize the query_meta helpers so the local branch needs no real
        # entity shape — this test asserts routing, not SQL column pruning.
        monkeypatch.setattr(qm, "generate_type_key_from_selection", lambda *a, **k: None)
        monkeypatch.setattr(qm, "generate_query_meta_from_selection", lambda *a, **k: None)
        monkeypatch.setattr(qm, "set_query_meta", lambda *a, **k: None)
        monkeypatch.setattr(qm, "merge_query_meta", lambda *a, **k: None)

        # The local branch fetches the instance from the request scope by
        # loader CLASS (issue #164) — so the fake must be a real DataLoader
        # subclass whose load_many is observed.
        load_many = AsyncMock(return_value=[{"id": 1}])

        class _Loader(DataLoader):
            async def batch_load_fn(self, keys):  # never reached: load_many is faked
                return []

        _Loader.load_many = load_many
        rel = _fake_rel(LocalRelationship, name="local_rel", loader=_Loader)
        registry = SimpleNamespace(
            get_relationship=lambda e, f: rel,
            get_relationships=lambda e: {},
        )
        resolver = Resolver(loader_registry=registry)

        job = _EntityFieldJob(
            parents=[SimpleNamespace(x_id=1)],
            parent_entity=type("P", (), {}),
            rel_info=rel,
            child_sel=FieldSelection(
                name="local_rel", sub_fields={"id": FieldSelection(name="id")}
            ),
        )
        store: list = []
        await resolver._load_entity_field_batch(
            job, lambda p, n, v: store.append((n, v))
        )

        assert fetch_calls == []  # (a) local never fetches remotely
        assert load_many.await_count == 1  # it goes through the scope's loader

    @pytest.mark.asyncio
    async def test_remote_plain_routes_to_fetch_remote_subtree(self, monkeypatch):
        """(b) A REMOTE_PLAIN β relationship routes to fetch_remote_subtree
        with paged=False."""
        import nexusx.federation.remote_loader as rl

        captured: dict = {}

        async def spy_fetch(
                *, scope=None, registry=None, rel_info=None, parents=None, selection=None,
                paged=False, page_params=None,
            ):
            captured["rel_info"] = rel_info
            captured["paged"] = paged
            return [[SimpleNamespace(id=1)]]

        monkeypatch.setattr(rl, "fetch_remote_subtree", spy_fetch)

        rel = _fake_rel(RemotePlainRelationship, name="beta_rel", is_list=True)
        registry = SimpleNamespace(get_relationship=lambda e, f: rel)
        resolver = Resolver(loader_registry=registry)

        job = _EntityFieldJob(
            parents=[SimpleNamespace(x_id=7)],
            parent_entity=type("P", (), {}),
            rel_info=rel,
            child_sel=FieldSelection(
                name="beta_rel", sub_fields={"id": FieldSelection(name="id")}
            ),
        )
        store: list = []
        await resolver._load_entity_field_batch(
            job, lambda p, n, v: store.append((n, v))
        )

        assert isinstance(captured["rel_info"], RemotePlainRelationship)
        assert captured["paged"] is False

    @pytest.mark.asyncio
    async def test_remote_paged_routes_to_fetch_remote_subtree_paged(self, monkeypatch):
        """(b) A REMOTE_PAGED β relationship routes to fetch_remote_subtree
        with paged=True (member's page_by_<key>_in root)."""
        import nexusx.federation.remote_loader as rl

        captured: dict = {}

        async def spy_fetch(
                *, scope=None, registry=None, rel_info=None, parents=None, selection=None,
                paged=False, page_params=None,
            ):
            captured["paged"] = paged
            captured["page_params"] = page_params
            return [{"items": [SimpleNamespace(id=1)], "pagination": {}}]

        monkeypatch.setattr(rl, "fetch_remote_subtree", spy_fetch)

        rel = _fake_rel(RemotePagedRelationship, name="beta_paged_rel", is_list=True)
        registry = SimpleNamespace(get_relationship=lambda e, f: rel)
        resolver = Resolver(loader_registry=registry)

        job = _EntityFieldJob(
            parents=[SimpleNamespace(x_id=7)],
            parent_entity=type("P", (), {}),
            rel_info=rel,
            child_sel=FieldSelection(
                name="beta_paged_rel", sub_fields={"id": FieldSelection(name="id")}
            ),
        )
        store: list = []
        await resolver._load_entity_field_batch(
            job, lambda p, n, v: store.append((n, v))
        )

        assert captured["paged"] is True
