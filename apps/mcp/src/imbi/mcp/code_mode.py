"""Code mode: a few tools instead of one tool per API operation.

The API has hundreds of operations, and their tool definitions do not fit
in an agent's context. In code mode, ``tools/list`` has only:

* ``tags``, ``search``, and ``get_schema`` to find operations and read
  their parameters, and
* ``exec_read`` and ``exec_write`` to run Python that calls them with
  ``await call_tool(name, params)`` in a Monty sandbox.

``exec_read`` calls only the read-only operations, so a client can allow
it without asking. Each call inside the code runs as a normal tool call
of the caller, with the same middleware and permissions.

A client that needs one tool per operation (the harness relay maps tools
by name) asks for the tools mode with ``?mode=tools`` or the
``X-Imbi-MCP-Mode: tools`` header.
"""

from __future__ import annotations

import hashlib
import time
import typing

from fastmcp import exceptions
from fastmcp import tools as fastmcp_tools
from fastmcp.experimental.transforms import code_mode as fastmcp_code_mode
from fastmcp.server import dependencies

from imbi.common import cache
from imbi.common import mcp as common_mcp
from mcp import types as mcp_types

if typing.TYPE_CHECKING:
    from collections import abc

    from fastmcp.server import context as fastmcp_context
    from fastmcp.server import transforms
    from fastmcp.utilities import versions

type Mode = typing.Literal['code', 'tools']

MODE_HEADER = 'x-imbi-mcp-mode'
MODE_PARAM = 'mode'
READ_TOOL = 'exec_read'
WRITE_TOOL = 'exec_write'

#: Building a catalog dereferences every schema, which takes about
#: 180 ms. A catalog is kept no longer than the permission profile that
#: filtered it, and not at all when the permission lookup failed.
CATALOG_TTL_SECONDS = 60
CATALOG_MAX_ENTRIES = 1024

MAX_TOOL_CALLS = 50
WALL_CLOCK_SECONDS = 120
SEARCH_LIMIT = 8

_HOW_TO = (
    'Find tools with `search` and read their parameters with '
    '`get_schema` first. In the code, `await call_tool(name, params)` '
    'calls one tool and returns its parsed JSON result. Run independent '
    'calls together with `asyncio.gather`. End with `return` and return '
    'only what you need: filter and count in the code rather than '
    'returning whole lists. At most '
    f'{MAX_TOOL_CALLS} tool calls per run. The code runs in a sandbox '
    'with a subset of Python and of its standard library.'
)

READ_DESCRIPTION = (
    'Run Python that calls read-only Imbi tools and returns the result. '
    f'For a tool that changes data, use `{WRITE_TOOL}`.\n\n{_HOW_TO}'
)

WRITE_DESCRIPTION = (
    'Run Python that calls any Imbi tool, including tools that create, '
    f'change, or delete data. To only read, use `{READ_TOOL}`.\n\n{_HOW_TO}'
)


def requested_mode(default: Mode) -> Mode:
    """Return the mode of the current request.

    The ``mode`` query parameter wins over the header. Without either,
    and under stdio, the server default applies.
    """
    try:
        request = dependencies.get_http_request()
    except RuntimeError:
        return default
    value = (
        (
            request.query_params.get(MODE_PARAM)
            or request.headers.get(MODE_HEADER)
            or ''
        )
        .strip()
        .lower()
    )
    if value == 'tools':
        return 'tools'
    if value == 'code':
        return 'code'
    return default


def _is_read_only(tool: fastmcp_tools.Tool) -> bool:
    return bool(tool.annotations and tool.annotations.read_only_hint)


def _annotated(
    tool: fastmcp_tools.Tool, *, read_only: bool
) -> fastmcp_tools.Tool:
    return tool.model_copy(
        update={
            'annotations': mcp_types.ToolAnnotations(
                read_only_hint=read_only, destructive_hint=not read_only
            )
        }
    )


