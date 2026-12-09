"""The safeguards of text and MCP tool calls from outside Imbi (plan
P7 and section 6.7), shared by the Imbi relay and the plugin relay.

Each relayed call has a time limit and ends when the task stops. A
result of the Imbi relay also has a size limit and goes to the model
inside ``<untrusted>`` tags (:func:`reply`).
"""

import asyncio
import collections
import hashlib
import json
import re
import time
import typing

import httpx2
from mcp import types
from mcp.shared import exceptions as mcp_exceptions

if typing.TYPE_CHECKING:
    from collections import abc

CALL_TIMEOUT = 120.0
#: The most result text, in characters, that the model gets from the
#: Imbi relay.
RESULT_LIMIT = 256 * 1024
#: The CLI's limit on an MCP tool name.
TOOL_NAME = re.compile(r'[A-Za-z0-9_-]{1,64}')
#: A character that the CLI changes to ``_`` in an MCP server name.
NOT_NAME = re.compile(r'[^A-Za-z0-9_-]')
#: The errors of an MCP client session whose server is not reached or
#: dropped the session.
ERRORS = (httpx2.HTTPError, OSError, ExceptionGroup, mcp_exceptions.MCPError)
_UNTRUSTED_TAG = re.compile(r'<\s*/?\s*untrusted', re.IGNORECASE)

type Body = dict[str, typing.Any]


class Stopped(Exception):
    """The task stopped during the call."""


def escape(text: str) -> str:
    """``text`` with each untrusted tag, in any case and spacing,
    escaped, so it can neither close an untrusted block nor open a
    nested one."""
    return _UNTRUSTED_TAG.sub(lambda match: '&lt;' + match.group(0)[1:], text)


def untrusted(text: str, source: str) -> str:
    """Wrap text from outside Imbi's people in an untrusted block
    (plan section 6.7), with :func:`escape`."""
    return f'<untrusted source="{source}">\n{escape(text)}\n</untrusted>'


def digest(arguments: typing.Any) -> str:
    canonical = json.dumps(arguments, sort_keys=True, separators=(',', ':'))
    return 'sha256:' + hashlib.sha256(canonical.encode()).hexdigest()


def reason(error: BaseException) -> str:
    """A safe reason: an outbound check's code, or the error type. An
    error group (from the MCP client's task group) gives its first
    error."""
    inner: tuple[BaseException, ...] = getattr(error, 'exceptions', ())
    if inner:
        return reason(inner[0])
    code: object = getattr(error, 'reason', None)
    return code if isinstance(code, str) else type(error).__name__


def text(result: types.CallToolResult | None) -> str:
    if result is None:
        return ''
    parts: list[str] = []
    for block in result.content:
        if isinstance(block, types.TextContent):
            parts.append(block.text)
        else:
            parts.append(
                json.dumps(block.model_dump(mode='json', by_alias=True))
            )
    if not parts and result.structured_content is not None:
        parts.append(json.dumps(result.structured_content))
    return '\n'.join(parts)


def reply(value: str, source: str, *, ok: bool) -> Body:
    """The tool result for the model: ``value`` cut to
    :data:`RESULT_LIMIT`, in an untrusted block."""
    if len(value) > RESULT_LIMIT:
        value = value[:RESULT_LIMIT] + '\n[result truncated]'
    result: Body = {
        'content': [{'type': 'text', 'text': untrusted(value, source)}]
    }
    if not ok:
        result['is_error'] = True
    return result


async def until_stopped[T](
    call: abc.Awaitable[T], stopped: abc.Callable[[], bool]
) -> T:
    """``call``, unless the task stops first or :data:`CALL_TIMEOUT`
    passes.

    Raises:
        Stopped: The task stopped.
        TimeoutError: The time is out.

    """
    task = asyncio.ensure_future(call)
    deadline = time.monotonic() + CALL_TIMEOUT
    try:
        while not task.done():
            if stopped():
                raise Stopped
            if time.monotonic() >= deadline:
                raise TimeoutError
            await asyncio.wait({task}, timeout=1)
        return task.result()
    finally:
        if not task.done():
            task.cancel()


class Audits:
    """The audit fields of the relayed calls of one server, for their
    ``tool.called`` events (plan P7): one per call, in call order.

    Args:
        prefix: The CLI name of the server's tools, ``mcp__<server>__``.

    """

    def __init__(self, prefix: str) -> None:
        self.prefix = prefix
        self.queues: dict[tuple[str, str], collections.deque[Body]] = (
            collections.defaultdict(collections.deque)
        )

    def add(self, tool: str, arguments: typing.Any, fields: Body) -> None:
        self.queues[(tool, digest(arguments))].append(fields)

    def take(self, name: str, arguments: typing.Any) -> Body | None:
        """The audit fields of the oldest call of the CLI tool ``name``
        with ``arguments``, if it is a tool of this server."""
        if not name.startswith(self.prefix):
            return None
        queue = self.queues.get(
            (name.removeprefix(self.prefix), digest(arguments))
        )
        return queue.popleft() if queue else None


def _object(value: typing.Any) -> Body:
    return typing.cast('Body', value) if isinstance(value, dict) else {}


class Hooked:
    """The tool calls that passed the ``PreToolUse`` hook and did not
    get to an SDK MCP server yet (#1424).

    The model's Bash runs as the uid of the CLI, so it can write
    control requests into the pipe that the SDK reads. An SDK MCP
    ``tools/call`` is sent on only if it is the same tool, with the
    same arguments, as a call that the hook passed. Each passed call
    is used one time.
    """

    def __init__(self) -> None:
        self.calls: collections.Counter[tuple[str, str]] = (
            collections.Counter()
        )

    def add(self, name: str, arguments: typing.Any) -> None:
        """Keep a passed call. A built-in tool (``Bash``, ``Write``)
        never gets to an SDK MCP server. A name that the CLI would not
        make is not kept: the rules and the gate must see one name."""
        if name.startswith('mcp__') and not NOT_NAME.search(name):
            self.calls[(name, digest(arguments or {}))] += 1

    def forged(self, message: Body) -> bool:
        """``True`` for an SDK MCP ``tools/call`` that matches no
        passed call. Else use the matching call, if there is one."""
        request = _object(message.get('request'))
        call = _object(request.get('message'))
        if (
            message.get('type'),
            request.get('subtype'),
            call.get('method'),
        ) != (
            'control_request',
            'mcp_message',
            'tools/call',
        ):
            return False
        params = call.get('params')
        if not isinstance(params, dict):
            return True
        params = typing.cast('Body', params)
        server = NOT_NAME.sub('_', str(request.get('server_name')))
        name = f'mcp__{server}__{params.get("name")}'
        key = (name, digest(params.get('arguments') or {}))
        if key not in self.calls:
            return True
        self.calls[key] -= 1
        if not self.calls[key]:
            del self.calls[key]
        return False
