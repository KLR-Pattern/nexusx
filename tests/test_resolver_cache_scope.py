"""Resolver-level caches that were supposed to be scoped, but are not.

* ``_registry_cache(None, name)``: with no registry the Resolver is documented to
  share one cache bucket. The ``_NO_REGISTRY`` sentinel is a plain ``object()``,
  which cannot be weakly referenced, so the lookup raises ``TypeError`` inside
  ``_registry_cache`` and returns ``None`` every time — nothing is ever cached
  for a registry-less Resolver (#160 BUG_2 follow-up).
* ``_clear_resolver_caches()`` clears the registry-scoped buckets but leaves
  ``Resolver._dto_cls_cache`` / ``_dto_fields_cache`` — process-level strong
  references to classes and annotation objects — untouched (#160 DESIGN_6).
"""

import pytest

from nexusx.resolver import Resolver, _clear_resolver_caches, _registry_cache

pytestmark = pytest.mark.xfail(

    strict=True, reason="#168 B4/B5 — resolver caches that are not scoped"

)


def test_traversal_caches_also_work_without_a_registry():
    first = _registry_cache(None, "should_traverse")
    assert first is not None, (
        "registry=None must share one cache bucket: the sentinel has to be "
        "weak-referenceable"
    )
    assert _registry_cache(None, "should_traverse") is first


def test_clear_resolver_caches_clears_every_resolver_cache():
    probe_annotation = "some-forward-ref-annotation"
    probe_class = type("ProbeDto", (), {})
    Resolver._dto_cls_cache[probe_annotation] = None
    Resolver._dto_fields_cache[probe_class] = None
    try:
        _clear_resolver_caches()
        assert probe_annotation not in Resolver._dto_cls_cache
        assert probe_class not in Resolver._dto_fields_cache
    finally:
        Resolver._dto_cls_cache.pop(probe_annotation, None)
        Resolver._dto_fields_cache.pop(probe_class, None)
