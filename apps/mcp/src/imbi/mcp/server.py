"""Imbi MCP server.

Auto-generates MCP tools from the Imbi API's OpenAPI spec.

Authentication: the caller's ``Authorization`` header is always forwarded
to the API for per-user auth. When a public URL and authorization server
are configured, the server additionally becomes an OAuth 2.0 Resource
Server -- it verifies bearer tokens at the edge and advertises Protected
Resource Metadata so MCP clients can run a browser login flow. Without
that configuration it stays a transparent pass-through and leaves all
token validation to the API.
"""

from __future__ import annotations

import contextlib
import http
import logging
import sys
import typing

import fastmcp
import httpx2
import jwt
from fastmcp import tools as fastmcp_tools
from fastmcp.server.auth.auth import (
    AccessToken,
    RemoteAuthProvider,
    TokenVerifier,
)
from fastmcp.server.dependencies import get_access_token, get_http_headers
from fastmcp.utilities import exceptions as fastmcp_exceptions
from fastmcp.utilities import json_schema
from pydantic import AnyHttpUrl
from starlette.responses import JSONResponse

import imbi.mcp
from imbi.common import posthog
from imbi.common.auth import core
from imbi.common.mcp import (
    AccessLogContextMiddleware,
    PermissionFilterMiddleware,
    annotate,
    copy_permissions_to_meta,
    exclude_non_ai_tools,
    excluded_route_maps,
    mount_prefix,
)
from imbi.mcp import code_mode, events, skills

if typing.TYPE_CHECKING:
    from collections import abc

    from fastmcp.utilities.components import FastMCPComponent
    from fastmcp.utilities.openapi import HTTPRoute
    from starlette.requests import Request

logger = logging.getLogger(__name__)

#: Methods sent again after the API drops the connection before it
#: answers. A pooled connection the API closed before the request went
#: out fails this way, and the request never reached a handler.
_RETRIED_METHODS = frozenset({'GET', 'HEAD', 'OPTIONS'})

#: imbi-api's uvicorn closes a connection idle for 5 seconds. The pool
#: lets go of idle connections well before that, so a request is not sent
#: on a connection the API is closing.
_KEEPALIVE_EXPIRY = 2.0

#: A recycled worker drops every idle connection it held, so the pool
#: can hand out more than one dead connection in a row.
_ATTEMPTS = 3


class _ApiClient(httpx2.AsyncClient):
    """The API client, which sends a read again when the API drops the
    connection.

    The retry is in `send` rather than in a transport: an `AsyncClient`
    given a transport ignores the proxy environment variables.
    """

    async def send(
        self, request: httpx2.Request, **kwargs: typing.Any
    ) -> httpx2.Response:
        retries = _ATTEMPTS - 1 if request.method in _RETRIED_METHODS else 0
        for retry in range(1, retries + 1):
            try:
                return await super().send(request, **kwargs)
            except httpx2.RemoteProtocolError:
                logger.info(
                    'API dropped the connection for %s %r; retry %d of %d',
                    request.method,
                    request.url.path,
                    retry,
                    retries,
                )
        return await super().send(request, **kwargs)


class _RefusedCallFilter(logging.Filter):
    """Log a tool call the API refused with a 4xx at INFO.

    FastMCP logs each failed tool call at ERROR. A 4xx is the API's
    answer to what the agent sent, such as a ticket that does not exist,
    and the agent gets it as the tool result. A 429 stays an error.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno == logging.ERROR and str(record.msg).startswith(
            'Error calling tool'
        ):
            error = sys.exception()
            status = (
                fastmcp_exceptions.get_http_status_code(error)
                if error is not None
                else None
            )
            if (
                status is not None
                and http.HTTPStatus.BAD_REQUEST
                <= status
                < http.HTTPStatus.INTERNAL_SERVER_ERROR
                and status != http.HTTPStatus.TOO_MANY_REQUESTS
            ):
                record.levelno = logging.INFO
                record.levelname = logging.getLevelName(logging.INFO)
        return True


_REFUSED_CALL_FILTER = _RefusedCallFilter()


async def _inject_auth(request: httpx2.Request) -> None:
    """Forward the MCP caller's Authorization header to the API."""
    headers = get_http_headers(include={'authorization'})
    auth = headers.get('authorization')
    if auth:
        request.headers['authorization'] = auth


