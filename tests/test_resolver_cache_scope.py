"""Resolver-level caches are scoped and cleared uniformly (#168 B4 / B5).

* ``_registry_cache(None, name)``: with no registry the Resolver shares one cache
  bucket via a weak-referenceable sentinel.
* ``_clear_resolver_caches()`` clears both the registry-scoped buckets and
  ``Resolver._dto_cls_cache`` / ``_dto_fields_cache``.
"""

from nexusx.resolver import Resolver, _clear_resolver_caches, _registry_cache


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
