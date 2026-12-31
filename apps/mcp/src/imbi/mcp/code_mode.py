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

import difflib
import hashlib
import json
import logging
import re
import time
import typing

import pydantic_core
import pydantic_monty
from fastmcp import dependencies as fastmcp_dependencies
from fastmcp import exceptions
from fastmcp import tools as fastmcp_tools
from fastmcp.experimental.transforms import code_mode as fastmcp_code_mode
from fastmcp.server import context as fastmcp_context
from fastmcp.server import dependencies
from fastmcp.server import middleware as fastmcp_middleware
from fastmcp.server.transforms.search import base as search_base

from imbi.common import cache
from imbi.common import mcp as common_mcp
from imbi.mcp import search as tool_search
from mcp import types as mcp_types

LOGGER = logging.getLogger(__name__)

_CURRENT_CONTEXT = fastmcp_dependencies.CurrentContext()

if typing.TYPE_CHECKING:
    from collections import abc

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
MAX_RESULT_BYTES = 50_000

#: Run before the caller's code, so `asyncio` and `json` work as the
#: tool descriptions say. Syntax error line numbers are shifted back
#: by its length.
_PRELUDE = 'import asyncio\nimport json\n'
_PRELUDE_LINES = _PRELUDE.count('\n')

#: FastMCP logs the error of a tool call at this level. An error in the
#: agent's code is not a failure of imbi-mcp, and the `Code failed` line
#: already records it.
_AGENT_ERROR = logging.DEBUG

DISCOVERY_TOOLS = frozenset({'tags', 'search', 'get_schema'})

#: Marks a tool that changes data in `search` and `get_schema`, so an
#: agent picks `exec_write` before `exec_read` refuses the call.
_WRITE_MARK = ' (changes data, exec_write only)'
_WRITE_NOTE = f'call it from `{WRITE_TOOL}`; `{READ_TOOL}` refuses it.'

NO_RESULT = (
    'The code ran and returned nothing. End it with `return <value>` to '
    'get a result.'
)

