"""Progressive-disclosure MCP server on top of UseCase compose schemas.

Entry point: ``create_use_case_graphql_mcp_server(apps, name) -> FastMCP``.

App metadata (name, description, service count) is published in the FastMCP
initialization ``instructions``. Three tools expose the compose surface:

- ``describe_compose_schema`` — service + method overview (compact).
- ``describe_compose_method`` — single method detail (args + return type + SDL fragment).
- ``compose_query`` — execute GraphQL query, return ``{data, errors}``.

Response envelope split (spec FR-007):
- Discovery tools return ``{success, data}`` / ``{success, error, error_type}``
  (matches existing ``mcp/types/errors.py`` helpers).
- ``compose_query`` returns graphql-standard ``{data, errors}``.

Note: This module builds its own internal app registry (``_ComposeAppEntry``)
rather than reusing ``UseCaseManager``. The legacy manager is shared with
the direct-call MCP / JSON-RPC / Voyager surfaces; coupling the new GraphQL
MCP's eager ``ComposeSchema`` construction to it would force every legacy
service (whose method signatures may use types ComposeTypeMapper doesn't
yet support, e.g. ``Decimal``) through schema validation at startup.
Keeping the registries separate lets users adopt the GraphQL MCP only for
apps whose types are ready.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from graphql import FieldNode, OperationDefinitionNode, OperationType, parse

from nexusx.mcp.annotations import destructive, read_only
from nexusx.mcp.types.errors import (
    MCPErrors,
    create_error_response,
    create_success_response,
)
from nexusx.use_case.business import UseCaseService
from nexusx.use_case.compose_executor import execute_compose_query
from nexusx.use_case.compose_schema import (
    ComposeSchema,
    build_compose_schema,
    type_ref_to_sdl,
)
from nexusx.use_case.exposure import ExposurePolicy
from nexusx.use_case.types import UseCaseAppConfig

if TYPE_CHECKING:
    from fastmcp import Context, FastMCP

__all__ = ["create_use_case_graphql_mcp_server"]


# ──────────────────────────────────────────────────────────
# Optional dependency: fastmcp / mcp.types
#
# `import nexusx` must work without the `nexusx[fastmcp]` extra (fastmcp is an
# optional dependency). These names are therefore imported lazily, once, and
# cached — the call sites live on the `compose_query` hot path and must not
# re-enter the import system per call.
# ──────────────────────────────────────────────────────────

_FASTMCP_EXTRA_HINT = "pip install 'nexusx[fastmcp]'"

#: Cached namespace of runtime-only names (ToolError / AcceptedElicitation /
#: ElicitRequest / ElicitRequestFormParams / ElicitResult / InputRequiredResult).
_mcp_runtime_cache: Any = None


def _missing_fastmcp_error(feature: str = "nexusx UseCase GraphQL MCP") -> ImportError:
    """Build the actionable error for a missing optional `fastmcp` extra."""
    return ImportError(
        f"{feature} requires fastmcp (an optional dependency of nexusx): "
        f"{_FASTMCP_EXTRA_HINT}"
    )


def _bind_annotation_names() -> None:
    """Publish the optional-dependency names in this module's globals.

    ``get_type_hints()`` (used by fastmcp when it turns a tool function into a
    schema) evaluates annotations against ``fn.__globals__``, so ``Context`` must
    be importable from here at registration time. It is otherwise a
    ``TYPE_CHECKING``-only name — the import below only runs once fastmcp is
    known to be installed.
    """
    module_globals = globals()
    if "Context" not in module_globals:
        from fastmcp import Context

        module_globals["Context"] = Context


def _mcp_runtime() -> Any:
    """Return the cached fastmcp / mcp.types runtime names.

    Raises:
        ImportError: If the `nexusx[fastmcp]` extra is not installed. The
            message names the extra so callers see the fix, not a bare
            ``ModuleNotFoundError``.
    """
    global _mcp_runtime_cache
    if _mcp_runtime_cache is None:
        try:
            from fastmcp.exceptions import ToolError
            from fastmcp.server.elicitation import AcceptedElicitation
            from mcp.types import (
                ElicitRequest,
                ElicitRequestFormParams,
                ElicitResult,
                InputRequiredResult,
            )
        except ImportError as exc:  # pragma: no cover - exercised without the extra
            raise _missing_fastmcp_error() from exc
        _mcp_runtime_cache = SimpleNamespace(
            ToolError=ToolError,
            AcceptedElicitation=AcceptedElicitation,
            ElicitRequest=ElicitRequest,
            ElicitRequestFormParams=ElicitRequestFormParams,
            ElicitResult=ElicitResult,
            InputRequiredResult=InputRequiredResult,
        )
    return _mcp_runtime_cache


@dataclass
class _ComposeAppEntry:
    """Internal per-app bundle for the compose GraphQL MCP."""

    config: UseCaseAppConfig
    schema: ComposeSchema


def _service_label(count: int) -> str:
    return "service" if count == 1 else "services"


def _entry_exposure(entry: _ComposeAppEntry) -> ExposurePolicy:
    """The app's exposure policy — the schema carries it (built at startup).

    Falls back to building it for hand-constructed schemas.
    """
    return entry.schema.exposure or ExposurePolicy.from_config(entry.config)


def _visible_services(entry: _ComposeAppEntry) -> list[type[UseCaseService]]:
    """Services that are not fully hidden by ``exclude_methods``.

    A fully hidden service should behave as if it were not configured at all
    — it must not appear in the app directory or ``describe_compose_schema``.
    (``enable_mutation`` is a capability toggle, not a hiding mechanism: a
    mutation-only service under ``enable_mutation=False`` stays listed.)
    """
    policy = _entry_exposure(entry)
    return [
        service_cls
        for service_cls in entry.config.services
        if not policy.is_service_hidden(service_cls)
    ]


def _build_app_directory(registry: dict[str, _ComposeAppEntry]) -> str:
    """Build the app directory published in MCP initialization instructions."""
    entries = list(registry.values())
    if not entries:
        return "This MCP server exposes no UseCase apps."
    if len(entries) == 1:
        entry = entries[0]
        description = f" — {entry.config.description}" if entry.config.description else ""
        count = len(_visible_services(entry))
        return (
            f"UseCase app: '{entry.config.name}'{description} "
            f"({count} {_service_label(count)}). "
            "describe_compose_schema, describe_compose_method, and compose_query "
            "accept an optional app_name; omit it to use this app."
        )
    lines = [
        "UseCase apps (pass app_name to describe_compose_schema, "
        "describe_compose_method, and compose_query):"
    ]
    for entry in entries:
        description = f" — {entry.config.description}" if entry.config.description else ""
        count = len(_visible_services(entry))
        lines.append(
            f"- {entry.config.name}{description} ({count} {_service_label(count)})"
        )
    return "\n".join(lines)


def _merge_instructions(
    user_instructions: str | None, registry: dict[str, _ComposeAppEntry]
) -> str:
    app_directory = _build_app_directory(registry)
    if user_instructions:
        return f"{user_instructions}\n\n{app_directory}"
    return app_directory


def create_use_case_graphql_mcp_server(
    apps: list[UseCaseAppConfig],
    name: str = "nexusx UseCase GraphQL API",
    *,
    confirm_mutations: bool = False,
    instructions: str | None = None,
) -> FastMCP:
    """Create a progressive-disclosure MCP server.

    App metadata (name, description, service count) is published in the MCP
    initialization ``instructions`` together with any caller-supplied guide.

    Args:
        apps: One or more ``UseCaseAppConfig``. Each app's ``ComposeSchema`` is
            built eagerly at this call, so schema errors surface here (not at
            query time).
        name: MCP server name (shown in protocol handshake).
        confirm_mutations: Contract layer of AI mutation safety (experimental).
            When True, ``compose_query`` gates mutations behind a human
            confirmation via the SEP-2322 guard pattern: the first round
            returns an ``InputRequiredResult`` (an ask, not an error); the
            client re-calls with the human's answer, and only ``accept``
            executes. Clients that did not declare elicitation capability
            (embedded agents with empty capabilities) pass through ungated —
            fail-open, demo scope; a spec'd contract layer fails closed.
        instructions: Optional usage guide agents receive with the
            ``initialize`` handshake (MCP protocol field). The auto-generated
            app directory is appended after this guide. Keep the custom guide
            short — instructions are resident context for the whole session.

    Returns:
        ``FastMCP`` instance.

    Raises:
        ComposeSchemaError: If any app's schema fails to build.
        ValueError: If two apps share a name.
        ImportError: If the `nexusx[fastmcp]` extra is not installed.
    """
    try:
        from fastmcp import FastMCP
    except ImportError as exc:  # pragma: no cover - exercised without the extra
        raise _missing_fastmcp_error() from exc
    # fastmcp resolves the tool annotations through get_type_hints(); make the
    # optional-dependency names importable from this module first.
    _bind_annotation_names()

    registry: dict[str, _ComposeAppEntry] = {}
    for app_config in apps:
        if app_config.name in registry:
            raise ValueError(f"App with name '{app_config.name}' already exists")
        registry[app_config.name] = _ComposeAppEntry(
            config=app_config,
            schema=build_compose_schema(app_config),
        )

    mcp: FastMCP = FastMCP(
        name,
        instructions=_merge_instructions(instructions, registry),
    )
    _register_describe_compose_schema(mcp, registry)
    _register_describe_compose_method(mcp, registry)
    _register_compose_query(mcp, registry, confirm_mutations=confirm_mutations)
    return mcp


def _get_app(registry: dict[str, _ComposeAppEntry], name: str) -> _ComposeAppEntry | None:
    """Lookup with case-insensitive fallback. Returns None if not found."""
    if name in registry:
        return registry[name]
    name_lower = name.lower()
    for key, entry in registry.items():
        if key.lower() == name_lower:
            return entry
    return None


def _resolve_app(
    registry: dict[str, _ComposeAppEntry], app_name: str | None
) -> tuple[_ComposeAppEntry | None, tuple[str, MCPErrors] | None]:
    """Resolve ``app_name``, defaulting to the sole app when omitted."""
    if app_name is None:
        if len(registry) == 1:
            return next(iter(registry.values())), None
        return None, (
            "app_name is required when multiple apps are configured. "
            f"Available: {list(registry.keys())}. "
            "See the server instructions for available apps.",
            MCPErrors.APP_NAME_REQUIRED,
        )
    entry = _get_app(registry, app_name)
    if entry is None:
        return None, (
            f"App '{app_name}' not found. Available: {list(registry.keys())}.",
            MCPErrors.APP_NOT_FOUND,
        )
    return entry, None


# ---------------------------------------------------------------------------
# describe_compose_schema
# ---------------------------------------------------------------------------


def _register_describe_compose_schema(
    mcp: FastMCP, registry: dict[str, _ComposeAppEntry]
) -> None:
    @mcp.tool(annotations=read_only())
    def describe_compose_schema(app_name: str | None = None) -> dict[str, Any]:
        """List services and methods for an app.

        Compact: only name / kind (query|mutation) / description per method.
        For parameter and return type details, call
        ``describe_compose_method(app_name=..., service_name=..., method_name=...)``.
        When only one app is configured, ``app_name`` may be omitted.
        """
        entry, error = _resolve_app(registry, app_name)
        if error is not None:
            return create_error_response(error[0], error[1])

        services_payload: list[dict[str, Any]] = []
        # A fully hidden service behaves as if it were not configured at all.
        for service_cls in _visible_services(entry):
            service_name = service_cls.__name__
            query_type = entry.schema.registry.get(f"{service_name}Query")
            mutation_type = entry.schema.registry.get(f"{service_name}Mutation")
            methods: list[dict[str, Any]] = []
            if query_type is not None:
                for f in query_type.fields:
                    methods.append({
                        "name": f.name,
                        "kind": "query",
                        "description": f.description,
                    })
            if mutation_type is not None:
                for f in mutation_type.fields:
                    methods.append({
                        "name": f.name,
                        "kind": "mutation",
                        "description": f.description,
                    })
            services_payload.append({
                "name": service_name,
                "description": service_cls.__doc__,
                "methods": methods,
            })
        return create_success_response({
            "app_name": entry.config.name,
            "services": services_payload,
            "hint": (
                "Call describe_compose_method(app_name=..., service_name=..., "
                "method_name=...) for parameter and return type details."
            ),
        })


# ---------------------------------------------------------------------------
# describe_compose_method
# ---------------------------------------------------------------------------


def _register_describe_compose_method(
    mcp: FastMCP, registry: dict[str, _ComposeAppEntry]
) -> None:
    @mcp.tool(annotations=read_only())
    def describe_compose_method(
        service_name: str,
        method_name: str,
        app_name: str | None = None,
    ) -> dict[str, Any]:
        """Get detailed info for a single method: args, return type, and an SDL fragment.

        The SDL fragment contains the method field on its ``{Service}Query`` (or
        ``{Service}Mutation``) type plus the transitive closure of the return
        type's DTO / enum / scalar dependencies — enough to formulate a
        ``compose_query`` call without loading the full schema.
        When only one app is configured, ``app_name`` may be omitted.
        """
        entry, error = _resolve_app(registry, app_name)
        if error is not None:
            return create_error_response(error[0], error[1])

        service_cls = next(
            (
                s
                for s in entry.config.services
                if s.__name__ == service_name
                and not _entry_exposure(entry).is_service_hidden(s)
            ),
            None,
        )
        if service_cls is None:
            return create_error_response(
                f"Service '{service_name}' not found in app '{entry.config.name}'.",
                MCPErrors.SERVICE_NOT_FOUND,
            )

        query_type = entry.schema.registry.get(f"{service_name}Query")
        mutation_type = entry.schema.registry.get(f"{service_name}Mutation")

        method_field = None
        kind: str | None = None
        if query_type is not None:
            for f in query_type.fields:
                if f.name == method_name:
                    method_field = f
                    kind = "query"
                    break
        if method_field is None and mutation_type is not None:
            for f in mutation_type.fields:
                if f.name == method_name:
                    method_field = f
                    kind = "mutation"
                    break
        if method_field is None or kind is None:
            return create_error_response(
                f"Method '{method_name}' not found on service '{service_name}'.",
                MCPErrors.METHOD_NOT_FOUND,
            )

        sdl = entry.schema.render_method_sdl(service_name, method_name) or ""
        return create_success_response({
            "app_name": entry.config.name,
            "service_name": service_name,
            "method": {
                "name": method_field.name,
                "kind": kind,
                "description": method_field.description,
                "args": [_arg_to_dict(a) for a in method_field.args],
                "return_type": type_ref_to_sdl(method_field.type_ref),
            },
            "sdl": sdl,
        })


def _arg_to_dict(a: Any) -> dict[str, Any]:
    return {
        "name": a.name,
        "type": type_ref_to_sdl(a.type_ref),
        "has_default": a.has_default,
        "default_value": a.default_value if a.has_default else None,
        "description": a.description,
    }


# ---------------------------------------------------------------------------
# compose_query
# ---------------------------------------------------------------------------

# Guard-pattern constants (SEP-2322). ``request_state`` is an opaque
# correlation token the client echoes back; a constant is enough for the
# demo — a spec'd contract layer would mint a nonce (anti-replay).
_CONFIRM_KEY = "confirm"
_CONFIRM_STATE = "mutation-confirm:v1"


def mutation_fields(query: str) -> list[str]:
    """Top-level mutation fields in ``Service.method`` form ([] if none).

    Parse errors yield ``[]`` — the executor surfaces the real parse error
    with full context; the confirmation gate must not shadow it with its own.
    """
    try:
        doc = parse(query)
    except Exception:
        return []
    found: list[str] = []
    for defn in doc.definitions:
        if (
            not isinstance(defn, OperationDefinitionNode)
            or defn.operation != OperationType.MUTATION
        ):
            continue
        for service_sel in defn.selection_set.selections:
            if not isinstance(service_sel, FieldNode):
                continue
            if service_sel.selection_set is None:
                found.append(service_sel.name.value)
                continue
            for method_sel in service_sel.selection_set.selections:
                if isinstance(method_sel, FieldNode):
                    found.append(f"{service_sel.name.value}.{method_sel.name.value}")
    return found


def _client_can_confirm(ctx: Context | None) -> bool:
    """True when the connected client declared elicitation capability."""
    if ctx is None:
        return False
    try:
        caps = ctx.session.client_capabilities
    except Exception:
        return False
    return getattr(caps, "elicitation", None) is not None


def _confirm_verdict(ctx: Context | None) -> bool | None:
    """Read the human's answer from a prior ask leg.

    True — confirmed (accept + ``value`` true); False — declined, cancelled,
    or answered false; None — no answer yet (first round, or a retry without
    responses — ask again).
    """
    if ctx is None:
        return None
    responses = ctx.input_responses
    if not responses:
        return None
    result = responses.get(_CONFIRM_KEY)
    if not isinstance(result, _mcp_runtime().ElicitResult):
        return None
    if result.action != "accept":
        return False
    content = result.content or {}
    return content.get("value") is True


def _register_compose_query(
    mcp: FastMCP,
    registry: dict[str, _ComposeAppEntry],
    *,
    confirm_mutations: bool,
) -> None:
    # AI mutation safety (hint layer): compose_query executes methods by name,
    # query or mutation alike — read-only only when no service exposes a
    # mutation method (a `{Service}Mutation` entry in the compose registry).
    has_mutations = any(
        entry.schema.registry.get(f"{service_cls.__name__}Mutation") is not None
        for entry in registry.values()
        for service_cls in entry.config.services
    )
    exec_annotations = destructive() if has_mutations else read_only()

    @mcp.tool(annotations=exec_annotations)
    async def compose_query(
        query: str,
        ctx: Context,
        variables: dict[str, Any] | None = None,
        app_name: str | None = None,
    ) -> dict[str, Any]:
        """Execute a GraphQL query against an app's UseCase compose schema.

        Returns graphql-standard ``{data, errors}``. ``data`` is nested by
        service then method (e.g. ``{TaskService: {list_tasks: [...]}}``).
        Introspection queries (``__schema``, ``__type``) and the
        ``__typename`` meta-field are rejected — use
        ``describe_compose_schema`` and ``describe_compose_method`` for
        schema discovery.

        When the server runs with mutation confirmation, a mutation call
        first returns an input-required ask naming the mutation fields
        (``Service.method``). Surface it to the human; re-issue the identical
        call with the human's answer to execute (accept) or abort (decline).

        Pass string arguments via ``variables`` — never inline them as GraphQL
        string literals. Inline strings containing quotes (``"``), backslashes
        or newlines produce unparseable queries; ``variables`` sidesteps all
        escaping::

            query: 'mutation($t: String!) { TaskService { create_task(title: $t) { id } } }'
            variables: {"t": 'He said "hi" \\ done'}

        A query that declares ``$variables`` fails fast with a clear error if
        the values are missing. Variable default values
        (``$t: String = "x"``) are not applied — pass every declared variable
        explicitly.

        When only one app is configured, ``app_name`` may be omitted.
        """
        entry, error = _resolve_app(registry, app_name)
        if error is not None:
            return {
                "data": None,
                "errors": [{"message": error[0]}],
            }

        # AI mutation safety (contract layer): a mutation from a
        # confirmation-capable client must be confirmed by the human behind
        # it. Two ask mechanisms, by connection era:
        # - handshake-era connections (pre 2026-07-28): server-initiated
        #   ``ctx.elicit()`` — a synchronous round-trip;
        # - modern connections: elicit raises ToolError → the SEP-2322 guard
        #   pattern (the ask is the legitimate result of this leg; the
        #   continuation round carries the answer in ctx.input_responses).
        if confirm_mutations:
            targets = mutation_fields(query)
            if targets and _client_can_confirm(ctx):
                message = (
                    "Confirm mutation: " + ", ".join(targets)
                    + ". Decline to abort without executing."
                )
                rt = _mcp_runtime()
                try:
                    answer = await ctx.elicit(message, response_type=bool)
                    confirmed = (
                        isinstance(answer, rt.AcceptedElicitation)
                        and answer.data is True
                    )
                    if not confirmed:
                        return {
                            "data": None,
                            "errors": [{
                                "message": (
                                    "Mutation declined by user: "
                                    + ", ".join(targets)
                                ),
                            }],
                        }
                except rt.ToolError:
                    verdict = _confirm_verdict(ctx)
                    if verdict is None:
                        return rt.InputRequiredResult(
                            input_requests={
                                _CONFIRM_KEY: rt.ElicitRequest(
                                    params=rt.ElicitRequestFormParams(
                                        message=message,
                                        requested_schema={
                                            "type": "object",
                                            "properties": {
                                                "value": {
                                                    "type": "boolean",
                                                    "title": "Confirm",
                                                }
                                            },
                                            "required": ["value"],
                                        },
                                    )
                                )
                            },
                            request_state=_CONFIRM_STATE,
                        )
                    if verdict is False:
                        return {
                            "data": None,
                            "errors": [{
                                "message": (
                                    "Mutation declined by user: "
                                    + ", ".join(targets)
                                ),
                            }],
                        }

        context: dict[str, Any] = {}
        if entry.config.context_extractor is not None:
            try:
                extracted = entry.config.context_extractor(None)
                if hasattr(extracted, "__await__"):
                    extracted = await extracted
                if isinstance(extracted, dict):
                    context = extracted
            except Exception as exc:  # noqa: BLE001 — context extraction failure shouldn't 500
                return {
                    "data": None,
                    "errors": [{
                        "message": (
                            f"context_extractor raised "
                            f"{type(exc).__name__}: {exc}"
                        ),
                    }],
                }

        return await execute_compose_query(
            app=entry.config,
            schema=entry.schema,
            query=query,
            context=context,
            variables=variables,
        )
