"""UseCase MCP configuration types."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel, Field, model_validator

from nexusx.use_case.business import UseCaseService
from nexusx.use_case.exposure import parse_exclude_methods


class UseCaseAppConfig(BaseModel):
    """Configuration for a UseCase application in MCP server.

    Attributes:
        name: Application name (required)
        services: List of UseCaseService subclasses for this app (required)
        description: Optional application description
        enable_mutation: Whether mutation methods are exposed via MCP (default: True).
            When False, mutation methods are hidden from list_services,
            describe_service, and call_use_case tools.
        exclude_methods: Methods hidden from every surface built with this config
            (FastAPI router, JSON-RPC, CLI, legacy introspector, compose GraphQL
            MCP schema and executor). Entries are ``"ServiceName"`` (whole
            service) or ``"ServiceName.method_name"`` (single method). Entries are
            validated against ``services`` so an unknown service or method fails
            at config construction. Because each surface factory takes its own
            config, REST and MCP can hide different methods.
        context_extractor: Optional callback that extracts request-scoped context
            (e.g. user identity from Authorization header). Receives the FastMCP
            Context object and returns a dict injected into UseCaseService methods
            via ``FromContext`` annotated parameters. Can be sync or async.
    """

    model_config = {"arbitrary_types_allowed": True}

    name: str
    services: list[type[UseCaseService]]
    description: str | None = None
    enable_mutation: bool = True
    exclude_methods: list[str] = Field(default_factory=list)
    context_extractor: Callable[[Any], dict | Awaitable[dict]] | None = None

    @model_validator(mode="after")
    def validate_exclude_methods(self) -> UseCaseAppConfig:
        parse_exclude_methods(self.exclude_methods, self.services)
        return self
