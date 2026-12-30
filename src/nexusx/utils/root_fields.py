"""Root-level field extraction and field lookup for GraphQL documents.

Shared by the compose introspection detector and the introspection payload
builder. Only the operation's root selection set is inspected; named
fragments and inline fragments spread at the root are expanded (fragment
spreads below the root do not affect introspection routing and are not
expanded here).

Port of pydantic-resolve ``graphql/utils/root_fields.py`` (#334).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from graphql import GraphQLSyntaxError, parse
from graphql.language.ast import (
    DocumentNode,
    FieldNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    InlineFragmentNode,
    OperationDefinitionNode,
    OperationType,
    SelectionSetNode,
)

__all__ = [
    "RootField",
    "parse_root_fields",
    "document_root_fields",
    "document_contains_field",
]


@dataclass(frozen=True)
class RootField:
    """A field selected in the operation's root selection set."""

    name: str
    response_key: str
    arguments: dict[str, Any] = field(default_factory=dict)


def parse_root_fields(query: str) -> list[RootField] | None:
    """Return the operation's root fields, expanding root-level fragments.

    Returns ``None`` when the document has a syntax error or no
    query/mutation operation definition (callers treat that as "not
    introspection" and let the normal query parser report the problem).

    Arguments are literal values. Variable references resolve to ``None``
    because the introspection paths do not accept a variables channel.
    """
    if not query:
        return None
    try:
        document = parse(query)
    except GraphQLSyntaxError:
        return None
    return document_root_fields(document)


def document_root_fields(document: DocumentNode) -> list[RootField] | None:
    """AST-level core of :func:`parse_root_fields` (document already parsed)."""
    operation = _first_operation(document)
    if operation is None:
        return None

    fragments = _fragments(document)
    field_nodes: list[FieldNode] = []
    _collect_root_field_nodes(operation.selection_set, fragments, field_nodes)

    return [
        RootField(
            name=node.name.value,
            response_key=node.alias.value if node.alias else node.name.value,
            arguments=_extract_arguments(node),
        )
        for node in field_nodes
    ]


def document_contains_field(document: DocumentNode, field_name: str) -> bool:
    """True when ``field_name`` is selected anywhere the document executes.

    Walks the operations' selection sets (fragment spreads resolved through
    the document's fragment definitions, unspread fragments ignored);
    matching is by real field name, so string literals, comments, aliases
    and operation names never count.
    """
    fragments = _fragments(document)
    for definition in document.definitions:
        if isinstance(definition, OperationDefinitionNode):
            if _selection_contains_field(
                definition.selection_set, field_name, fragments, frozenset()
            ):
                return True
    return False


def _selection_contains_field(
    selection_set: SelectionSetNode | None,
    field_name: str,
    fragments: dict[str, FragmentDefinitionNode],
    visited: frozenset[str],
) -> bool:
    if selection_set is None:
        return False
    for selection in selection_set.selections:
        if isinstance(selection, FieldNode):
            if selection.name.value == field_name:
                return True
            if _selection_contains_field(
                selection.selection_set, field_name, fragments, visited
            ):
                return True
        elif isinstance(selection, InlineFragmentNode):
            if _selection_contains_field(
                selection.selection_set, field_name, fragments, visited
            ):
                return True
        elif isinstance(selection, FragmentSpreadNode):
            spread_name = selection.name.value
            if spread_name in visited:
                continue
            fragment = fragments.get(spread_name)
            if fragment is not None and _selection_contains_field(
                fragment.selection_set,
                field_name,
                fragments,
                visited | {spread_name},
            ):
                return True
    return False


def _first_operation(document: DocumentNode) -> OperationDefinitionNode | None:
    """Mirror ``QueryParser._extract_operation`` (first query/mutation)."""
    for definition in document.definitions:
        if isinstance(definition, OperationDefinitionNode):
            if definition.operation in (OperationType.QUERY, OperationType.MUTATION):
                return definition
    return None


def _fragments(document: DocumentNode) -> dict[str, FragmentDefinitionNode]:
    fragments: dict[str, FragmentDefinitionNode] = {}
    for definition in document.definitions:
        if isinstance(definition, FragmentDefinitionNode):
            fragments[definition.name.value] = definition
    return fragments


def _collect_root_field_nodes(
    selection_set: SelectionSetNode | None,
    fragments: dict[str, FragmentDefinitionNode],
    out: list[FieldNode],
    visited: frozenset[str] = frozenset(),
) -> None:
    if selection_set is None:
        return
    for selection in selection_set.selections:
        if isinstance(selection, FieldNode):
            out.append(selection)
        elif isinstance(selection, FragmentSpreadNode):
            fragment_name = selection.name.value
            if fragment_name in visited:
                continue
            fragment = fragments.get(fragment_name)
            if fragment is None:
                continue
            _collect_root_field_nodes(
                fragment.selection_set, fragments, out, visited | {fragment_name}
            )
        elif isinstance(selection, InlineFragmentNode):
            _collect_root_field_nodes(selection.selection_set, fragments, out, visited)


def _extract_arguments(field_node: FieldNode) -> dict[str, Any]:
    arguments: dict[str, Any] = {}
    for arg in field_node.arguments or ():
        arguments[arg.name.value] = _argument_value(arg.value)
    return arguments


def _argument_value(value_node: Any) -> Any:
    kind = getattr(value_node, "kind", "")
    if kind == "int_value":
        return int(value_node.value)
    if kind == "float_value":
        return float(value_node.value)
    if kind == "string_value":
        return value_node.value
    if kind == "boolean_value":
        return value_node.value
    if kind == "enum_value":
        return value_node.value
    if kind == "null_value":
        return None
    if kind == "variable":
        return None
    if kind == "object_value" and hasattr(value_node, "fields"):
        return {
            f.name.value: _argument_value(f.value) for f in value_node.fields
        }
    if hasattr(value_node, "values"):
        return [_argument_value(v) for v in value_node.values]
    if hasattr(value_node, "value"):
        return value_node.value
    return None
