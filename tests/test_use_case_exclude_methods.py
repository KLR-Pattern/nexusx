"""Tests for ``UseCaseAppConfig.exclude_methods`` across every UseCase surface.

Covers config validation, the shared ``ExposurePolicy`` filter, and the six
surfaces that consume it: FastAPI router, compose GraphQL MCP schema/executor,
JSON-RPC, CLI, and the legacy ``ServiceIntrospector``.
"""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, ValidationError
from typer.testing import CliRunner

from nexusx.decorator import mutation, query
from nexusx.use_case.business import UseCaseService
from nexusx.use_case.cli import create_use_case_cli
from nexusx.use_case.compose_executor import execute_compose_query
from nexusx.use_case.compose_schema import build_compose_schema
from nexusx.use_case.exposure import ExposurePolicy
from nexusx.use_case.introspector import ServiceIntrospector
from nexusx.use_case.jsonrpc import create_use_case_jsonrpc_router
from nexusx.use_case.router import create_router
from nexusx.use_case.types import UseCaseAppConfig


class PublicDTO(BaseModel):
    id: int
    name: str


class SecretDTO(BaseModel):
    token: str


class UserService(UseCaseService):
    """User management service."""

    @query
    async def list_users(cls) -> list[PublicDTO]:
        """List users."""
        return [PublicDTO(id=1, name="Alice")]

    @query
    async def fetch_secret(cls) -> SecretDTO:
        """Return a secret."""
        return SecretDTO(token="hidden")

    @mutation
    async def rotate_secret(cls) -> SecretDTO:
        """Rotate a secret."""
        return SecretDTO(token="rotated")


class AuditService(UseCaseService):
    """Audit service."""

    @query
    async def ping(cls) -> str:
        """Return pong."""
        return "pong"


def _config(**overrides) -> UseCaseAppConfig:
    values = {
        "name": "test",
        "services": [UserService, AuditService],
        "exclude_methods": ["UserService.fetch_secret", "UserService.rotate_secret"],
    }
    values.update(overrides)
    return UseCaseAppConfig(**values)


def _fastapi_client(config: UseCaseAppConfig) -> TestClient:
    app = FastAPI()
    app.include_router(create_router(config))
    return TestClient(app)


def _jsonrpc_client(config: UseCaseAppConfig) -> TestClient:
    app = FastAPI()
    app.include_router(create_use_case_jsonrpc_router(config))
    return TestClient(app)


def _rpc(method: str, params: dict | None = None) -> dict:
    return {"jsonrpc": "2.0", "method": method, "params": params or {}, "id": 1}


# ──────────────────────────────────────────────────────────────────────
# Config validation
# ──────────────────────────────────────────────────────────────────────


class TestConfigValidation:
    def test_accepts_method_and_service_entries(self) -> None:
        config = UseCaseAppConfig(
            name="test",
            services=[UserService, AuditService],
            exclude_methods=["UserService.fetch_secret", "AuditService"],
        )
        policy = ExposurePolicy.from_config(config)
        assert policy.is_excluded(UserService, "fetch_secret")
        assert policy.is_excluded(AuditService, "ping")

    def test_duplicate_entries_are_ignored(self) -> None:
        config = UseCaseAppConfig(
            name="test",
            services=[UserService],
            exclude_methods=["UserService.fetch_secret", "UserService.fetch_secret"],
        )
        assert ExposurePolicy.from_config(config).is_excluded(UserService, "fetch_secret")

    def test_rejects_unknown_service(self) -> None:
        with pytest.raises(ValidationError, match="unknown service"):
            UseCaseAppConfig(
                name="test",
                services=[UserService],
                exclude_methods=["MissingService.fetch_secret"],
            )

    def test_rejects_unknown_method(self) -> None:
        with pytest.raises(ValidationError, match="unknown method"):
            UseCaseAppConfig(
                name="test",
                services=[UserService],
                exclude_methods=["UserService.fetch_secre"],
            )

    @pytest.mark.parametrize(
        "entry",
        [
            "",
            "   ",
            "UserService.",
            ".fetch_secret",
            "UserService.fetch_secret.extra",
            "User Service.fetch_secret",
            "UserService.fetch_secret ",
        ],
    )
    def test_rejects_malformed_entries(self, entry: str) -> None:
        with pytest.raises(ValidationError):
            UseCaseAppConfig(
                name="test",
                services=[UserService],
                exclude_methods=[entry],
            )


# ──────────────────────────────────────────────────────────────────────
# FastAPI router
# ──────────────────────────────────────────────────────────────────────


class TestFastAPIRouter:
    def test_excluded_method_has_no_route(self) -> None:
        client = _fastapi_client(_config())
        assert client.post("/api/user_service/list_users", json={}).status_code == 200
        assert client.post("/api/user_service/fetch_secret", json={}).status_code == 404
        assert client.post("/api/user_service/rotate_secret", json={}).status_code == 404

    def test_whole_service_exclusion_removes_all_routes(self) -> None:
        client = _fastapi_client(_config(exclude_methods=["AuditService"]))
        assert client.post("/api/audit_service/ping", json={}).status_code == 404


# ──────────────────────────────────────────────────────────────────────
# Compose GraphQL schema and executor
# ──────────────────────────────────────────────────────────────────────


