"""One-shot connection testing for :class:`~imbi.common.models.MCPServer`.

The admin UI needs to verify that a configured MCP server is reachable,
authenticates correctly, and lists its tools. This module opens a single
streamable-HTTP MCP session, measures round-trip latency, and discovers
the server's tools, then tears the session down.

The auth and HTTP client come from ``imbi.common.external_mcp``, which
the assistant and the Slack bot use for their long-lived connections.
"""

import asyncio
import contextlib
import dataclasses
import logging
import time
import typing

import mcp
from mcp import types as mcp_types
from mcp.client import streamable_http

from imbi.api import version
from imbi.common import external_mcp, models

LOGGER = logging.getLogger(__name__)

#: The client name that the tested server sees. The SDK default is
#: ``mcp``.
CLIENT_INFO = mcp_types.Implementation(name='imbi-api', version=version)

# A successful connection slower than this is reported as ``degraded``
# rather than ``healthy``.
DEGRADED_LATENCY_MS = 1000

Status = typing.Literal['healthy', 'degraded', 'unreachable']


@dataclasses.dataclass(slots=True)
class ConnectionTestResult:
    """Outcome of a single MCP server connection test."""

    ok: bool
    status: Status
    latency_ms: int
    tools: list[str]
    error: str | None = None


async def list_tools(
    server: models.MCPServer, timeout_s: float | None = None
) -> list[mcp_types.Tool]:
    """Open a streamable-HTTP session, list the tools, and close it.

    Parameters:
        server: The MCP server. Secrets are read from the
            ``*_encrypted`` fields and decrypted at connect time.
        timeout_s: The limit for each step, in seconds. The default
            is ``server.timeout``.

    Returns:
        Every tool that the server lists. ``ignored_tools`` is not
        applied.

    Raises:
        TimeoutError: A step took longer than ``timeout_s``.
        ValueError: The auth configuration is incomplete.
        Exception: The connection or the authentication failed.

    """
    if timeout_s is None:
        timeout_s = float(server.timeout)
    http_client = await external_mcp.build_http_client(server, timeout_s)
    async with contextlib.AsyncExitStack() as stack:
        streams = await stack.enter_async_context(
            streamable_http.streamable_http_client(
                str(server.url), http_client=http_client
            )
        )
        session = await stack.enter_async_context(
            mcp.ClientSession(streams[0], streams[1], client_info=CLIENT_INFO)
        )
        await asyncio.wait_for(session.initialize(), timeout=timeout_s)
        result = await asyncio.wait_for(
            session.list_tools(), timeout=timeout_s
        )
        return list(result.tools)


async def test_connection(server: models.MCPServer) -> ConnectionTestResult:
    """Open a streamable-HTTP session, list tools, and time the round trip.

    Never raises: a connection or auth failure is returned as an
    ``unreachable`` result with the error message.

    Parameters:
        server: The MCP server to test. Secrets are read from the
            ``*_encrypted`` fields and decrypted at connect time.

    Returns:
        The test outcome, including discovered tool names and latency.

    """
    started = time.monotonic()
    try:
        tools = [tool.name for tool in await list_tools(server)]
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        latency_ms = int((time.monotonic() - started) * 1000)
        return ConnectionTestResult(
            ok=False,
            status='unreachable',
            latency_ms=latency_ms,
            tools=[],
            error=f'Timed out after {server.timeout}s',
        )
    except Exception as err:  # noqa: BLE001 - any failure is a failed test
        latency_ms = int((time.monotonic() - started) * 1000)
        LOGGER.info('MCP connection test for %r failed: %s', server.slug, err)
        return ConnectionTestResult(
            ok=False,
            status='unreachable',
            latency_ms=latency_ms,
            tools=[],
            error=str(err) or err.__class__.__name__,
        )
    latency_ms = int((time.monotonic() - started) * 1000)
    status: Status = (
        'degraded' if latency_ms >= DEGRADED_LATENCY_MS else 'healthy'
    )
    return ConnectionTestResult(
        ok=True,
        status=status,
        latency_ms=latency_ms,
        tools=tools,
        error=None,
    )


__all__ = ['ConnectionTestResult', 'list_tools', 'test_connection']
