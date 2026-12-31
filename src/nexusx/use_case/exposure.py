"""Single method-visibility filter shared by every UseCase surface.

``UseCaseAppConfig.exclude_methods`` hides methods from FastAPI routes,
JSON-RPC, CLI commands, the legacy resource introspector, and the compose
GraphQL MCP schema/executor without touching the service class itself. Each
surface accepts its own config, so a deployment can keep a method on REST and
hide it from MCP by passing different configs to each factory.

Entries are ``"ServiceName"`` (every method of that service) or
``"ServiceName.method_name"`` (one method). They are validated against the
configured services at config-construction time so typos fail fast instead of
silently leaving the method exposed.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from nexusx.use_case.business import USE_CASE_METHODS_ATTR

if TYPE_CHECKING:
    from nexusx.use_case.types import UseCaseAppConfig


def parse_exclude_methods(
    entries: Sequence[str],
    services: Sequence[type],
) -> tuple[frozenset[str], frozenset[str]]:
    """Validate ``exclude_methods`` entries against ``services``.

    Returns ``(excluded_services, excluded_methods)``. Duplicates are ignored.
    Raises ``ValueError`` for malformed entries, unknown services, or unknown
    methods.
    """
    services_by_name = {service.__name__: service for service in services}
    excluded_services: set[str] = set()
    excluded_methods: set[str] = set()
    for raw in entries:
        if not isinstance(raw, str) or not raw:
            raise ValueError("exclude_methods entries must be non-empty strings")
        if any(char.isspace() for char in raw):
            raise ValueError(f"exclude_methods entry {raw!r} must not contain whitespace")
        entry = raw
        parts = entry.split(".")
        if len(parts) > 2 or any(not part for part in parts):
            raise ValueError(
                f"exclude_methods entry {raw!r} must be 'ServiceName' or "
                "'ServiceName.method_name'"
            )
        service_name = parts[0]
        service_cls = services_by_name.get(service_name)
        if service_cls is None:
            raise ValueError(
                f"exclude_methods entry {raw!r} names unknown service "
                f"'{service_name}'. Available: {sorted(services_by_name)}"
            )
        if len(parts) == 1:
            excluded_services.add(service_name)
            continue
        method_name = parts[1]
        methods = getattr(service_cls, USE_CASE_METHODS_ATTR, {})
        if method_name not in methods:
            raise ValueError(
                f"exclude_methods entry {raw!r} names unknown method "
                f"'{service_name}.{method_name}'. Available: {sorted(methods)}"
            )
        excluded_methods.add(f"{service_name}.{method_name}")
    return frozenset(excluded_services), frozenset(excluded_methods)


@dataclass(frozen=True)
class ExposurePolicy:
    """Per-config method visibility across every UseCase surface."""

    enable_mutation: bool = True
    excluded_services: frozenset[str] = frozenset()
    excluded_methods: frozenset[str] = frozenset()

    @classmethod
    def from_config(cls, config: UseCaseAppConfig) -> ExposurePolicy:
        excluded_services, excluded_methods = parse_exclude_methods(
            config.exclude_methods,
            config.services,
        )
        return cls(
            enable_mutation=config.enable_mutation,
            excluded_services=excluded_services,
            excluded_methods=excluded_methods,
        )

    def is_excluded(self, service_cls: type, method_name: str) -> bool:
        """Return True when ``exclude_methods`` explicitly hides the method."""
        service_name = service_cls.__name__
        return (
            service_name in self.excluded_services
            or f"{service_name}.{method_name}" in self.excluded_methods
        )

    def is_service_hidden(self, service_cls: type) -> bool:
        """True when ``exclude_methods`` hides EVERY method of the service.

        A fully hidden service should behave as if it were not configured at
        all — absent from listings, instructions, and "available" error
        messages. Only ``exclude_methods`` counts: ``enable_mutation`` is a
        capability toggle (its per-method "mutation disabled" error is a
        feature), not a hiding mechanism.
        """
        service_name = service_cls.__name__
        if service_name in self.excluded_services:
            return True
        methods = getattr(service_cls, USE_CASE_METHODS_ATTR, {})
        if not methods:
            return False
        return all(
            f"{service_name}.{method_name}" in self.excluded_methods
            for method_name in methods
        )

    def exposes(self, service_cls: type, method_name: str) -> bool:
        """Return True when the method should be visible on a surface."""
        methods = getattr(service_cls, USE_CASE_METHODS_ATTR, {})
        meta = methods.get(method_name)
        if meta is None or self.is_excluded(service_cls, method_name):
            return False
        kind = meta.get("kind", "query") if isinstance(meta, dict) else "query"
        return not (kind == "mutation" and not self.enable_mutation)

    def visible_methods(self, service_cls: type) -> dict[str, dict[str, Any]]:
        """Return exposed method metadata in declaration order."""
        methods = getattr(service_cls, USE_CASE_METHODS_ATTR, {})
        return {
            name: meta
            for name, meta in methods.items()
            if self.exposes(service_cls, name)
        }
