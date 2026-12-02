"""Project logs plugin endpoints."""

import typing

import fastapi

from imbi.api.auth import permissions
from imbi.api.domain import models
from imbi.api.endpoints import _logs
from imbi.api.endpoints._helpers import (
    lookup_project_slugs,
    require_org_environments,
)
from imbi.api.endpoints._logs import parse_filters as _parse_filters
from imbi.api.identity.host_integration import attach_identity
from imbi.api.plugins import call_with_timeout
from imbi.api.plugins.resolution import ResolvedCapability, resolve_capability
from imbi.common import graph
from imbi.common.plugins import decrypt_integration_credentials
from imbi.common.plugins.base import LogQuery, LogsCapability, PluginContext

project_logs_router = fastapi.APIRouter(tags=['Project: Logs'])


async def _plugin_context(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    resolved: ResolvedCapability,
    environment: str | None = None,
) -> PluginContext:
    project_slug, team_slug = await lookup_project_slugs(db, project_id)
    return PluginContext(
        project_id=project_id,
        project_slug=project_slug,
        org_slug=org_slug,
        team_slug=team_slug,
        environment=environment,
        assignment_options=resolved.capability_options,
        integration_options=resolved.integration_options,
        capability_options=resolved.capability_options,
    )


@project_logs_router.get('/')
async def search_logs(
    org_slug: str,
    project_id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:logs:read'),
        ),
    ],
    source: str | None = fastapi.Query(default=None),
    environment: list[str] = fastapi.Query(  # noqa: B008
        default_factory=list,
    ),
    start_time: str | None = fastapi.Query(default=None),
    end_time: str | None = fastapi.Query(default=None),
    cursor: str | None = fastapi.Query(default=None),
    limit: int = fastapi.Query(default=100, ge=1, le=1000),
    raw_filters: list[str] = fastapi.Query(  # noqa: B008
        default_factory=list,
        alias='filter',
    ),
    level: list[str] = fastapi.Query(  # noqa: B008
        default_factory=list,
    ),
    q: str | None = fastapi.Query(default=None),
) -> models.LogResultResponse:
    """Search project logs via the assigned logs plugin.

    ``environment`` is a repeated query param: ``?environment=production
    &environment=staging``.  When two or more envs are passed, the
    endpoint fans out one identity-scoped search per env in parallel,
    merges entries by timestamp (desc), and returns the first ``limit``
    entries.  Pagination via ``cursor`` is only supported for
    single-env searches; multi-env returns ``next_cursor=None`` and
    surfaces partial-failure / truncation notes via ``warnings``.

    ``level`` is a repeated query param (``?level=ERROR&level=WARN``)
    that pushes severity filtering down into the plugin's underlying
    query so rare levels can still be located even when total volume
    is high.

    ``q`` is a native query of the plugin. The plugin applies it as an
    extra AND clause.
    """
    await require_org_environments(db, org_slug, environment)
    resolved = await resolve_capability(db, project_id, 'logs', source)
    start_dt, end_dt = _logs.parse_time_range(start_time, end_time)
    filters = _parse_filters(raw_filters)
    _logs.require_single_env_cursor(cursor, environment)
    query = LogQuery(
        start_time=start_dt,
        end_time=end_dt,
        filters=filters,
        limit=limit,
        cursor=cursor,
        levels=list(level),
        query=q,
    )
    return await _logs.search(
        db=db,
        auth=auth,
        resolved=resolved,
        ctx_template=await _plugin_context(db, org_slug, project_id, resolved),
        credentials=decrypt_integration_credentials(
            resolved.encrypted_credentials
        ),
        query=query,
        environments=environment,
    )


@project_logs_router.get('/histogram')
async def get_log_histogram(
    org_slug: str,
    project_id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:logs:read'),
        ),
    ],
    source: str | None = fastapi.Query(default=None),
    environment: list[str] = fastapi.Query(  # noqa: B008
        default_factory=list,
    ),
    start_time: str | None = fastapi.Query(default=None),
    end_time: str | None = fastapi.Query(default=None),
    bucket_count: int = fastapi.Query(default=60, ge=1, le=1440),
    raw_filters: list[str] = fastapi.Query(  # noqa: B008
        default_factory=list,
        alias='filter',
    ),
    q: str | None = fastapi.Query(default=None),
) -> list[models.LogHistogramBucketResponse]:
    """Return time-bucketed event counts for the histogram view.

    Returns an empty list when the assigned plugin does not support
    histograms (``PluginManifest.supports_histogram`` is ``False``).
    Multi-env requests fan out one histogram per env and sum bucket
    counts at matching timestamps; per-level counts are aggregated
    across envs.
    """
    await require_org_environments(db, org_slug, environment)
    resolved = await resolve_capability(db, project_id, 'logs', source)
    capability = resolved.entry.manifest.get_capability('logs')
    supports_histogram = bool(
        capability and capability.hints.get('supports_histogram')
    )
    if not supports_histogram:
        return []

    start_dt, end_dt = _logs.parse_time_range(start_time, end_time)
    query = LogQuery(
        start_time=start_dt,
        end_time=end_dt,
        filters=_parse_filters(raw_filters),
        query=q,
    )
    return await _logs.histogram(
        db=db,
        auth=auth,
        resolved=resolved,
        ctx_template=await _plugin_context(db, org_slug, project_id, resolved),
        credentials=decrypt_integration_credentials(
            resolved.encrypted_credentials
        ),
        query=query,
        bucket_count=bucket_count,
        environments=environment,
    )


@project_logs_router.get('/schema')
async def get_log_schema(
    org_slug: str,
    project_id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:logs:read'),
        ),
    ],
    source: str | None = fastapi.Query(default=None),
    environment: str | None = fastapi.Query(default=None),
) -> list[dict[str, typing.Any]]:
    """Get the log schema (available fields) for the assigned logs plugin."""
    await require_org_environments(db, org_slug, [environment])
    resolved = await resolve_capability(db, project_id, 'logs', source)
    ctx = await _plugin_context(
        db, org_slug, project_id, resolved, environment
    )
    ctx = await attach_identity(db, ctx, resolved, auth)
    credentials = _logs.require_credentials(
        decrypt_integration_credentials(resolved.encrypted_credentials)
    )
    handler = typing.cast(LogsCapability, resolved.capability_cls())
    return await call_with_timeout(handler.schema(ctx, credentials))