_HOW_TO = (
    'Find tools with `search` and read their parameters with '
    '`get_schema(tools=[name, ...])` first. `search`, `get_schema`, '
    'and `tags` are tools of this server, so call them directly, not '
    'with `call_tool`. In the code, `await call_tool(name, params)` '
    'calls one tool and returns its parsed JSON result. Pass the fields '
    'of a request body as top-level params, not inside a `body` key. '
    'Run independent calls together with `asyncio.gather`, which takes '
    'the calls as positional arguments only: it has no '
    '`return_exceptions`, so catch the error of a call that may fail '
    'in an `async def` around it. `asyncio` and `json` are already '
    'imported. A `project_id` is the id of a project, not its slug: to '
    'find a project by slug, list projects with '
    "`filter='slug:eq:<slug>'` and `include_archived=True`. End with "
    '`return` and return only what you need: filter '
    'and count in the code rather than returning whole lists. A result '
    f'over {MAX_RESULT_BYTES // 1000} KB is refused. At most '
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


def summary(description: str | None) -> str:
    """Return the first paragraph of a tool description on one line."""
    if not description:
        return ''
    first = re.split(r'\n\s*\n', description.strip(), maxsplit=1)[0]
    return ' '.join(first.split())


def _summarized(
    get_catalog: fastmcp_code_mode.GetToolCatalog,
) -> fastmcp_code_mode.GetToolCatalog:
    """Wrap a catalog so each tool's description is its summary.

    `search` and `tags` list many tools at once, where the full
    descriptions cost more than they help; `get_schema` keeps them.
    """

    async def catalog(
        ctx: fastmcp_context.Context,
    ) -> abc.Sequence[fastmcp_tools.Tool]:
        return [
            tool.model_copy(update={'description': summary(tool.description)})
            for tool in await get_catalog(ctx)
        ]

    return catalog


def _result_schema(tool: fastmcp_tools.Tool) -> dict[str, object] | None:
    """Return the schema of a list or scalar result, else `None`.

    FastMCP describes such a result as `{'result': ...}`, but `call_tool`
    unwraps it (see `_unwrapped`), so what agents read must describe the
    value inside. Definitions FastMCP left on the wrapper go with it.
    """
    schema = tool.output_schema or {}
    if not schema.get('x-fastmcp-wrap-result'):
        return None
    properties = typing.cast(
        'dict[str, object]', schema.get('properties') or {}
    )
    result = typing.cast('dict[str, object]', properties.get('result') or {})
    shared = typing.cast('dict[str, object]', schema.get('$defs') or {})
    if not shared:
        return result
    own = typing.cast('dict[str, object]', result.get('$defs') or {})
    return {**result, '$defs': {**shared, **own}}


def _described(schema: dict[str, object]) -> str:
    """Name the type of a result schema, as `A list of objects`."""
    branches = schema.get('anyOf') or schema.get('oneOf')
    if isinstance(branches, list):
        names = {
            _described(branch)
            for branch in typing.cast('list[dict[str, object]]', branches)
            if branch.get('type') != 'null'
        }
        return names.pop() if len(names) == 1 else 'A value'
    kind = schema.get('type')
    if isinstance(kind, list):
        kinds = [k for k in typing.cast('list[object]', kind) if k != 'null']
        kind = kinds[0] if len(kinds) == 1 else None
    if kind == 'array':
        items = typing.cast('dict[str, object]', schema.get('items') or {})
        if '$ref' in items:
            return 'A list of objects'
        return f'A list of {items["type"]}s' if 'type' in items else 'A list'
    return f'A {kind}' if isinstance(kind, str) else 'A value'


def _without_result_schema(tool: fastmcp_tools.Tool) -> fastmcp_tools.Tool:
    """Return the tool without a result schema FastMCP would mislabel.

    FastMCP renders a list result as a field named `value`, which agents
    read as a key to index.
    """
    if _result_schema(tool) is None:
        return tool
    return tool.model_copy(update={'output_schema': None})


def _properties(tool: fastmcp_tools.Tool) -> dict[str, object] | None:
    properties: object = (tool.parameters or {}).get('properties')
    if not isinstance(properties, dict):
        return None
    return typing.cast('dict[str, object]', properties)


def _parameter_details(tool: fastmcp_tools.Tool) -> list[str]:
    lines: list[str] = []
    for name, field in (_properties(tool) or {}).items():
        if isinstance(field, dict):
            field = typing.cast('dict[str, object]', field)
            description = ' '.join(str(field.get('description') or '').split())
            if description:
                lines.append(f'- `{name}`: {description}')
    return ['**Parameter details**', *lines] if lines else []


def _marked(tool: fastmcp_tools.Tool) -> str:
    return tool.name if _is_read_only(tool) else tool.name + _WRITE_MARK


def _render_detailed(tools: abc.Sequence[fastmcp_tools.Tool]) -> str:
    blocks: list[str] = []
    for tool in tools:
        block = search_base.serialize_tools_for_output_markdown(
            [_without_result_schema(tool)]
        )
        if (result := _result_schema(tool)) is not None:
            block += (
                f'\n\n**Returns**\n{_described(result)}, returned as is '
                '(not inside an object).'
            )
        if details := _parameter_details(tool):
            block = '\n\n'.join([block, '\n'.join(details)])
        if not _is_read_only(tool):
            block += f'\n\n**Changes data**: {_WRITE_NOTE}'
        blocks.append(block)
    return '\n\n'.join(blocks)


def _rendered(
    tools: abc.Sequence[fastmcp_tools.Tool],
    detail: fastmcp_code_mode.ToolDetailLevel,
) -> str:
    """Render tools as FastMCP does, describing a result `call_tool`
    unwraps as the value inside."""
    if detail == 'full':
        return json.dumps(
            search_base.serialize_tools_for_output_json(
                [
                    tool
                    if (result := _result_schema(tool)) is None
                    else tool.model_copy(update={'output_schema': result})
                    for tool in tools
                ]
            ),
            indent=2,
        )
    if not tools:
        return 'No tools matched the query.'
    if detail == 'brief':
        return '\n'.join(
            f'- {_marked(tool)}: {summary(tool.description)}' for tool in tools
        )
    return _render_detailed(tools)


def _search(
    get_catalog: fastmcp_code_mode.GetToolCatalog,
) -> fastmcp_tools.Tool:
    """FastMCP's `search`, rendered by `_rendered`."""

    async def search(
        query: typing.Annotated[str, 'Search query to find available tools'],
        tags: typing.Annotated[
            list[str] | None,
            'Filter to tools with any of these tags before searching',
        ] = None,
        detail: typing.Annotated[
            fastmcp_code_mode.ToolDetailLevel,
            "'brief' for names and descriptions, 'detailed' for parameter "
            "schemas as markdown, 'full' for complete JSON schemas",
        ] = 'brief',
        limit: typing.Annotated[
            int | None, 'Maximum number of results to return'
        ] = SEARCH_LIMIT,
        ctx: fastmcp_context.Context = _CURRENT_CONTEXT,
    ) -> str:
        """Search for available tools by query.

        Returns matching tools ranked by relevance.
        """
        catalog = await get_catalog(ctx)
        tools: abc.Sequence[fastmcp_tools.Tool] = catalog
        if tags:
            wanted = set(tags) - {'untagged'}
            untagged = 'untagged' in tags
            tools = [
                tool
                for tool in catalog
                if (tool.tags & wanted) or (untagged and not tool.tags)
            ]
        results = await _logged_search(tools, query)
        if limit is not None:
            results = results[: max(limit, 0)]
        rendered = _rendered(results, detail)
        if len(results) < len(catalog) and detail != 'full':
            rendered = f'{len(results)} of {len(catalog)} tools:\n\n{rendered}'
        return rendered

    return fastmcp_tools.Tool.from_function(fn=search, name='search')


def _get_schema(
    get_catalog: fastmcp_code_mode.GetToolCatalog,
) -> fastmcp_tools.Tool:
    """`get_schema`, with each parameter's description at `detailed`.

    FastMCP's `detailed` level leaves parameter descriptions to `full`,
    which returns raw JSON Schema; the descriptions are where the API
    documents value grammars such as the project `filter`.
    """

    async def get_schema(
        tools: typing.Annotated[
            list[str], 'List of tool names to get schemas for'
        ],
        detail: typing.Annotated[
            fastmcp_code_mode.ToolDetailLevel,
            "'brief' for names and summaries, 'detailed' for "
            'parameters with their descriptions as markdown, '
            "'full' for complete JSON schemas",
        ] = 'detailed',
        ctx: fastmcp_context.Context = _CURRENT_CONTEXT,
    ) -> str:
        """Get parameter schemas for specific tools.

        Use after searching to get the detail needed to call a tool.
        """
        by_name = {tool.name: tool for tool in await get_catalog(ctx)}
        matched = [by_name[name] for name in tools if name in by_name]
        missing = [name for name in tools if name not in by_name]
        if missing and not matched:
            return f'Tools not found: {", ".join(missing)}'
        rendered = _rendered(matched, detail)
        if detail == 'full':
            if not missing:
                return rendered
            data = json.loads(rendered)
            data.append({'not_found': missing})
            return json.dumps(data, indent=2)
        if missing:
            rendered += f'\n\nTools not found: {", ".join(missing)}'
        return rendered

    return fastmcp_tools.Tool.from_function(fn=get_schema, name='get_schema')


def _bounded(result: object) -> object:
    """Return the result of a run, or refuse one too big for a context."""
    if result is None:
        return NO_RESULT
    size = len(pydantic_core.to_json(result, fallback=str))
    if size > MAX_RESULT_BYTES:
        raise exceptions.ToolError(
            'The code ran to the end, so any changes it made stand, but '
            f'its result is {size:,} bytes, over the '
            f'{MAX_RESULT_BYTES:,}-byte limit. Return only what you need: '
            'filter, count, or pick fields in the code.',
            log_level=_AGENT_ERROR,
        )
    return result


def _syntax_error(code: str, error: pydantic_monty.MontySyntaxError) -> str:
    message = error.display('type-msg')
    frames = error.traceback()
    if not frames:
        return message
    line = frames[-1].line - _PRELUDE_LINES
    source = code.splitlines()
    text = source[line - 1].strip() if 0 < line <= len(source) else ''
    location = f'line {line}, column {frames[-1].column}'
    return f'{message} (at {location}: {text})' if text else message


def _unknown_parameters(tool: fastmcp_tools.Tool, params: object) -> list[str]:
    properties = _properties(tool)
    extra: object = (tool.parameters or {}).get('additionalProperties', False)
    if (
        not isinstance(params, dict)
        or properties is None
        or extra is not False
    ):
        return []
    names = typing.cast('dict[str, object]', params)
    return sorted(name for name in names if name not in properties)


def _unknown_parameters_error(
    tool: fastmcp_tools.Tool, unknown: list[str]
) -> str:
    return (
        f'unknown parameter(s): {", ".join(unknown)}\nValid parameters '
        f'for {tool.name} (* = required): {_parameter_list(tool)}'
    )


def _unknown_tool_error(
    name: str, catalog: abc.Sequence[fastmcp_tools.Tool]
) -> str:
    if name in DISCOVERY_TOOLS:
        return (
            f'Unknown tool: {name} is a tool of this server, not one for '
            'call_tool. Call it directly.'
        )
    close = difflib.get_close_matches(
        name, [tool.name for tool in catalog], n=3, cutoff=0.6
    )
    if close:
        return f'Unknown tool: {name}. Did you mean {", ".join(close)}?'
    return f'Unknown tool: {name}. Find tools with `search`.'


def _unwrapped(tool: fastmcp_tools.Tool | None, result: object) -> object:
    """Return a list or scalar result as the API sent it.

    FastMCP wraps a result whose schema is not an object as
    `{'result': ...}`, so without this `(await call_tool(...))[0]` on
    a list operation fails with `KeyError: 0`.
    """
    if tool is None or _result_schema(tool) is None:
        return result
    if not isinstance(result, dict):
        return result
    wrapped = typing.cast('dict[str, object]', result)
    return wrapped['result'] if wrapped.keys() == {'result'} else wrapped


def _parameter_list(tool: fastmcp_tools.Tool) -> str:
    required: object = (tool.parameters or {}).get('required')
    needed = (
        set(typing.cast('list[str]', required))
        if isinstance(required, list)
        else set[str]()
    )
    return ', '.join(
        name + ('*' if name in needed else '')
        for name in _properties(tool) or {}
    )


class _Sandbox(fastmcp_code_mode.MontySandboxProvider):
    """Monty, with `asyncio` and `json` imported and agent-readable results.

    Checks each `call_tool`'s parameters against the tool's schema, so a
    misspelled filter fails instead of being dropped, and bounds what a
    run returns.
    """

    def __init__(self, get_catalog: fastmcp_code_mode.GetToolCatalog) -> None:
        super().__init__()
        self._get_catalog = get_catalog

    def _checked(
        self, call_tool: abc.Callable[..., typing.Any], calls: list[str]
    ) -> abc.Callable[..., abc.Awaitable[typing.Any]]:
        async def checked(tool_name: str, params: typing.Any) -> typing.Any:
            calls.append(tool_name)
            started = time.monotonic()
            try:
                result = await call(tool_name, params)
            except Exception as error:
                LOGGER.info(
                    'call_tool %r failed in %d ms: %s',
                    tool_name,
                    _elapsed_ms(started),
                    _first_line(error),
                )
                raise
            LOGGER.info(
                'call_tool %r ok in %d ms', tool_name, _elapsed_ms(started)
            )
            return result

        async def call(tool_name: str, params: typing.Any) -> typing.Any:
            catalog = await self._get_catalog(dependencies.get_context())
            tool = next((t for t in catalog if t.name == tool_name), None)
            if tool is None:
                raise exceptions.ToolError(
                    _unknown_tool_error(tool_name, catalog)
                )
            if unknown := _unknown_parameters(tool, params):
                raise exceptions.ToolError(
                    f'call_tool({tool_name!r}) failed: '
                    + _unknown_parameters_error(tool, unknown)
                )
            result = await call_tool(tool_name, params)
            return _unwrapped(tool, result)

        return checked

    async def run(
        self,
        code: str,
        *,
        inputs: dict[str, typing.Any] | None = None,
        external_functions: dict[str, abc.Callable[..., typing.Any]]
        | None = None,
    ) -> typing.Any:
        functions = dict(external_functions or {})
        calls: list[str] = []
        if 'call_tool' in functions:
            functions['call_tool'] = self._checked(
                functions['call_tool'], calls
            )
        started = time.monotonic()
        try:
            result = _bounded(
                await super().run(
                    _PRELUDE + code,
                    inputs=inputs,
                    external_functions=functions,
                )
            )
        except Exception as error:
            LOGGER.info(
                'Code failed in %d ms after %s: %s',
                _elapsed_ms(started),
                _tool_calls(len(calls)),
                _first_line(error),
            )
            if isinstance(error, pydantic_monty.MontySyntaxError):
                raise exceptions.ToolError(
                    _syntax_error(code, error), log_level=_AGENT_ERROR
                ) from error
            if isinstance(error, pydantic_monty.MontyRuntimeError):
                raise exceptions.ToolError(
                    str(error), log_level=_AGENT_ERROR
                ) from error
            raise
        LOGGER.info(
            'Code ran in %d ms with %s',
            _elapsed_ms(started),
            _tool_calls(len(calls)),
        )
        return result


class UnknownParameterMiddleware(fastmcp_middleware.Middleware):
    """Refuse a tool call with a parameter the tool does not define.

    FastMCP's OpenAPI tools drop an unknown parameter with a warning, so
    a misspelled filter lists everything and a body wrapped in `body` is
    sent empty. Code mode checks each `call_tool` the same way.
    """

    async def on_call_tool(
        self,
        context: fastmcp_middleware.MiddlewareContext[
            mcp_types.CallToolRequestParams
        ],
        call_next: fastmcp_middleware.CallNext[
            mcp_types.CallToolRequestParams, typing.Any
        ],
    ) -> typing.Any:
        ctx = context.fastmcp_context
        if ctx is not None:
            tool = await ctx.fastmcp.get_tool(context.message.name)
            arguments = context.message.arguments or {}
            if tool is not None and (
                unknown := _unknown_parameters(tool, arguments)
            ):
                LOGGER.info(
                    'Refused %r: unknown parameter(s): %r',
                    tool.name,
                    unknown,
                )
                raise exceptions.ToolError(
                    _unknown_parameters_error(tool, unknown),
                    log_level=_AGENT_ERROR,
                )
        return await call_next(context)


def _elapsed_ms(started: float) -> int:
    return round((time.monotonic() - started) * 1000)


def _tool_calls(count: int) -> str:
    return f'{count} tool call' if count == 1 else f'{count} tool calls'


def _first_line(error: BaseException) -> str:
    text = f'{type(error).__name__}: {error}'.strip().splitlines()[0]
    return text[:300]


async def _logged_search(
    tools: abc.Sequence[fastmcp_tools.Tool], query: str
) -> abc.Sequence[fastmcp_tools.Tool]:
    found = await tool_search.search(tools, query)
    LOGGER.info('search %r found %d tools', query, len(found))
    return found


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
        sandbox = _Sandbox(lambda ctx: self.get_tool_catalog(ctx))
        tags = fastmcp_code_mode.GetTags()
        super().__init__(
            sandbox_provider=sandbox,
            discovery_tools=[
                lambda get_catalog: tags(_summarized(get_catalog)),
                lambda get_catalog: _search(_summarized(get_catalog)),
                _get_schema,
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
