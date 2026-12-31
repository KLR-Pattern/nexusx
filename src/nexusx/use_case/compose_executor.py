"""Executor for UseCase compose GraphQL queries.

Receives a standard GraphQL query string and returns ``{data, errors}`` per
graphql convention. Layered strictly on top of ``ComposeSchema`` and the
existing ``QueryParser`` / ``subset.build_subset_model`` — no new infrastructure.

Execution contract (spec FR-004a, research.md R5):
- Service methods are invoked directly with kwargs derived from GraphQL args
  plus ``FromContext`` values pulled from the caller-supplied ``context`` dict.
- The executor does **NOT** wrap results in ``Resolver()``. Service methods
  own that responsibility (they call ``Resolver().resolve(dtos)`` themselves
  when they want auto-load / post_* / Collector semantics).
- After each method returns, results are projected via
  ``subset.build_subset_model`` so only the requested fields are serialized.

Introspection routing is root-level only: a document whose operation root
selects ``__schema`` / ``__type`` is rejected with a hint pointing to
``describe_compose_schema`` / ``describe_compose_method`` (spec FR-008).
The ``__typename`` meta-field is NOT introspection (it is valid on any
selection set) and is rejected with its own explicit hint — it is not a
compose field surface. Both checks run at AST level before any service
method is invoked.
"""

from __future__ import annotations

import asyncio
import enum
import inspect
import types
from collections.abc import Awaitable, Callable
from typing import Any, Union, get_args, get_origin

from graphql import OperationDefinitionNode, parse
from pydantic import BaseModel, TypeAdapter

from nexusx.annotation_utils import unwrap_func
from nexusx.query_parser import FieldSelection, QueryParser, find_nested_alias
from nexusx.use_case.business import UseCaseService
from nexusx.use_case.compose_schema import ComposeSchema
from nexusx.use_case.compose_type_mapper import is_from_context_annotation
from nexusx.use_case.exposure import ExposurePolicy
from nexusx.use_case.selection import build_subset_model
from nexusx.use_case.types import UseCaseAppConfig
from nexusx.utils.root_fields import (
    document_contains_field,
    document_root_fields,
    parse_root_fields,
)

__all__ = [
    "execute_compose_query",
    "is_introspection_query",
    "compose_introspect",
]


_INTROSPECTION_REJECTION_HINT = (
    "GraphQL introspection is not available via compose_query. "
    "Use describe_compose_schema(app_name=...) and "
    "describe_compose_method(app_name=..., service_name=..., method_name=...) "
    "to discover the schema."
)

_TYPENAME_REJECTION_HINT = (
    "The __typename meta-field is not supported via compose_query. "
    "Use describe_compose_schema(app_name=...) and "
    "describe_compose_method(app_name=..., service_name=..., method_name=...) "
    "to discover the schema."
)

# ``__schema`` / ``__type`` are the only meta-fields valid at the query
# root operation type — selecting either routes the document to the
# introspection paths. ``__typename`` is a regular meta-field valid on any
# composite type and must never trigger that route (port of
# pydantic-resolve #334).
_ROOT_INTROSPECTION_FIELDS = frozenset({"__schema", "__type"})

# Appended to variables-contract errors when the query declares a variable
# default ($t: String = "x"). GraphQL spec would apply the default; nexusx's
# parser resolves variables purely from the provided dict (value_from_ast_
# untyped never reads default_value), so defaulted variables are required too
# — the error must say so instead of contradicting the query.
_VARIABLE_DEFAULTS_NOTE = (
    " Variable default values are not supported; every declared variable "
    "must be passed explicitly."
)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def is_introspection_query(query: str) -> bool:
    """Return True if the query roots select a GraphQL introspection field.

    Detection is root-level only (``__schema`` / ``__type``), AST-based with
    root-level fragment spreads expanded — comments, string literals and
    aliases never count. ``__typename`` is deliberately NOT introspection:
    it is a meta-field valid on any selection set, so a data query carrying
    it deeper in the tree still routes to the executor.
    """
    if not query or not any(name in query for name in _ROOT_INTROSPECTION_FIELDS):
        return False
    roots = parse_root_fields(query)
    if not roots:
        return False
    return any(root.name in _ROOT_INTROSPECTION_FIELDS for root in roots)