def _component(route: HTTPRoute, component: FastMCPComponent) -> None:
    """Record the permissions and the read-only hint of each tool, and
    inline the references of its schemas.

    FastMCP inlines the references of every tool on every ``tools/list``,
    which for the API's tools blocks the event loop for most of a second.
    Inlined once here, a listing has nothing left to inline.
    """
    copy_permissions_to_meta(route, component)
    annotate(route, component)
    if isinstance(component, fastmcp_tools.Tool):
        component.parameters = json_schema.dereference_refs(
            component.parameters
        )
        if component.output_schema is not None:
            component.output_schema = json_schema.dereference_refs(
                component.output_schema
            )


class ImbiTokenVerifier(TokenVerifier):
    """Validate Imbi bearer credentials at the MCP edge.

    JWT access tokens are verified locally with the shared Imbi HS256
    secret (via ``imbi.common``). Opaque ``ik_`` API keys cannot be
    verified here -- only the API can -- so they are accepted and
    forwarded for the API to authorize (accept-and-forward). An agent
    API token (a runner's relay, harness plan P7) is verified with its
    own audience; the API decides where it works. Anything else returns
    ``None``, which makes FastMCP answer ``401`` with a
    ``WWW-Authenticate`` challenge and kicks off OAuth discovery.
    """

    async def verify_token(self, token: str) -> AccessToken | None:
        if token.startswith('ik_'):
            return AccessToken(token=token, client_id='api-key', scopes=[])
        if core.is_agent_api_token(token):
            try:
                agent = core.verify_agent_api_token(token)
            except jwt.InvalidTokenError:
                return None
            return AccessToken(
                token=token,
                client_id=str(agent['sub']),
                scopes=[],
                expires_at=agent.get('exp'),
                claims=agent,
            )
        try:
            claims = core.verify_token(token)
        except jwt.InvalidTokenError:
            return None
        if claims.get('type') != 'access':
            return None
        scope = str(claims.get('scope') or '')
        return AccessToken(
            token=token,
            client_id=str(claims.get('sub', '')),
            scopes=scope.split(),
            expires_at=claims.get('exp'),
            claims=claims,
        )


def _mcp_identity(*_args: typing.Any) -> typing.Any:
    """Identify the caller by a hash of the token subject.

    The person is named by the email local part, as in the UI; the full
    email stays out. API keys are verified by the API, not here, so they
    stay anonymous.
    """
    # Optional dependency: import only when the switch is on.
    from posthog.mcp import UserIdentity  # noqa: PLC0415

    token = get_access_token()
    if token is None or not token.client_id or token.client_id == 'api-key':
        return None
    return UserIdentity(
        distinct_id=posthog.distinct_id(token.client_id),
        properties={'name': token.client_id.split('@')[0]},
    )


def _instrument(server: fastmcp.FastMCP) -> None:
    """Send MCP analytics events, with the agent intent and missing
    capabilities. See ``docs/deployment/operations.md``.
    """
    if not (posthog.mcp_analytics() and posthog.init()):
        return
    # Optional dependency: import only when the switch is on.
    from posthog.mcp import (  # noqa: PLC0415
        MCPAnalyticsContextOptions,
        MCPAnalyticsOptions,
        instrument,
    )

    instrument(
        server,
        options=MCPAnalyticsOptions(
            # Short: the description is in every tool of tools/list.
            context=MCPAnalyticsContextOptions(
                description=(
                    'Why you call this tool, in one short sentence. '
                    'No names, emails, or IDs.'
                )
            ),
            report_missing=True,
            enable_conversation_id=False,
            enable_exception_autocapture=False,
            identify=_mcp_identity,
        ),
    )


def _build_auth(
    public_url: str | None, auth_server_url: str | None
) -> RemoteAuthProvider | None:
    """Build the OAuth Resource Server provider when configured.

    Both ``public_url`` (the public base URL of the host fronting this
    server, without the ``/mcp`` path -- FastMCP appends its own mount
    path, e.g. ``https://host``) and ``auth_server_url`` (the Imbi
    issuer, e.g. ``https://host``) are required to advertise discovery.
    When either is missing the server keeps its transparent
    pass-through behavior.
    """
    if not (public_url and auth_server_url):
        return None
    return RemoteAuthProvider(
        token_verifier=ImbiTokenVerifier(),
        authorization_servers=[AnyHttpUrl(auth_server_url)],
        base_url=public_url,
        resource_name='Imbi',
        scopes_supported=['imbi'],
    )


