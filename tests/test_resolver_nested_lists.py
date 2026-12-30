"""Resolver nested-list flattening (port of pydantic-resolve #331).

``list`` is a transparent container at every runtime child-collection seam
(root, ``resolve_*`` results, pre-existing field values): leaf models are
collected depth-first, left-to-right into the same BFS level, so their
``resolve_*`` / ``post_*`` hooks run. Traversal is iterative (deep nesting
cannot hit ``RecursionError``) with a per-path cycle guard. A tuple at the
top level keeps its historical one-level behavior; tuples nested inside a
list are left as-is.

``resolve()`` populates in place and returns the original structure — the
flatten affects traversal, not the return shape.
"""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from nexusx.resolver import Resolver

# ──────────────────────────────────────────────────────────
# resolve_* returning nested lists
# ──────────────────────────────────────────────────────────


class TestResolveReturnsNestedList:
    @pytest.mark.usefixtures("test_db")
    async def test_nested_list_result_runs_child_hooks(self):
        class Leaf(BaseModel):
            name: str
            label: str = ""

            def resolve_label(self):
                return f"leaf:{self.name}"

        class Root(BaseModel):
            rows: list = []
            counted: int = 0

            def resolve_rows(self):
                return [[Leaf(name="a1"), Leaf(name="a2")], [Leaf(name="b1")]]

        result = await Resolver().resolve(Root())
        flat = [item for row in result.rows for item in row]
        # All three leaves got their hooks executed (flatten is transparent).
        assert [leaf.label for leaf in flat] == [
            "leaf:a1", "leaf:a2", "leaf:b1",
        ]

    @pytest.mark.usefixtures("test_db")
    async def test_pre_existing_nested_list_field_values(self):
        """A ``list[X]``-annotated field holding nested runtime values."""

        class Leaf(BaseModel):
            name: str
            label: str = ""

            def resolve_label(self):
                return f"leaf:{self.name}"

        class Root(BaseModel):
            rows: list[Leaf] = []

        root = Root()
        # Bypass pydantic validation — the field is annotated list[Leaf] but
        # holds a nested runtime value (the scenario flattening fixes).
        object.__setattr__(
            root,
            "rows",
            [[Leaf(name="a1"), Leaf(name="a2")], [Leaf(name="b1")]],
        )
        result = await Resolver().resolve(root)
        flat = [leaf for row in result.rows for leaf in row]
        assert [leaf.label for leaf in flat] == [
            "leaf:a1", "leaf:a2", "leaf:b1",
        ]

    @pytest.mark.usefixtures("test_db")
    async def test_root_nested_list(self):
        class Leaf(BaseModel):
            name: str
            label: str = ""

            def resolve_label(self):
                return f"leaf:{self.name}"

        a, b, c = Leaf(name="a"), Leaf(name="b"), Leaf(name="c")
        await Resolver().resolve([[a, b], [c]])
        assert [leaf.label for leaf in (a, b, c)] == [
            "leaf:a", "leaf:b", "leaf:c",
        ]


# ──────────────────────────────────────────────────────────
# Container semantics
# ──────────────────────────────────────────────────────────


class TestContainerSemantics:
    @pytest.mark.usefixtures("test_db")
    async def test_deep_nesting_no_recursion_error(self):
        class Leaf(BaseModel):
            name: str
            label: str = ""

            def resolve_label(self):
                return f"leaf:{self.name}"

        leaf = Leaf(name="deep")
        # 500-deep nested list wrapping one leaf — iterative flatten only.
        value: list = [leaf]
        for _ in range(500):
            value = [value]

        await Resolver().resolve(value)
        assert leaf.label == "leaf:deep"

    @pytest.mark.usefixtures("test_db")
    async def test_self_referencing_list_terminates(self):
        class Leaf(BaseModel):
            name: str
            label: str = ""

            def resolve_label(self):
                return f"leaf:{self.name}"

        x, y = Leaf(name="x"), Leaf(name="y")
        cycle: list = []
        cycle.append(cycle)  # a list containing itself
        cycle.append(x)

        await Resolver().resolve([cycle, y])
        # The self-reference is skipped (per-path cycle guard); the real
        # leaves still get their hooks.
        assert x.label == "leaf:x"
        assert y.label == "leaf:y"

    @pytest.mark.usefixtures("test_db")
    async def test_shared_list_in_separate_branches(self):
        class Leaf(BaseModel):
            name: str
            hits: int = 0

            def post_default_handler(self):
                object.__setattr__(self, "hits", self.hits + 1)

        s = Leaf(name="s")
        t = Leaf(name="t")
        shared = [s]
        await Resolver().resolve([[shared], [shared, t]])
        # The same list object may appear in separate branches — both visits
        # yield its leaves.
        assert s.hits == 2
        assert t.hits == 1

    @pytest.mark.usefixtures("test_db")
    async def test_top_level_tuple_one_level(self):
        class Leaf(BaseModel):
            name: str
            label: str = ""

            def resolve_label(self):
                return f"leaf:{self.name}"

        a, b = Leaf(name="a"), Leaf(name="b")
        await Resolver().resolve((a, b))
        assert a.label == "leaf:a"
        assert b.label == "leaf:b"

    @pytest.mark.usefixtures("test_db")
    async def test_tuple_inside_list_left_as_is(self):
        """A tuple nested inside a list is a leaf (not flattened)."""

        class Leaf(BaseModel):
            name: str
            label: str = ""

            def resolve_label(self):
                return f"leaf:{self.name}"

        a, b, c = Leaf(name="a"), Leaf(name="b"), Leaf(name="c")
        pair = (a, b)
        await Resolver().resolve([pair, c])
        # The tuple is yielded as-is → not a BaseModel → dropped by the
        # root's model filter (historical behavior, now explicit).
        assert a.label == ""
        assert b.label == ""
        assert c.label == "leaf:c"

    @pytest.mark.usefixtures("test_db")
    async def test_order_is_depth_first_left_to_right(self):
        class Leaf(BaseModel):
            name: str
            order: int = 0

            def __init__(self, **data):
                super().__init__(**data)

            def resolve_order(self):
                return _TestOrder.next()

        class _TestOrder:
            counter = 0

            @classmethod
            def next(cls) -> int:
                cls.counter += 1
                return cls.counter

        leaves = [
            Leaf(name="1a"),
            Leaf(name="1b1"),
            Leaf(name="1b2"),
            Leaf(name="2a"),
        ]
        await Resolver().resolve(
            [
                [leaves[0], [leaves[1], leaves[2]]],
                [leaves[3]],
            ]
        )
        assert [leaf.order for leaf in leaves] == [1, 2, 3, 4]