async def execute_compose_query(
    app: UseCaseAppConfig,
    schema: ComposeSchema,
    query: str,
    context: dict[str, Any] | None = None,
    variables: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute a UseCase compose query, returning graphql-standard ``{data, errors}``.

    ``compose_query`` execution entry point of the progressive-disclosure MCP.
    ``app`` and
    ``schema`` are pre-built by the MCP server factory (eager construction at
    startup); ``context`` is the dict returned by ``app.context_extractor``.

    Args:
        app: The ``UseCaseAppConfig`` the query targets.
        schema: The ``ComposeSchema`` derived from ``app``.
        query: Standard GraphQL query string.
        context: ``FromContext`` parameter values, keyed by parameter name.
        variables: Values for ``$variables`` declared by the query. Pass string
            arguments this way instead of inlining them as GraphQL literals —
            inline strings containing quotes, backslashes or newlines are the
            #1 source of agent-authored parse errors. Every declared variable
            must be provided: variable default values (``$t: String = "x"``)
            are not applied.

    Returns:
        ``{"data": <nested service→method→result>, "errors": []}`` on success;
        ``{"data": null, "errors": [...]}`` on any failure (parse, introspection
        rejection, service exception, missing context, etc.).
    """
    # 1. Parse query → AST.
    try:
        document = parse(query)
    except Exception as exc:  # noqa: BLE001 — graphql parse errors vary in shape
        return _error_response(f"Failed to parse query: {exc}")

    # 1.5 Variables contract check — friendly failure before any execution.
    #     Without it, a missing variable silently resolves to graphql's
    #     Undefined and dies later inside argument coercion with a cryptic
    #     message. Variables belong to the (single) operation's definitions.
    #     Declared defaults ($t: String = "x") count as declared variables:
    #     they are never auto-applied (see _VARIABLE_DEFAULTS_NOTE), so the
    #     error names the limitation only when the query uses one — a plain
    #     $t: String! omission keeps a to-the-point message.
    defined_vars: list[str] = []
    defaulted_vars: set[str] = set()
    for definition in document.definitions:
        if isinstance(definition, OperationDefinitionNode):
            for vd in definition.variable_definitions or []:
                defined_vars.append(vd.variable.name.value)
                if vd.default_value is not None:
                    defaulted_vars.add(vd.variable.name.value)
            break
    if defined_vars and variables is None:
        message = (
            f"Query declares variables {defined_vars} but none were provided — "
            "pass them via the 'variables' argument (recommended for any "
            "string containing quotes, backslashes or newlines)."
        )
        if defaulted_vars:
            message += _VARIABLE_DEFAULTS_NOTE
        return _error_response(message)
    missing_vars = [name for name in defined_vars if name not in (variables or {})]
    if missing_vars:
        message = f"Missing variables: {missing_vars}."
        if set(missing_vars) & defaulted_vars:
            message += _VARIABLE_DEFAULTS_NOTE
        return _error_response(message)

    # 2. Reject introspection (FR-008) before any service call. Root-level
    #    __schema / __type only — a data query carrying __typename deeper
    #    in the tree is NOT an introspection query (it gets its own hint in
    #    step 2.5), and a nested __-prefixed field flows to normal unknown-
    #    field validation instead of hijacking the whole document.
    roots = document_root_fields(document)
    if roots is not None and any(
        root.name in _ROOT_INTROSPECTION_FIELDS for root in roots
    ):
        return _error_response(_INTROSPECTION_REJECTION_HINT)

    # 2.5 Reject the __typename meta-field anywhere in the document. It is
    #     not a compose field surface; one upfront, actionable message beats
    #     per-level unknown-service / unknown-field errors (root vs DTO
    #     depth produce very different messages today).
    if document_contains_field(document, "__typename"):
        return _error_response(_TYPENAME_REJECTION_HINT)

    # 3. Convert AST → FieldSelection tree (reuses existing QueryParser).
    #    specs/023: keys are response keys; duplicate-key conflicts from the
    #    parser surface as ALIAS_CONFLICT errors (FR-007).
    #    Issue #142: parse PER OPERATION (the flat merged view cross-
    #    contaminated same-name groups across operations). compose_query
    #    takes a bare query string with no operationName channel, so the
    #    document must contain exactly one operation.
    #    Variables resolve to their values during argument extraction
    #    (QueryParser.parse_operations forwards them).
    parser = QueryParser()
    try:
        operations = parser.parse_operations(document, variables)
    except ValueError as exc:
        return _error_response(str(exc), code="ALIAS_CONFLICT")
    if not operations:
        return _error_response("Query has no operations.")
    if len(operations) > 1:
        return _error_response(
            "compose_query requires a document with exactly one operation; "
            f"got {len(operations)}. GraphQL executes one operation per "
            "request — split the document (or use the entity-first "
            "GraphQLHandler, which honors operationName)."
        )
    selections = operations[0].selections

    # 3.5 specs/023 US2: method-level aliases are supported on @query
    #     methods; nested-field aliases are out of scope and rejected
    #     loudly (FR-009) — never silently dropped.
    nested_alias = _find_nested_alias(selections)
    if nested_alias is not None:
        dotted, field_name = nested_alias
        return _error_response(
            "Nested-field aliases are not supported by compose_query "
            f"('{field_name}' aliased to '{dotted.rsplit('.', 1)[-1]}' "
            f"at '{dotted}'); only method-level aliases are.",
            code="ALIAS_CONFLICT",
        )

    # 4. For each operation, plan + execute.
    try:
        data, field_errors = await _execute_operations(
            app, schema, selections, context or {}
        )
    except _ComposeExecutionError as exc:
        return _error_response(str(exc), exc.service_method, code=exc.code)
    except Exception as exc:  # noqa: BLE001 — surface as graphql error, not 500
        return _error_response(f"{type(exc).__name__}: {exc}")

    return {"data": data, "errors": field_errors}


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


class _ComposeExecutionError(Exception):
    """Internal control-flow exception carrying service/method context."""

    def __init__(
        self,
        message: str,
        service_method: str | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.service_method = service_method
        self.code = code


async def _execute_operations(
    app: UseCaseAppConfig,
    schema: ComposeSchema,
    selections: dict[str, FieldSelection],
    context: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Run every operation in ``selections``; return ``(data, field_errors)``.

    For v1 simplicity: operations are executed sequentially. Within an
    operation, ``@query`` methods run concurrently via ``asyncio.gather`` and
    ``@mutation`` methods run serially in query-declaration order. This mirrors
    pydantic-resolve's compose executor.

    specs/023: execution-time failures are collected per field (the failing
    response key becomes ``null`` with an ``errors`` entry) instead of
    nulling the whole response; planning errors (unknown service/method,
    capability gates) still fail fast.

    specs/023 FR-006 (operation-scope fail-stop): once a mutation fails,
    every LATER mutation in the same operation is skipped and marked
    SKIPPED_PRIOR_FAILURE — across service-group boundaries, matching
    GraphQL's operation-level serial mutation semantics. Queries are
    unaffected by the abort flag.
    """
    # Reuse the policy the schema was built under (computed once at
    # startup) — fall back to building it for hand-constructed schemas.
    # A fully hidden service behaves as if it were not configured at all,
    # including the "Available" list in the not-found error.
    policy = getattr(schema, "exposure", None) or ExposurePolicy.from_config(
        app
    )
    services_by_name: dict[str, type[UseCaseService]] = {
        cls.__name__: cls
        for cls in app.services
        if not policy.is_service_hidden(cls)
    }

    data: dict[str, Any] = {}
    errors: list[dict[str, Any]] = []
    mutation_aborted = False
    for service_key, service_sel in selections.items():
        # specs/023: lookup identity is the original name, the response key
        # (which may be an alias) is what the caller sees.
        service_name = service_sel.name or service_key
        service_cls = services_by_name.get(service_name)
        if service_cls is None:
            raise _ComposeExecutionError(
                f"Service '{service_name}' not found in app '{app.name}'. "
                f"Available: {sorted(services_by_name)}.",
                service_method=service_name,
            )
        method_results, method_errors, aborted = await _execute_service_methods(
            app=app,
            schema=schema,
            service_cls=service_cls,
            service_sel=service_sel,
            context=context,
            service_key=service_key,
            mutation_aborted=mutation_aborted,
        )
        mutation_aborted = mutation_aborted or aborted
        data[service_key] = method_results
        errors.extend(method_errors)
    return data, errors


async def _execute_service_methods(
    app: UseCaseAppConfig,
    schema: ComposeSchema,
    service_cls: type[UseCaseService],
    service_sel: FieldSelection,
    context: dict[str, Any],
    service_key: str | None = None,
    mutation_aborted: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
    """Run each method selection under one service.

    Returns ``(results, errors, mutation_aborted)``: the third value tells
    the caller whether a mutation failed here (or the abort was inherited
    from a prior group) so later groups can skip their mutations too
    (specs/023 FR-006 operation-scope fail-stop).

    ``service_key`` (specs/023 P2) is the response key of the service group
    (alias when present) — error paths use it so clients can locate errors
    inside the data they received; defaults to the class name.
    """
    path_key = service_key or service_cls.__name__
    methods = getattr(service_cls, "__use_case_methods__", {})
    # The schema carries the policy built at startup; the fallback covers
    # hand-constructed schemas (parsed once per call in that case).
    policy = getattr(schema, "exposure", None) or ExposurePolicy.from_config(
        app
    )

    # Bucket methods by kind so we can run queries concurrently and mutations serially.
    query_tasks: list[tuple[str, Awaitable[Any]]] = []
    mutation_specs: list[tuple[str, FieldSelection]] = []
    for method_key, method_sel in service_sel.sub_fields.items():
        # specs/023: resolve the method by its original name; the response
        # key (dict key, alias when present) is preserved for the caller.
        method_name = method_sel.name or method_key
        meta = methods.get(method_name)
        if meta is None:
            raise _ComposeExecutionError(
                f"Method '{service_cls.__name__}.{method_name}' not found.",
                service_method=f"{service_cls.__name__}.{method_name}",
            )
        if policy.is_excluded(service_cls, method_name):
            raise _ComposeExecutionError(
                f"Method '{service_cls.__name__}.{method_name}' is excluded by app config.",
                service_method=f"{service_cls.__name__}.{method_name}",
                code="METHOD_EXCLUDED",
            )
        kind = meta.get("kind", "query")
        if kind == "mutation" and not app.enable_mutation:
            raise _ComposeExecutionError(
                f"Method '{service_cls.__name__}.{method_name}' is a mutation, "
                f"but app '{app.name}' has enable_mutation=False.",
                service_method=f"{service_cls.__name__}.{method_name}",
            )
        if kind == "mutation":
            mutation_specs.append((method_key, method_sel))
        else:
            query_tasks.append(
                (method_key, _invoke_and_project(
                    app=app,
                    schema=schema,
                    service_cls=service_cls,
                    method_name=method_name,
                    method_sel=method_sel,
                    context=context,
                ))
            )

    results: dict[str, Any] = {}
    errors: list[dict[str, Any]] = []

    # Queries: concurrent. (specs/023 US2: aliased queries fan out — each
    # alias invocation is an independent call; no method-level dedup. A
    # failing invocation nulls only its own response key.)
    if query_tasks:
        awaitables = [a for _, a in query_tasks]
        values = await asyncio.gather(*awaitables, return_exceptions=True)
        for (key, _sel), value in zip(query_tasks, values, strict=True):
            if isinstance(value, Exception):
                results[key] = None
                message = (
                    str(value)
                    if isinstance(value, _ComposeExecutionError)
                    else f"{type(value).__name__}: {value}"
                )
                extensions: dict[str, Any] = {"code": "QUERY_FAILED"}
                # specs/023 polish: carry the qualified method on per-field
                # errors too (the fail-fast path always has) — MCP consumers
                # locate the failing method without parsing the message.
                if (
                    isinstance(value, _ComposeExecutionError)
                    and value.service_method
                ):
                    extensions["service_method"] = value.service_method
                errors.append({
                    "message": message,
                    "path": [path_key, key],
                    "extensions": extensions,
                })
            elif isinstance(value, BaseException):
                # Cancellation is not a field failure. gather(return_
                # exceptions=True) delivers CancelledError (and
                # KeyboardInterrupt / SystemExit) as VALUES — re-raise so a
                # cancelled request actually stops instead of running its
                # mutations and returning a normal response.
                raise value
            else:
                results[key] = value

    # Mutations: serial in declaration order with per-call three-state
    # feedback (specs/023 US3, FR-005/FR-006): a succeeded call keeps its
    # result, a failed call nulls only its own key with MUTATION_FAILED,
    # and fail-stop skips every later call as SKIPPED_PRIOR_FAILURE —
    # already-executed writes are never erased from the response (D4).
    # The flag may arrive pre-set from a prior service group (FR-006
    # operation-scope fail-stop); queries above already ran unaffected.
    mutation_failed = mutation_aborted
    for method_key, method_sel in mutation_specs:
        if mutation_failed:
            results[method_key] = None
            errors.append({
                "message": (
                    f"Skipped '{method_key}' because a prior mutation failed"
                ),
                "path": [path_key, method_key],
                "extensions": {"code": "SKIPPED_PRIOR_FAILURE"},
            })
            continue
        try:
            results[method_key] = await _invoke_and_project(
                app=app,
                schema=schema,
                service_cls=service_cls,
                method_name=method_sel.name,
                method_sel=method_sel,
                context=context,
            )
        except _ComposeExecutionError as exc:
            results[method_key] = None
            errors.append({
                "message": str(exc),
                "path": [path_key, method_key],
                "extensions": {
                    "code": "MUTATION_FAILED",
                    "service_method": (
                        exc.service_method
                        or f"{service_cls.__name__}.{method_sel.name}"
                    ),
                },
            })
            mutation_failed = True
        except Exception as exc:  # noqa: BLE001 — defensive: keep three-state shape
            results[method_key] = None
            errors.append({
                "message": f"{type(exc).__name__}: {exc}",
                "path": [path_key, method_key],
                "extensions": {
                    "code": "MUTATION_FAILED",
                    "service_method": (
                        f"{service_cls.__name__}.{method_sel.name}"
                    ),
                },
            })
            mutation_failed = True

    return results, errors, mutation_failed


async def _invoke_and_project(
    app: UseCaseAppConfig,
    schema: ComposeSchema,
    service_cls: type[UseCaseService],
    method_name: str,
    method_sel: FieldSelection,
    context: dict[str, Any],
) -> Any:
    """Invoke one method, then project its result via subset.build_subset_model."""
    # ``service_cls.__use_case_methods__[name]["method"]`` is the raw
    # classmethod descriptor captured during BusinessMeta — calling it
    # directly raises ``TypeError: 'classmethod' object is not callable``.
    # ``getattr(service_cls, method_name)`` returns the class-bound method
    # whose ``cls`` is already supplied, so the kwargs we build (which omit
    # ``cls``) match the signature exactly.
    method = getattr(service_cls, method_name)

    kwargs = _build_kwargs(
        method=method,
        graphql_args=method_sel.arguments,
        context=context,
        qualname=f"{service_cls.__name__}.{method_name}",
    )

    try:
        result = await method(**kwargs)
    except Exception as exc:  # noqa: BLE001 — surface as graphql error
        raise _ComposeExecutionError(
            f"{service_cls.__name__}.{method_name} raised "
            f"{type(exc).__name__}: {exc}",
            service_method=f"{service_cls.__name__}.{method_name}",
        ) from exc

    return _project_result(
        schema=schema,
        service_name=service_cls.__name__,
        method_name=method_name,
        result=result,
        method_sel=method_sel,
    )


def _build_kwargs(
    method: Callable[..., Any],
    graphql_args: dict[str, Any],
    context: dict[str, Any],
    qualname: str,
) -> dict[str, Any]:
    """Combine GraphQL args + FromContext values into the method's kwargs."""
    unwrapped = inspect.unwrap(method)
    func = unwrap_func(unwrapped)
    sig = inspect.signature(func)
    hints = _safe_hints(func)

    kwargs: dict[str, Any] = {}
    for name, param in sig.parameters.items():
        if name == "cls":
            continue
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        annotation = hints.get(name, param.annotation)
        if annotation is not inspect.Parameter.empty and is_from_context_annotation(annotation):
            # FromContext parameter — source value from context dict.
            if name in context:
                kwargs[name] = context[name]
            elif param.default is not inspect.Parameter.empty:
                # Leave default in place by not setting kwargs[name].
                pass
            else:
                raise _ComposeExecutionError(
                    f"Required FromContext parameter '{name}' on '{qualname}' "
                    f"not found in MCP context. Provide it via context_extractor.",
                    service_method=qualname,
                )
            continue
        # Regular GraphQL argument.
        if name in graphql_args:
            raw_value = graphql_args[name]
            kwargs[name] = _coerce_strict(raw_value, annotation, name, qualname)
        elif param.default is not inspect.Parameter.empty:
            pass  # leave default
        else:
            raise _ComposeExecutionError(
                f"Required argument '{name}' on '{qualname}' was not provided.",
                service_method=qualname,
            )

    # FromContext values also get coerced — extractors can return JSON-native
    # values (e.g. {"user_id": "42"} from a header) that need promotion to the
    # method's declared type.
    for name, value in list(kwargs.items()):
        annotation = hints.get(name, inspect.Parameter.empty)
        if annotation is inspect.Parameter.empty or value is None:
            continue
        if is_from_context_annotation(annotation):
            kwargs[name] = _coerce_strict(value, annotation, name, qualname)
    return kwargs


def _promote_enum_names(value: Any, annotation: Any) -> Any:
    """Promote GraphQL enum wire names to enum members before validation.

    The compose SDL renders enum members by *name* and GraphQL enum
    literals/variables carry names — but Pydantic validates enums by
    *value* (``TypeAdapter(Status).validate_python("HIGH")`` fails when the
    member value is ``"high"``). Walk the annotation shape and swap any wire
    name matching ``Enum.__members__`` for the member instance. Member
    *values* keep flowing through untouched, so both wire conventions work.
    """
    if value is None or annotation is None or annotation is inspect.Parameter.empty:
        return value
    origin = get_origin(annotation)
    if origin is Union or origin is types.UnionType:
        args = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(args) == 1:  # Optional[X] — recurse into X
            return _promote_enum_names(value, args[0])
        return value  # genuine unions: leave to Pydantic
    if origin is list and isinstance(value, list):
        args = get_args(annotation)
        if args:
            return [_promote_enum_names(item, args[0]) for item in value]
        return value
    if not isinstance(annotation, type):
        return value
    if issubclass(annotation, enum.Enum):
        if isinstance(value, str) and value in annotation.__members__:
            return annotation[value]
        return value
    if issubclass(annotation, BaseModel) and isinstance(value, dict):
        # INPUT_OBJECT literals arrive as dicts; enum fields follow the same
        # name wire convention, so recurse along the model's field hints.
        return {
            key: (
                _promote_enum_names(item, field.annotation)
                if (field := annotation.model_fields.get(key)) is not None
                else item
            )
            for key, item in value.items()
        }
    return value


def _enum_wire_hint(annotation: Any) -> str:
    """Hint appended to coercion errors for enum-bearing annotations.

    Pydantic's message names the member *value*, which never appears in the
    SDL — list the member names so an agent can self-correct.
    """
    leaf = annotation
    for _ in range(8):  # peel Optional/list wrappers; 8 is plenty
        origin = get_origin(leaf)
        if origin is Union or origin is types.UnionType or origin is list:
            args = [arg for arg in get_args(leaf) if arg is not type(None)]
            if not args:
                break
            leaf = args[0]
        else:
            break
    if isinstance(leaf, type) and issubclass(leaf, enum.Enum):
        return (
            f" {leaf.__name__} accepts member names on the GraphQL side "
            f"(one of: {', '.join(leaf.__members__)}) or member values."
        )
    return ""


def _coerce_strict(
    value: Any, annotation: Any, arg_name: str, qualname: str
) -> Any:
    """Defensive type coercion via Pydantic TypeAdapter.

    ``QueryParser`` already converts graphql value nodes to native Python
    values (IntValueNode→int, etc.), but three gaps remain:
    - Custom scalars declared as Python types (``datetime``, ``UUID``, ``Decimal``)
      come through as strings from the GraphQL side and need promotion.
    - Pydantic ``BaseModel`` parameters: GraphQL object literals become dicts
      and need to be rebuilt as model instances.
    - Enum wire names: the SDL publishes member *names* but Pydantic validates
      by *value* — ``_promote_enum_names`` bridges the two when name ≠ value.

    The coercion is best-effort: on failure we surface a graphql ``errors``
    entry naming the offending argument, rather than letting the method
    receive a mistyped value and crash deeper in the stack.

    Mirrors pydantic-resolve's ``_coerce_strict``.
    """
    if value is None:
        return None
    if annotation is inspect.Parameter.empty or annotation is None:
        return value
    try:
        promoted = _promote_enum_names(value, annotation)
        return TypeAdapter(annotation).validate_python(promoted)
    except Exception as exc:  # noqa: BLE001 — re-surface as graphql error
        raise _ComposeExecutionError(
            f"Failed to coerce argument '{arg_name}' on '{qualname}' "
            f"to {annotation!r}: {exc}.{_enum_wire_hint(annotation)}",
            service_method=qualname,
        ) from exc


def _safe_hints(func: Any) -> dict[str, Any]:
    """Best-effort type-hint resolution; tolerates forward-ref failures."""
    from typing import get_type_hints

    try:
        return get_type_hints(func, include_extras=True)
    except Exception:  # noqa: BLE001
        return dict(getattr(func, "__annotations__", {}) or {})


def _project_result(
    schema: ComposeSchema,
    service_name: str,
    method_name: str,
    result: Any,
    method_sel: FieldSelection,
) -> Any:
    """Project ``result`` to only the requested fields via subset.build_subset_model.

    Derives the leaf Pydantic model class from the live result (rather than
    from the schema registry) — simpler and avoids the registry needing to
    carry Python types alongside the GraphQL view.
    """
    if result is None:
        return None
    if not method_sel.sub_fields:
        # Scalar return (no sub-fields requested); nothing to project.
        return result

    leaf_model = _leaf_model_from_result(result)
    if leaf_model is None:
        return result

    subset_model = build_subset_model(leaf_model, method_sel)
    try:
        if isinstance(result, list):
            return [
                TypeAdapter(subset_model).validate_python(item)
                for item in result
            ]
        return TypeAdapter(subset_model).validate_python(result)
    except Exception:  # noqa: BLE001 — projection failure: return raw, don't crash
        return result


def _leaf_model_from_result(result: Any) -> type[BaseModel] | None:
    """Derive the leaf BaseModel class from a live result.

    Handles single instance, list of instances, and Optional. Returns None
    for non-BaseModel results (scalars, dicts).
    """
    if isinstance(result, BaseModel):
        return type(result)
    if isinstance(result, list) and result:
        first = result[0]
        if isinstance(first, BaseModel):
            return type(first)
    return None


def _find_nested_alias(
    selections: dict[str, FieldSelection],
) -> tuple[str, str] | None:
    """Find an alias BELOW method level (specs/023 FR-009: unsupported).

    Method-level aliases (``a: method(args)``) are supported on @query
    methods; any alias one level deeper — DTO field renames inside a
    method's selection — is out of scope and must be rejected loudly
    instead of silently mis-projecting. Delegates the per-method walk to
    ``query_parser.find_nested_alias`` (the shared FR-009 helper) and
    prefixes the service/method response keys. Returns
    ``(dotted_path, field_name)`` or None.
    """
    for service_key, service_sel in selections.items():
        for method_key, method_sel in service_sel.sub_fields.items():
            found = find_nested_alias(method_sel)
            if found is not None:
                dotted, field_name = found
                return f"{service_key}.{method_key}.{dotted}", field_name
    return None


def _error_response(
    message: str,
    service_method: str | None = None,
    code: str | None = None,
) -> dict[str, Any]:
    error: dict[str, Any] = {"message": message}
    extensions: dict[str, Any] = {}
    if service_method is not None:
        extensions["service_method"] = service_method
    if code is not None:
        extensions["code"] = code
    if extensions:
        error["extensions"] = extensions
    return {"data": None, "errors": [error]}


# ---------------------------------------------------------------------------
# compose_introspect — GraphiQL-compatible introspection handler
# ---------------------------------------------------------------------------


def compose_introspect(
    schema: ComposeSchema,
    query: str | None = None,
) -> dict[str, Any]:
    """Handle a GraphQL introspection query against ``schema``.

    Unlike ``execute_compose_query`` (which **rejects** introspection in
    Layer 3 to keep MCP responses compact), this function **services**
    introspection queries. It's intended for HTTP endpoints that want to
    host GraphiQL — GraphiQL opens by sending the canonical ``__schema``
    query, and needs the full introspection payload back.

    Dispatch reads the document's root fields from the AST (port of
    pydantic-resolve #334; previously substring matching). Root-level
    fragment spreads are expanded; root-field aliases are honored as
    response keys:

    - ``__schema`` (or ``query is None``) → full introspection payload
    - ``__type(name: "X")`` → single-type lookup
    - ``__typename`` → literal ``"Query"``

    Field-level selection inside ``__schema { ... }`` is **not** honored —
    GraphiQL only ever sends the canonical full introspection query, so the
    entire schema is returned. A document with no root introspection field
    (including unparseable queries) yields ``data: {}``.

    Returns:
        Standard graphql response envelope ``{"data": {...}, "errors": None}``.
    """
    if query is None:
        # GraphiQL sometimes opens with a bare GET (no query).
        return {
            "data": {"__schema": schema.render_introspection()},
            "errors": None,
        }

    data: dict[str, Any] = {}
    for root in parse_root_fields(query) or []:
        if root.name == "__schema":
            data[root.response_key] = schema.render_introspection()
        elif root.name == "__type":
            type_name = root.arguments.get("name")
            if isinstance(type_name, str):
                data[root.response_key] = _render_type_by_name(schema, type_name)
            else:
                # Malformed __type() call (missing/non-literal name) — null,
                # not a crash. Mirrors graphql's null-on-missing semantics.
                data[root.response_key] = None
        elif root.name == "__typename":
            data[root.response_key] = "Query"

    return {"data": data, "errors": None}


def _render_type_by_name(schema: ComposeSchema, name: str) -> dict[str, Any] | None:
    """Look up one TypeInfo by name and render it as a graphql ``__Type`` payload."""
    info = schema.registry.get(name)
    if info is None:
        return None
    # Reuse the introspection renderer by filtering the registry down to one
    # type. Cheaper than a parallel renderer and keeps the shape consistent.
    from nexusx.use_case.compose_schema import _type_info_to_introspection

    return _type_info_to_introspection(info)