class TestComposeSurface:
    def test_schema_omits_excluded_methods_and_their_types(self) -> None:
        config = _config()
        schema = build_compose_schema(config)
        sdl = schema.render_sdl()
        assert "list_users" in sdl
        assert "fetch_secret" not in sdl
        assert "rotate_secret" not in sdl
        assert "SecretDTO" not in sdl
        assert schema.render_method_sdl("UserService", "list_users") is not None
        assert schema.render_method_sdl("UserService", "fetch_secret") is None

    async def test_executor_rejects_excluded_method(self) -> None:
        config = _config()
        schema = build_compose_schema(config)
        # The excluded query is absent from the schema, yet the executor must
        # also refuse a hand-written query that names it directly.
        result = await execute_compose_query(
            config, schema, "{ UserService { fetch_secret { token } } }"
        )
        assert result["data"] is None
        assert result["errors"][0]["extensions"]["code"] == "METHOD_EXCLUDED"
        assert "is excluded by app config" in result["errors"][0]["message"]

    async def test_executor_rejects_excluded_mutation(self) -> None:
        config = _config()
        schema = build_compose_schema(config)
        result = await execute_compose_query(
            config, schema, "mutation { UserService { rotate_secret { token } } }"
        )
        assert result["data"] is None
        assert result["errors"][0]["extensions"]["code"] == "METHOD_EXCLUDED"

    async def test_unexcluded_method_still_executes(self) -> None:
        config = _config()
        schema = build_compose_schema(config)
        result = await execute_compose_query(
            config, schema, "{ UserService { list_users { id } } }"
        )
        assert result["errors"] == []
        rows = result["data"]["UserService"]["list_users"]
        assert [row.model_dump() for row in rows] == [{"id": 1}]


class TestComposeMcpServer:
    async def test_describe_compose_method_hides_excluded_method(self) -> None:
        from fastmcp import Client

        from nexusx.use_case.compose_mcp_server import create_use_case_graphql_mcp_server

        server = create_use_case_graphql_mcp_server(apps=[_config()])
        async with Client(server) as client:
            hidden = await client.call_tool(
                "describe_compose_method",
                {"service_name": "UserService", "method_name": "fetch_secret"},
            )
            visible = await client.call_tool(
                "describe_compose_method",
                {"service_name": "UserService", "method_name": "list_users"},
            )
        hidden_payload = json.loads(hidden.content[0].text)
        visible_payload = json.loads(visible.content[0].text)
        assert hidden_payload["success"] is False
        assert hidden_payload["error_type"] == "method_not_found"
        assert visible_payload["success"] is True
        assert visible_payload["data"]["method"]["name"] == "list_users"


# ──────────────────────────────────────────────────────────────────────
# JSON-RPC
# ──────────────────────────────────────────────────────────────────────


class TestJsonRpc:
    def test_discover_and_describe_hide_excluded_methods(self) -> None:
        client = _jsonrpc_client(_config())
        discover = client.post("/rpc", json=_rpc("rpc.discover")).json()["result"]
        user_service = next(item for item in discover if item["name"] == "UserService")
        assert user_service["methods_count"] == 1

        described = client.post(
            "/rpc", json=_rpc("rpc.describe", {"service": "UserService"})
        ).json()["result"]
        assert [method["name"] for method in described["methods"]] == ["list_users"]

        schema = client.post("/rpc", json=_rpc("rpc.schema")).json()["result"]
        assert "UserService.list_users" in schema["methods"]
        assert "UserService.fetch_secret" not in schema["methods"]
        assert "UserService.rotate_secret" not in schema["methods"]

    def test_calling_excluded_method_returns_method_not_found(self) -> None:
        client = _jsonrpc_client(_config())
        body = client.post("/rpc", json=_rpc("UserService.fetch_secret")).json()
        assert body["error"]["code"] == -32601
        assert "is excluded" in body["error"]["message"]


# ──────────────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────────────


class TestCli:
    def test_excluded_method_not_registered(self) -> None:
        runner = CliRunner()
        cli = create_use_case_cli(_config())
        for command in ("fetch_secret", "rotate_secret"):
            result = runner.invoke(cli, ["user-service", command, "--help"])
            assert result.exit_code != 0 or "No such command" in result.output

        working = runner.invoke(cli, ["user-service", "list_users"])
        assert working.exit_code == 0
        assert json.loads(working.output) == [{"id": 1, "name": "Alice"}]


# ──────────────────────────────────────────────────────────────────────
# Legacy ServiceIntrospector
# ──────────────────────────────────────────────────────────────────────


class TestServiceIntrospector:
    def test_policy_hides_methods_from_listing_and_description(self) -> None:
        config = _config()
        introspector = ServiceIntrospector(config.services, ExposurePolicy.from_config(config))
        user_service = next(
            item for item in introspector.list_services() if item["name"] == "UserService"
        )
        assert user_service["methods_count"] == 1
        described = introspector.describe_service("UserService")
        assert described is not None
        assert [method["name"] for method in described["methods"]] == ["list_users"]

    def test_default_introspector_keeps_all_methods(self) -> None:
        introspector = ServiceIntrospector([UserService])
        described = introspector.describe_service("UserService")
        assert described is not None
        assert [method["name"] for method in described["methods"]] == [
            "list_users",
            "fetch_secret",
            "rotate_secret",
        ]
