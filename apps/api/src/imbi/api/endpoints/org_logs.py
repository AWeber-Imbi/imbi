"""Organization (ad-hoc) logs plugin endpoints.

The routes search the logs of an organization with no project. Only an
Integration whose ``logs`` capability sets the ``supports_adhoc`` hint
can serve them.
"""

import typing

import fastapi

from imbi.api.auth import organizations, permissions
from imbi.api.domain import models
from imbi.api.endpoints import _logs
from imbi.api.endpoints._helpers import require_org_environments
from imbi.api.plugins.resolution import (
    ResolvedCapability,
    build_plugin_context,
    resolve_org_capabilities,
    resolve_org_capability,
)
from imbi.common import graph
from imbi.common.plugins import decrypt_integration_credentials
from imbi.common.plugins.base import LogQuery, PluginContext

org_logs_router = fastapi.APIRouter(tags=['Logs'])

LogsReader = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('logs:read')),
]


def _plugin_context(
    resolved: ResolvedCapability,
    org_slug: str,
    org_id: str,
    environment: str | None = None,
) -> PluginContext:
    """Return the ad-hoc context: no project."""
    return build_plugin_context(
        resolved,
        project_id='',
        project_slug='',
        org_slug=org_slug,
        org_id=org_id,
        environment=environment,
        adhoc=True,
    )


@org_logs_router.get('/sources')
async def list_log_sources(
    org_slug: str,
    db: graph.Pool,
    auth: LogsReader,
) -> list[models.LogSourceResponse]:
    """List the Integrations that can search the org logs."""
    _ = auth
    sources: list[models.LogSourceResponse] = []
    for r in await resolve_org_capabilities(db, org_slug, 'logs'):
        raw = str(r.capability_options.get('default_environments') or '')
        capability = r.entry.manifest.get_capability('logs')
        query_help = capability.hints.get('query_help') if capability else None
        sources.append(
            models.LogSourceResponse(
                slug=r.integration_slug,
                name=str(r.integration.get('name') or r.integration_slug),
                plugin=r.plugin_slug,
                supports_histogram=_logs.supports_histogram(r),
                default_environments=[
                    env for env in map(str.strip, raw.split(',')) if env
                ],
                query_help=str(query_help) if query_help else None,
            )
        )
    return sources


@org_logs_router.get('/')
async def search_org_logs(
    org_slug: str,
    org_id: organizations.MemberOrgId,
    db: graph.Pool,
    auth: LogsReader,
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
    """Search the org logs with no project.

    The params are the same as the project log search. ``q`` is a native
    query of the plugin, which the plugin applies as an extra AND clause.
    """
    await require_org_environments(db, org_slug, environment)
    resolved = await resolve_org_capability(db, org_slug, 'logs', source)
    start_dt, end_dt = _logs.parse_time_range(
        start_time, end_time, ordered=True
    )
    query = LogQuery(
        start_time=start_dt,
        end_time=end_dt,
        filters=_logs.parse_filters(raw_filters),
        limit=limit,
        cursor=cursor,
        levels=list(level),
        query=q,
    )
    return await _logs.search(
        db=db,
        auth=auth,
        resolved=resolved,
        ctx_template=_plugin_context(resolved, org_slug, org_id),
        credentials=decrypt_integration_credentials(
            resolved.encrypted_credentials
        ),
        query=query,
        environments=environment,
    )


@org_logs_router.get('/histogram')
async def get_org_log_histogram(
    org_slug: str,
    org_id: organizations.MemberOrgId,
    db: graph.Pool,
    auth: LogsReader,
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
    """Return time-bucketed event counts of the org logs.

    Returns an empty list when the plugin does not support histograms.
    """
    await require_org_environments(db, org_slug, environment)
    resolved = await resolve_org_capability(db, org_slug, 'logs', source)
    if not _logs.supports_histogram(resolved):
        return []
    start_dt, end_dt = _logs.parse_time_range(
        start_time, end_time, ordered=True
    )
    query = LogQuery(
        start_time=start_dt,
        end_time=end_dt,
        filters=_logs.parse_filters(raw_filters),
        query=q,
    )
    return await _logs.histogram(
        db=db,
        auth=auth,
        resolved=resolved,
        ctx_template=_plugin_context(resolved, org_slug, org_id),
        credentials=decrypt_integration_credentials(
            resolved.encrypted_credentials
        ),
        query=query,
        bucket_count=bucket_count,
        environments=environment,
    )


@org_logs_router.get('/schema')
async def get_org_log_schema(
    org_slug: str,
    org_id: organizations.MemberOrgId,
    db: graph.Pool,
    auth: LogsReader,
    source: str | None = fastapi.Query(default=None),
    environment: str | None = fastapi.Query(default=None),
) -> list[dict[str, typing.Any]]:
    """Get the log schema (available fields) of the org logs plugin."""
    await require_org_environments(db, org_slug, [environment])
    resolved = await resolve_org_capability(db, org_slug, 'logs', source)
    return await _logs.schema(
        db=db,
        auth=auth,
        resolved=resolved,
        ctx=_plugin_context(resolved, org_slug, org_id, environment),
        credentials=decrypt_integration_credentials(
            resolved.encrypted_credentials
        ),
    )