class _ReadOnly(fastmcp_code_mode.CodeMode):
    """``exec_read``: the execute tool of the read-only operations.

    Not installed on the server; :class:`ImbiCodeMode` lists its tool and
    gives it its own catalog.
    """

    def __init__(
        self,
        parent: fastmcp_code_mode.CodeMode,
        sandbox_provider: fastmcp_code_mode.SandboxProvider,
    ) -> None:
        super().__init__(
            sandbox_provider=sandbox_provider,
            discovery_tools=[],
            execute_tool_name=READ_TOOL,
            execute_description=READ_DESCRIPTION,
            max_tool_calls=MAX_TOOL_CALLS,
            wall_clock_timeout_secs=WALL_CLOCK_SECONDS,
        )
        self._parent = parent
        self._tool: fastmcp_tools.Tool | None = None

    def execute_tool(self) -> fastmcp_tools.Tool:
        if self._tool is None:
            self._tool = _annotated(self._get_execute_tool(), read_only=True)
        return self._tool

    async def get_tool_catalog(
        self, ctx: fastmcp_context.Context, *, run_middleware: bool = True
    ) -> abc.Sequence[fastmcp_tools.Tool]:
        return await self._parent.get_tool_catalog(
            ctx, run_middleware=run_middleware
        )

    @staticmethod
    def _find_tool(
        name: str, tools: abc.Sequence[fastmcp_tools.Tool]
    ) -> fastmcp_tools.Tool | None:
        tool = fastmcp_code_mode.CodeMode._find_tool(name, tools)
        if tool is not None and not _is_read_only(tool):
            raise exceptions.ToolError(
                f'{name} changes data, so {READ_TOOL} cannot call it. '
                f'Call it from {WRITE_TOOL}.'
            )
        return tool


class ImbiCodeMode(fastmcp_code_mode.CodeMode):
    """Code mode for imbi-mcp, or the tools mode when a request asks."""

    def __init__(self, *, default_mode: Mode = 'code') -> None:
        sandbox = fastmcp_code_mode.MontySandboxProvider()
        super().__init__(
            sandbox_provider=sandbox,
            discovery_tools=[
                fastmcp_code_mode.GetTags(),
                fastmcp_code_mode.Search(default_limit=SEARCH_LIMIT),
                fastmcp_code_mode.GetSchemas(),
            ],
            execute_tool_name=WRITE_TOOL,
            execute_description=WRITE_DESCRIPTION,
            max_tool_calls=MAX_TOOL_CALLS,
            wall_clock_timeout_secs=WALL_CLOCK_SECONDS,
        )
        self.default_mode: Mode = default_mode
        self._reader = _ReadOnly(self, sandbox)
        self._catalogs: cache.LRUCache[
            str, abc.Sequence[fastmcp_tools.Tool]
        ] = cache.LRUCache(CATALOG_MAX_ENTRIES)
        self._building: cache.KeyedLock[str] = cache.KeyedLock()

    def _code_mode(self) -> bool:
        return requested_mode(self.default_mode) == 'code'

    def _make_execute_tool(self) -> fastmcp_tools.Tool:
        return _annotated(super()._make_execute_tool(), read_only=False)

    async def transform_tools(
        self, tools: abc.Sequence[fastmcp_tools.Tool]
    ) -> abc.Sequence[fastmcp_tools.Tool]:
        if not self._code_mode():
            return tools
        return [
            *self._build_discovery_tools(),
            self._reader.execute_tool(),
            self._get_execute_tool(),
        ]

    async def get_tool(
        self,
        name: str,
        call_next: transforms.GetToolNext,
        *,
        version: versions.VersionSpec | None = None,
    ) -> fastmcp_tools.Tool | None:
        if not self._code_mode():
            return await call_next(name, version=version)
        if name == READ_TOOL:
            return self._reader.execute_tool()
        return await super().get_tool(name, call_next, version=version)

    async def get_tool_catalog(
        self, ctx: fastmcp_context.Context, *, run_middleware: bool = True
    ) -> abc.Sequence[fastmcp_tools.Tool]:
        """Return the caller's catalog, cached for each credential."""
        credential = dependencies.get_http_headers(
            include={'authorization'}
        ).get('authorization')
        if not credential:
            return await super().get_tool_catalog(
                ctx, run_middleware=run_middleware
            )
        digest = hashlib.sha256(credential.encode('utf-8')).hexdigest()
        key = f'{run_middleware}:{digest}'
        async with self._building(key):
            if (catalog := self._catalogs.get(key)) is not None:
                return catalog
            with common_mcp.tool_list_deadline() as deadlines:
                catalog = await super().get_tool_catalog(
                    ctx, run_middleware=run_middleware
                )
            if deadlines:
                expires_at = min(
                    [*deadlines, time.monotonic() + CATALOG_TTL_SECONDS]
                )
                self._catalogs.set(key, catalog, expires_at=expires_at)
        return catalog
