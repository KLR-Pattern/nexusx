"""MCP tool annotations — the hint layer of AI mutation safety.

Per the MCP spec, annotations are **untrusted hints**: clients use them for
UI routing and model-side caution (e.g. an agent planning around a
``destructiveHint: true`` tool), never as a security boundary. The contract
layer (server-side gates) is a separate concern.

Rules applied across nexusx MCP servers:

- Discovery/introspection tools are read-only — they cannot change data.
- A tool that executes arbitrary GraphQL (``graphql_query`` /
  ``compose_query``) is only read-only when **no reachable schema exposes a
  Mutation operation**. The ``allow_mutation`` flag gates tool *registration*
  (whether mutation tooling is advertised), not the handler — an execution
  tool pointed at a schema with mutations can still run them, so the
  annotation is computed from schema content, not from the flag.
- Mutation-executing tools carry ``destructiveHint``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mcp.types import ToolAnnotations

__all__ = ["destructive", "read_only"]


# `mcp` rides along with the optional `fastmcp` extra, so it must not be a
# module-level import (`import nexusx` has to work without any extra). The
# class is resolved once and cached — these helpers run per registered tool.
_ToolAnnotations: Any = None


def _tool_annotations() -> Any:
    """Return ``mcp.types.ToolAnnotations``, importing the optional extra lazily.

    Raises:
        ImportError: If the `nexusx[fastmcp]` extra is not installed.
    """
    global _ToolAnnotations
    if _ToolAnnotations is None:
        try:
            from mcp.types import ToolAnnotations
        except ImportError as exc:  # pragma: no cover - exercised without the extra
            raise ImportError(
                "nexusx MCP tool annotations require fastmcp (an optional "
                "dependency of nexusx): pip install 'nexusx[fastmcp]'"
            ) from exc
        _ToolAnnotations = ToolAnnotations
    return _ToolAnnotations


def read_only() -> ToolAnnotations:
    """Annotations for tools that cannot change data."""
    return _tool_annotations()(read_only_hint=True)


def destructive() -> ToolAnnotations:
    """Annotations for tools that may change or destroy data."""
    return _tool_annotations()(read_only_hint=False, destructive_hint=True)
