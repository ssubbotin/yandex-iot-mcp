"""What every tool module shares: the MCP server object, errors, annotations."""

from __future__ import annotations

import re

from mcp.types import ToolAnnotations

try:  # mcp >= 2: FastMCP was renamed to MCPServer
    from mcp.server.mcpserver import Context, MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import Context
    from mcp.server.fastmcp import FastMCP as MCPServer
    from mcp.server.fastmcp.exceptions import ToolError

__all__ = [
    "DESTRUCTIVE",
    "MUTATING",
    "READ_ONLY",
    "Context",
    "YandexIotError",
    "check_id",
    "mcp",
]

_ID_RE = re.compile(r"[A-Za-z0-9._-]+")

READ_ONLY = ToolAnnotations(readOnlyHint=True)
MUTATING = ToolAnnotations(destructiveHint=False, idempotentHint=True)
DESTRUCTIVE = ToolAnnotations(destructiveHint=True, idempotentHint=False)

mcp = MCPServer("yandex-iot")


class YandexIotError(ToolError, RuntimeError):
    """Raised when the Yandex IoT API reports an error.

    A ToolError, so the message reaches the client: mcp 2.x hides the text
    of any other exception raised by a tool.
    """


def check_id(kind: str, value: str) -> str:
    # An ID becomes a URL path segment, so "." and ".." are not IDs.
    if not _ID_RE.fullmatch(value) or not value.strip("."):
        raise YandexIotError(f"invalid {kind}: {value!r}")
    return value