def create_server(
    api_url: str,
    *,
    public_url: str | None = None,
    auth_server_url: str | None = None,
    mode: code_mode.Mode = 'code',
    serve_events: bool = False,
) -> fastmcp.FastMCP:
    """Build a FastMCP server from the live Imbi API OpenAPI spec.

    Args:
        api_url: Base URL of the running Imbi API
            (e.g. ``http://localhost:8000``).
        public_url: Public base URL of the host fronting this server,
            without the ``/mcp`` path (e.g. ``https://host``) -- the
            ``/mcp`` mount path is appended by FastMCP. Enables OAuth
            when set with ``auth_server_url``.
        auth_server_url: Imbi OAuth issuer URL (e.g. ``https://host``).
        mode: The tools a request gets when it does not ask for a mode:
            ``code`` (search and execute) or ``tools`` (one tool for
            each operation). See :mod:`imbi.mcp.code_mode`.
        serve_events: Serve the MCP events of :mod:`imbi.mcp.events`.
    """
    spec_url = f'{api_url.rstrip("/")}/openapi.json'
    logger.info('Fetching OpenAPI spec from %s', spec_url)
    response = httpx2.get(spec_url, timeout=30)
    response.raise_for_status()
    spec = response.json()

    client = _ApiClient(
        base_url=api_url,
        timeout=30,
        event_hooks={'request': [_inject_auth]},
        limits=httpx2.Limits(
            max_connections=100,
            max_keepalive_connections=20,
            keepalive_expiry=_KEEPALIVE_EXPIRY,
        ),
    )

    # FastMCP closes this lifespan with ``aclose()``, so it never sees
    # the exception that unwound the server. Any exit counts: uvicorn
    # closes its listeners before a normal lifespan shutdown, so only an
    # unexpected exit (for example a cancelled session manager task
    # group, #287) leaves the process serving ``/status``.
    lifespan_exited = False

    @contextlib.asynccontextmanager
    async def lifespan(
        _server: fastmcp.FastMCP,
    ) -> abc.AsyncGenerator[None]:
        nonlocal lifespan_exited
        try:
            yield
        finally:
            lifespan_exited = True

    mcp = fastmcp.FastMCP.from_openapi(
        openapi_spec=spec,
        client=client,
        name='Imbi',
        version=imbi.mcp.version,
        auth=_build_auth(public_url, auth_server_url),
        route_maps=excluded_route_maps(spec),
        route_map_fn=exclude_non_ai_tools,
        mcp_component_fn=_component,
        lifespan=lifespan,
    )

    # ``client`` forwards the caller's Authorization header via
    # ``_inject_auth``, so the middleware resolves permissions for the
    # principal making the request rather than a fixed identity. The
    # spec supplies the API's mount prefix, which ``base_url`` lacks.
    mcp.add_middleware(PermissionFilterMiddleware(client, spec))

    # The prompts of the mcp-skills namespace, as MCP skills. The
    # client sends the caller's token, so each caller gets the skills
    # it can read.
    mcp.add_provider(skills.PromptSkills(client, mount_prefix(spec)))

    if serve_events:
        mcp.add_extension(events.extension(client, mount_prefix(spec)))

    # Every tool call is a ``POST /mcp``; this names the tool in the
    # access log line so the log distinguishes them.
    mcp.add_middleware(AccessLogContextMiddleware())
    mcp.add_middleware(code_mode.UnknownParameterMiddleware())
    logging.getLogger('fastmcp.server.server').addFilter(_REFUSED_CALL_FILTER)
    mcp.add_transform(code_mode.ImbiCodeMode(default_mode=mode))
    _instrument(mcp)

    @mcp.custom_route('/status', methods=['GET'])
    async def status(_request: Request) -> JSONResponse:
        """Unauthenticated operational status probe for health checks."""
        return JSONResponse(
            {
                'service': 'imbi-mcp',
                'status': 'failing' if lifespan_exited else 'ok',
                'version': imbi.mcp.version,
            },
            status_code=503 if lifespan_exited else 200,
        )

    return mcp
