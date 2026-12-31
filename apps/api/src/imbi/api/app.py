import logging
import math
import re
import time
import typing
from collections import abc

import fastapi
import httpx
from fastapi import encoders, exceptions, responses
from fastapi.middleware import cors
from uvicorn.middleware import proxy_headers

from imbi.api import (
    agent_requests,
    agent_tools,
    endpoints,
    harness,
    lifespans,
    memory,
    model_calls,
    openapi,
    plugins,
    preferences,
    realtime,
    secret_broker,
    settings,
    stage_agents,
    stage_approvals,
    swarms,
    tickets,
    version,
    workflows,
)
from imbi.api.auth import agent_api
from imbi.api.endpoints import ai_proxy
from imbi.api.middleware import rate_limit
from imbi.common import (
    access_log,
    body_limit,
    graph,
    lifespan,
    metrics,
    posthog,
    redact,
    relational,
    sentry,
    valkey,
)
from imbi.common.auth import permissions as common_permissions
from imbi.common.plugins.errors import (
    PluginCredentialsMissing,
    PluginInstallationMissing,
    PluginQueryInvalid,
    PluginRateLimited,
    PluginUnavailableError,
)
from imbi.common.prompts import pool as prompt_pool

LOGGER = logging.getLogger(__name__)


def _validation_errors(
    errors: abc.Sequence[typing.Any],
) -> list[dict[str, typing.Any]]:
    """Return FastAPI's 422 errors with `input` only where it is safe.

    FastAPI echoes the offending value, or the whole body when a field is
    missing, and a caller such as an MCP client logs the response. A name
    list cannot know every secret field, so only a scalar value of a field
    without a credential-like name is echoed.
    """
    redacted: list[dict[str, typing.Any]] = []
    for error in errors:
        error = dict(error)
        loc: list[object] = list(error.get('loc', ()))
        credential = any(
            isinstance(part, str) and redact.is_credential_key(part)
            for part in loc
        )
        structured = isinstance(
            error.get('input'), dict | list | bytes | bytearray
        )
        if credential or structured or loc == ['body']:
            error.pop('input', None)
        if error.get('type') == 'union_tag_invalid':
            ctx = dict(error.get('ctx') or {})
            ctx.pop('tag', None)
            error['ctx'] = ctx
            error['msg'] = (
                f'Input tag found using {ctx.get("discriminator")} does not'
                f' match any of the expected tags: {ctx.get("expected_tags")}'
            )
        redacted.append(error)
    return redacted


def _upstream_rate_limited(response: httpx.Response) -> bool:
    """Whether an upstream refusal is a rate limit and not a denial.

    GitHub can send a secondary rate limit as a 403 that only its body
    identifies.
    """
    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    if (
        response.headers.get('x-ratelimit-remaining') == '0'
        or 'retry-after' in response.headers
    ):
        return True
    try:
        return 'rate limit' in response.text.lower()
    except httpx.ResponseNotRead:
        return False


def create_app() -> fastapi.FastAPI:
    # Agent API tokens (harness plan P7) work here, and nowhere else;
    # agent_api.guard refuses them on the sensitive routes.
    common_permissions.accept_agent_api_tokens()
    app = fastapi.FastAPI(
        title='Imbi',
        dependencies=[fastapi.Depends(agent_api.guard)],
        lifespan=lifespan.Lifespan(
            sentry.sentry_lifespan,
            lifespans.clickhouse_hook,
            lifespans.iggy_hook,
            lifespans.iggy_metrics_hook,
            graph.graph_lifespan,
            tickets.store_lifespan,
            agent_requests.hook,
            stage_agents.hook,
            stage_approvals.hook,
            # Before harness: its fencer must be registered before the
            # lease sweep starts, and stay until the sweep stops.
            secret_broker.store_lifespan,
            harness.store_lifespan,
            workflows.store_lifespan,
            swarms.store_lifespan,
            model_calls.store_lifespan,
            ai_proxy.vendor_client_lifespan,
            preferences.schema_lifespan,
            memory.lifespan,
            prompt_pool.pool_lifespan,
            lifespans.script_preview_hook,
            lifespans.email_hook,
            lifespans.storage_hook,
            lifespans.anthropic_hook,
            valkey.valkey_lifespan,
            realtime.hub_lifespan,
            lifespans.score_worker_hook,
            lifespans.commit_sync_worker_hook,
            lifespans.pr_sync_worker_hook,
            lifespans.deployment_sync_worker_hook,
            lifespans.release_promote_worker_hook,
            lifespans.maintenance_worker_hook,
            lifespans.identity_refresh_hook,
            lifespans.document_read_sweeper_hook,
        ),
        version=version,
        redoc_url=None,
        docs_url=None,
        license_info={
            'name': 'BSD 3-Clause',
            'url': 'https://github.com/AWeber-Imbi/imbi-api/blob/main/LICENSE',
        },
    )

    server_config = settings.get_server_config()
    # Innermost, so that CORS and the access log wrap its 413. The
    # upload limit adds room for the multipart framing.
    app.add_middleware(
        body_limit.BodyLimitMiddleware,
        limit=server_config.max_request_body_bytes,
        path_limits={
            re.escape(server_config.api_prefix)
            + '/organizations/[^/]+/(uploads|tickets/[^/]+/attachments)': (
                settings.get_storage_settings().max_file_size + 1024 * 1024
            )
        },
    )
    # Quiet both the unprefixed and ``/api``-prefixed status route
    # because the served path depends on IMBI_API_URL at startup;
    # listing both keeps the middleware deployment-agnostic.
    app.add_middleware(
        access_log.AccessLogMiddleware,
        quiet_paths={'/status', '/api/status', metrics.PATH},
    )
    app.add_middleware(
        cors.CORSMiddleware,
        allow_origins=server_config.cors_allowed_origins,
        allow_credentials=True,
        allow_methods=['*'],
        allow_headers=['authorization'],
        expose_headers=['Link', 'Retry-After'],
    )

    # Honor X-Forwarded-For from trusted proxies so rate limiting keys
    # on the real client IP rather than the proxy address. Skipped
    # when forwarded_allow_ips is empty (dev/no-proxy deployments).
    if server_config.forwarded_allow_ips:
        app.add_middleware(
            proxy_headers.ProxyHeadersMiddleware,
            trusted_hosts=server_config.forwarded_allow_ips,
        )

    # Translate plugin credential failures (raised either at credential
    # lookup or from inside a plugin handler at runtime) into 503 so
    # callers don't see opaque 500s when an integration isn't configured.
    @app.exception_handler(PluginCredentialsMissing)
    async def _plugin_credentials_missing(  # pyright: ignore[reportUnusedFunction]
        _request: fastapi.Request,
        exc: PluginCredentialsMissing,
    ) -> responses.JSONResponse:
        LOGGER.warning('Plugin credentials missing: %s', exc)
        return responses.JSONResponse(
            status_code=503,
            content={'detail': str(exc)},
        )

    # An Integration whose credential grants it nothing on the target
    # resource -- canonically a GitHub App that simply is not installed
    # on the repository. A terminal 403 rather than a 5xx: consuming
    # clients retry 5xx on the assumption that it is transient, and an
    # uninstalled App will still be uninstalled on the retry. The
    # discriminated ``detail.error`` (``app_not_installed``, or
    # ``identity_access_denied`` for a user identity with no grant) is
    # what an autonomous caller branches on so it can log the cause
    # instead of spinning.
    @app.exception_handler(PluginInstallationMissing)
    async def _plugin_installation_missing(  # pyright: ignore[reportUnusedFunction]
        _request: fastapi.Request,
        exc: PluginInstallationMissing,
    ) -> responses.JSONResponse:
        LOGGER.warning('Plugin grant missing (%s): %s', exc.error_code, exc)
        return responses.JSONResponse(
            status_code=403,
            content={
                'detail': {
                    'error': exc.error_code,
                    'message': str(exc),
                    'owner_repo': exc.owner_repo,
                    'integration_slug': exc.integration_slug,
                }
            },
        )

    # An upstream host (GitHub, AWS, ...) refused a plugin call and the
    # endpoint did not map the refusal itself. Answer with the nearest
    # status instead of a 500: the request or ref is bad (422), the
    # credential has no access (403), the host rate limits us (503 with
    # Retry-After), or the host failed (502).
    @app.exception_handler(httpx.HTTPStatusError)
    async def _upstream_status_error(  # pyright: ignore[reportUnusedFunction]
        _request: fastapi.Request,
        exc: httpx.HTTPStatusError,
    ) -> responses.JSONResponse:
        upstream = exc.response.status_code
        LOGGER.warning(
            'Upstream %s %s answered HTTP %s',
            exc.request.method,
            exc.request.url,
            upstream,
        )
        headers: dict[str, str] = {}
        if upstream in (404, 422):
            status = 422
        elif _upstream_rate_limited(exc.response):
            status = 503
            headers['Retry-After'] = plugins.host_retry_after(exc.response)
        elif upstream == 403:
            status = 403
        else:
            status = 502
        return responses.JSONResponse(
            status_code=status,
            content={
                'detail': f'The upstream service answered HTTP {upstream}'
            },
            headers=headers,
        )

    @app.exception_handler(exceptions.RequestValidationError)
    async def _request_validation_error(  # pyright: ignore[reportUnusedFunction]
        _request: fastapi.Request,
        exc: exceptions.RequestValidationError,
    ) -> responses.JSONResponse:
        return responses.JSONResponse(
            status_code=422,
            content={
                'detail': encoders.jsonable_encoder(
                    _validation_errors(exc.errors())
                )
            },
        )

    # The endpoint found the organization, but a delete committed before
    # the store write took its lock (relational.lock_organization_shared).
    @app.exception_handler(relational.OrganizationDeleted)
    async def _organization_deleted(  # pyright: ignore[reportUnusedFunction]
        _request: fastapi.Request,
        exc: relational.OrganizationDeleted,
    ) -> responses.JSONResponse:
        return responses.JSONResponse(
            status_code=404, content={'detail': str(exc)}
        )

    @app.exception_handler(PluginUnavailableError)
    async def _plugin_unavailable(  # pyright: ignore[reportUnusedFunction]
        _request: fastapi.Request,
        exc: PluginUnavailableError,
    ) -> responses.JSONResponse:
        LOGGER.warning('Plugin unavailable: %s', exc)
        return responses.JSONResponse(
            status_code=503,
            content={'detail': str(exc)},
            headers={'Retry-After': '5'},
        )

    # The plugin does not accept the query (for example a bad native
    # query or a missing ad-hoc option). A retry gives the same result.
    @app.exception_handler(PluginQueryInvalid)
    async def _plugin_query_invalid(  # pyright: ignore[reportUnusedFunction]
        _request: fastapi.Request,
        exc: PluginQueryInvalid,
    ) -> responses.JSONResponse:
        return responses.JSONResponse(
            status_code=400, content={'detail': str(exc)}
        )

    @app.exception_handler(PluginRateLimited)
    async def _plugin_rate_limited(  # pyright: ignore[reportUnusedFunction]
        _request: fastapi.Request,
        exc: PluginRateLimited,
    ) -> responses.JSONResponse:
        LOGGER.warning('Plugin rate limited: %s', exc)
        wait = max(1, math.ceil(exc.retry_at - time.time()))
        return responses.JSONResponse(
            status_code=503,
            content={'detail': str(exc)},
            headers={'Retry-After': str(wait)},
        )

    # Phase 5: Setup rate limiting middleware
    rate_limit.setup_rate_limiting(app)

    app.add_route('/docs', openapi.stoplights_html, include_in_schema=False)
    for router in endpoints.prefixed_routers:
        app.include_router(router, prefix=server_config.api_prefix)
    for router in endpoints.unprefixed_routers:
        app.include_router(router)
    # A Starlette route: the HTTP dependencies of the app do not apply.
    app.router.add_websocket_route(
        server_config.api_prefix + realtime.PATH, realtime.endpoint
    )
    agent_api.index(app, server_config.api_prefix)
    agent_tools.index(app)
    # On the app root, not under the API prefix: Prometheus scrapes it
    # by pod IP, and the public routes do not reach it.
    metrics.add_route(app)

    # Set custom OpenAPI schema generator with blueprint-enhanced models
    # FastAPI pattern: override openapi method to customize schema
    app.openapi = openapi.create_custom_openapi(app)  # type: ignore[method-assign]

    posthog.install(app)
    return app
