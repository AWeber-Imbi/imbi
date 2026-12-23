"""Error tracking endpoints (the ``errors`` capability, read only).

The provider (Sentry, PostHog) stays the source of truth. The only row
that Imbi stores is the link from an error to its ticket.
"""

import asyncio
import collections.abc
import contextlib
import datetime
import hashlib
import json
import logging
import math
import time
import typing

import fastapi
import pydantic

from imbi.api import plugins, tickets
from imbi.api.auth import organizations, permissions
from imbi.api.endpoints._helpers import (
    DEPLOYED_TO_ENVIRONMENT,
    require_org_environments,
)
from imbi.api.endpoints.tickets import holds, request_actor
from imbi.api.plugins.resolution import (
    ResolvedCapability,
    build_plugin_context,
    resolve_capability,
    resolve_projects_capabilities,
)
from imbi.common import clickhouse, graph, valkey
from imbi.common.plugins import decrypt_integration_credentials
from imbi.common.plugins import errors as plugin_errors
from imbi.common.plugins.base import (
    ErrorDetail,
    ErrorEvent,
    ErrorList,
    ErrorQuery,
    ErrorRange,
    ErrorRow,
    ErrorsCapability,
    ErrorSort,
    PluginContext,
    ProviderProject,
    ServiceConnection,
)

LOGGER = logging.getLogger(__name__)

project_errors_router = fastapi.APIRouter(tags=['Project: Errors'])
org_errors_router = fastapi.APIRouter(tags=['Errors'])

CACHE_SECONDS = 60

#: shortcut: Environment has no production flag, so production is
#: known by its slug; use a flag when Environment gets one.
_PRODUCTION = ['production', 'prod']
_AFTER_DEPLOY = datetime.timedelta(hours=1)
_RANGE_DAYS: dict[ErrorRange, int] = {'24h': 1, '7d': 7, '14d': 14, '30d': 30}

Status = typing.Literal['unresolved', 'resolved', 'muted', 'all']
Direction = typing.Literal['asc', 'desc']
# Plugins put these into provider URLs: no dots or slashes.
_PATH_ID = r'^[A-Za-z0-9_-]{1,128}$'
ErrorId = typing.Annotated[str, fastapi.Path(pattern=_PATH_ID)]

ErrorReader = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('error:read')),
]


class ProjectErrorsResponse(ErrorList):
    source: str
    provider: str
    read_at: datetime.datetime


class ProjectErrorDetail(ErrorDetail):
    # A subclass, because ``_helpers.ErrorDetail`` has the schema name
    # ``ErrorDetail`` already.
    pass


class ErrorDeployment(pydantic.BaseModel):
    time: datetime.datetime
    version: str | None = None
    environment: str


class ErrorTicket(pydantic.BaseModel):
    id: str
    #: The short id, for example ``T-1482``.
    key: str | None = None


class ProjectErrorResponse(pydantic.BaseModel):
    source: str
    provider: str
    detail: ProjectErrorDetail
    deployments: list[ErrorDeployment]
    ticket: ErrorTicket | None
    can_see_private: bool


class ErrorTicketSet(pydantic.BaseModel):
    #: The id or the short id of the ticket.
    ticket_id: str = pydantic.Field(min_length=1, max_length=64)


class ErrorSource(pydantic.BaseModel):
    slug: str
    provider: str
    name: str


class OrgErrorRow(ErrorRow):
    project_id: str
    project_name: str
    project_slug: str
    team_name: str
    #: First seen less than 1 hour after a production deployment.
    started_after_deploy: bool = False


class ErrorCounts(pydantic.BaseModel):
    errors: int
    events: int


class OrgErrorProject(pydantic.BaseModel):
    project_id: str
    name: str
    slug: str
    team_name: str
    last_production_deploy: datetime.datetime | None = None
    #: By source slug. Never add the counts of two providers.
    counts: dict[str, ErrorCounts] = {}


class FailedProject(pydantic.BaseModel):
    project_id: str
    name: str
    #: An error code, as in the ``detail.error`` of the project routes.
    reason: str
    #: Slug of the source that failed.
    source: str


class OrgErrorsResponse(pydantic.BaseModel):
    sources: list[ErrorSource] = []
    #: The source of ``rows``.
    source: str | None = None
    rows: list[OrgErrorRow] = []
    projects: list[OrgErrorProject] = []
    failed: list[FailedProject] = []
    without_provider: int = 0
    #: The projects that ``without_provider`` counts; no ``counts``.
    unconnected: list[OrgErrorProject] = []


class _Project(typing.NamedTuple):
    id: str
    name: str
    slug: str
    team_slug: str
    team_name: str
    links: dict[str, str]
    connections: list[ServiceConnection]


_PROJECTS_QUERY: typing.LiteralString = """
MATCH (p:Project)-[:OWNED_BY]->(t:Team)-[:BELONGS_TO]->
  (:Organization {{slug: {org_slug}}})
WHERE ({project_id} = '' AND coalesce(p.archived, false) = false)
  OR p.id = {project_id}
OPTIONAL MATCH (p)-[ei:EXISTS_IN]->(i:Integration)
RETURN p.id AS id, p.name AS name, p.slug AS slug, p.links AS links,
  t.slug AS team_slug, t.name AS team_name,
  collect({{integration_slug: i.slug, identifier: ei.identifier,
    canonical_url: ei.canonical_url,
    verified_identifier: ei.verified_identifier}}) AS connections
"""


async def _projects(
    db: graph.Graph, org_slug: str, project_id: str = ''
) -> list[_Project]:
    """The projects of the organization, or the one with ``project_id``."""
    records = await db.execute(
        _PROJECTS_QUERY,
        {'org_slug': org_slug, 'project_id': project_id},
        [
            'id',
            'name',
            'slug',
            'links',
            'team_slug',
            'team_name',
            'connections',
        ],
    )
    out: list[_Project] = []
    for record in records:
        row = {k: graph.parse_agtype(v) for k, v in record.items()}
        connections = [
            ServiceConnection(
                integration_slug=str(c['integration_slug']),
                identifier=str(c.get('identifier') or ''),
                canonical_url=c.get('canonical_url'),
                verified_identifier=None
                if c.get('verified_identifier') is None
                else str(c['verified_identifier']),
            )
            for c in typing.cast(
                'list[dict[str, typing.Any]]', row.get('connections') or []
            )
            if c.get('integration_slug')
        ]
        out.append(
            _Project(
                id=str(row['id']),
                name=str(row.get('name') or ''),
                slug=str(row.get('slug') or ''),
                team_slug=str(row.get('team_slug') or ''),
                team_name=str(row.get('team_name') or ''),
                links=plugins.parse_options(row.get('links')),
                connections=connections,
            )
        )
    return out


def _context(
    resolved: ResolvedCapability,
    project: _Project,
    org_slug: str,
    org_id: str,
    environment: str | None = None,
) -> PluginContext:
    return build_plugin_context(
        resolved,
        project_id=project.id,
        project_slug=project.slug,
        org_slug=org_slug,
        org_id=org_id,
        project_name=project.name,
        team_slug=project.team_slug,
        service_connections=project.connections,
        project_links=project.links,
        environment=environment,
    )


def _failure(exc: BaseException) -> fastapi.HTTPException:
    """The response for a provider failure. The UI reads
    ``detail.error``."""
    extra: dict[str, typing.Any] = {}
    headers: dict[str, str] | None = None
    match exc:
        case plugin_errors.PluginProjectNotMapped():
            status, code = 409, 'not_mapped'
            message = 'The project has no mapping to the provider'
        case plugin_errors.PluginResourceNotFound():
            status, code = 404, 'not_found'
            message = 'The provider does not have this error or event'
        case (
            plugin_errors.PluginAuthenticationFailed()
            | plugin_errors.PluginCredentialsMissing()
            | plugin_errors.PluginPermissionMissing()
            | plugin_errors.PluginInstallationMissing()
        ):
            # Not 401: the UI takes that as the end of its own session.
            status, code = 502, 'credentials'
            message = 'The provider rejected the credentials'
        case TimeoutError() | plugin_errors.PluginTimeoutError():
            status, code = 504, 'timeout'
            message = 'The provider did not answer in time'
        case plugin_errors.PluginRateLimited():
            status, code = 503, 'rate_limited'
            message = 'The provider rate limit is used up'
            wait = max(1, math.ceil(exc.retry_at - time.time()))
            extra = {'retry_after': wait}
            headers = {'Retry-After': str(wait)}
        case plugin_errors.PluginUnavailableError():
            status, code = 502, 'unavailable'
            message = 'The provider is not available'
        case plugin_errors.PluginQueryInvalid():
            status, code, message = 400, 'query_invalid', str(exc)
        case _:
            # httpx errors and the client errors of each plugin. The
            # text can hold a URL, so it goes to the log only.
            status, code = 502, 'provider_error'
            message = 'The provider request failed'
    LOGGER.warning(
        'Error provider call failed (%s)',
        code,
        exc_info=exc if code == 'provider_error' else None,
    )
    return fastapi.HTTPException(
        status_code=status,
        detail={'error': code, 'message': message, **extra},
        headers=headers,
    )


@contextlib.contextmanager
def _provider_errors() -> collections.abc.Generator[None]:
    try:
        yield
    except fastapi.HTTPException:
        raise
    except Exception as exc:
        raise _failure(exc) from exc


async def _resolve(
    db: graph.Graph, project_id: str, source: str | None
) -> ResolvedCapability:
    try:
        return await resolve_capability(db, project_id, 'errors', source)
    except fastapi.HTTPException as exc:
        code = 'not_connected' if exc.status_code == 404 else 'source_required'
        raise fastapi.HTTPException(
            status_code=exc.status_code,
            detail={'error': code, 'message': str(exc.detail)},
        ) from exc


def _credentials(resolved: ResolvedCapability) -> dict[str, str]:
    credentials = decrypt_integration_credentials(
        resolved.encrypted_credentials
    )
    if not credentials:
        raise plugin_errors.PluginCredentialsMissing(resolved.integration_slug)
    return credentials


def _handler(resolved: ResolvedCapability) -> ErrorsCapability:
    return typing.cast('ErrorsCapability', resolved.capability_cls())


# -- List cache ---------------------------------------------------------

_Cached = tuple[datetime.datetime, ErrorList]


class _CacheEntry(pydantic.BaseModel):
    read_at: datetime.datetime
    result: ErrorList


def _cache_key(ctx: PluginContext, query: ErrorQuery) -> str:
    # The context holds the organization, integration, project, and the
    # options, so a changed mapping does not read an old entry.
    raw = json.dumps(
        [ctx.model_dump(mode='json'), query.model_dump(mode='json')],
        sort_keys=True,
    )
    return f'imbi:errors:{hashlib.sha256(raw.encode()).hexdigest()}'


async def _cache_get(key: str) -> _Cached | None:
    try:
        raw = await valkey.get_client().get(key)
        if raw is None:
            return None
        entry = _CacheEntry.model_validate_json(raw)
    except Exception:  # noqa: BLE001
        LOGGER.debug('errors cache read failed', exc_info=True)
        return None
    return entry.read_at, entry.result


async def _cache_put(key: str, result: ErrorList) -> _Cached:
    entry = _CacheEntry(
        read_at=datetime.datetime.now(datetime.UTC), result=result
    )
    try:
        await valkey.get_client().set(
            key, entry.model_dump_json(), ex=CACHE_SECONDS
        )
    except Exception:  # noqa: BLE001
        LOGGER.debug('errors cache write failed', exc_info=True)
    return entry.read_at, result


def _query(
    range_: ErrorRange,
    status: Status,
    environment: str | None,
    q: str | None,
    sort: ErrorSort,
) -> ErrorQuery:
    return ErrorQuery(
        range=range_,
        status=None if status == 'all' else status,
        environment=environment or None,
        text=q or None,
        sort=sort,
    )


def _sorted[T: ErrorRow](
    rows: list[T], sort: ErrorSort, direction: Direction
) -> list[T]:
    """Sort the rows; a row with no value goes last."""
    have = [r for r in rows if getattr(r, sort) is not None]
    have.sort(key=lambda r: getattr(r, sort), reverse=direction == 'desc')
    return have + [r for r in rows if getattr(r, sort) is None]


# -- Project routes -----------------------------------------------------


@project_errors_router.get('/')
async def list_project_errors(
    org_slug: str,
    project_id: str,
    org_id: organizations.MemberOrgId,
    db: graph.Pool,
    auth: ErrorReader,
    source: str | None = None,
    range: ErrorRange = '7d',
    status: Status = 'unresolved',
    environment: str | None = None,
    q: typing.Annotated[str | None, fastapi.Query(max_length=500)] = None,
    sort: ErrorSort = 'last_seen',
    direction: Direction = 'desc',
) -> ProjectErrorsResponse:
    """List the errors of the project from its error tracking system
    (Sentry, PostHog). ``status`` is ``unresolved`` when not given;
    ``all`` is every status.
    """
    del auth
    await require_org_environments(db, org_slug, [environment])
    resolved = await _resolve(db, project_id, source)
    project = (await _projects(db, org_slug, project_id))[0]
    ctx = _context(resolved, project, org_slug, org_id)
    query = _query(range, status, environment, q, sort)
    key = _cache_key(ctx, query)
    cached = await _cache_get(key)
    if cached is None:
        with _provider_errors():
            result = await asyncio.wait_for(
                _handler(resolved).list_errors(
                    ctx, _credentials(resolved), query
                ),
                plugins.PLUGIN_TIMEOUT_SECONDS,
            )
        cached = await _cache_put(key, result)
    read_at, result = cached
    return ProjectErrorsResponse(
        source=resolved.integration_slug,
        provider=resolved.plugin_slug,
        read_at=read_at,
        errors=_sorted(result.errors, sort, direction),
        total=result.total,
        truncated=result.truncated,
    )


@project_errors_router.get('/provider-projects')
async def list_error_provider_projects(
    org_slug: str,
    project_id: str,
    org_id: organizations.MemberOrgId,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('project:write')),
    ],
    source: str | None = None,
) -> list[ProviderProject]:
    """The provider's projects that the project can be linked to. It
    works before the project has a link. The list is empty when the
    provider does not link projects one to one. Save the link with the
    project services routes.
    """
    del auth
    resolved = await _resolve(db, project_id, source)
    project = (await _projects(db, org_slug, project_id))[0]
    ctx = _context(resolved, project, org_slug, org_id)
    with _provider_errors():
        return await asyncio.wait_for(
            _handler(resolved).list_provider_projects(
                ctx, _credentials(resolved)
            ),
            plugins.PLUGIN_TIMEOUT_SECONDS,
        )


async def _error_context(
    db: graph.Graph,
    org_slug: str,
    org_id: str,
    project_id: str,
    source: str,
    environment: str,
) -> tuple[ResolvedCapability, PluginContext]:
    env = None if environment == 'all' else environment
    await require_org_environments(db, org_slug, [env])
    resolved = await _resolve(db, project_id, source)
    project = (await _projects(db, org_slug, project_id))[0]
    return resolved, _context(resolved, project, org_slug, org_id, env)


_DEPLOYMENTS_SQL: typing.LiteralString = (
    'SELECT occurred_at, version, environment_slug FROM operations_log FINAL'  # noqa: S608
    ' WHERE is_deleted = 0 AND '
    + DEPLOYED_TO_ENVIRONMENT
    + ' AND organization_id = {org_id:String}'
    ' AND project_id = {project_id:String}'
    ' AND occurred_at >= {since:DateTime64(3)}'
    " AND ({environment:String} = ''"
    ' OR environment_slug = {environment:String})'
    ' ORDER BY occurred_at'
)


def _utc(value: datetime.datetime) -> datetime.datetime:
    return value if value.tzinfo else value.replace(tzinfo=datetime.UTC)


@project_errors_router.get('/{source}/{environment}/{error_id}')
async def get_project_error(
    org_slug: str,
    project_id: str,
    source: str,
    environment: str,
    error_id: ErrorId,
    org_id: organizations.MemberOrgId,
    db: graph.Pool,
    store: tickets.Store,
    auth: ErrorReader,
    range: ErrorRange = '7d',
) -> ProjectErrorResponse:
    """One error with its trend, breakdowns, deployments, and ticket.
    ``environment`` is ``all`` when the row had none.
    """
    resolved, ctx = await _error_context(
        db, org_slug, org_id, project_id, source, environment
    )
    with _provider_errors():
        detail = await asyncio.wait_for(
            _handler(resolved).get_error(
                ctx, _credentials(resolved), error_id, range
            ),
            plugins.PLUGIN_TIMEOUT_SECONDS,
        )
    since = datetime.datetime.now(datetime.UTC) - datetime.timedelta(
        days=_RANGE_DAYS[range]
    )
    deployments, link = await asyncio.gather(
        clickhouse.query(
            _DEPLOYMENTS_SQL,
            {
                'org_id': org_id,
                'project_id': project_id,
                'since': since,
                'environment': ctx.environment or '',
            },
        ),
        store.error_link(
            org_id,
            project_id,
            resolved.integration_slug,
            environment,
            error_id,
        ),
    )
    private = holds(auth, 'error:sensitive:read')
    if not private:
        detail.breakdowns = [
            b for b in detail.breakdowns if not _is_url(b.title)
        ]
    return ProjectErrorResponse(
        source=resolved.integration_slug,
        provider=resolved.plugin_slug,
        detail=ProjectErrorDetail.model_validate(detail.model_dump()),
        deployments=[
            ErrorDeployment(
                time=_utc(row['occurred_at']),
                version=row.get('version') or None,
                environment=str(row['environment_slug']),
            )
            for row in deployments
        ],
        ticket=ErrorTicket(id=str(link['id']), key=link['short_id'])
        if link
        else None,
        can_see_private=private,
    )


def _is_url(name: str) -> bool:
    # A query string can hold secrets.
    return name.lower() == 'url'


def redact(event: ErrorEvent) -> ErrorEvent:
    """``event`` without private data."""
    return event.model_copy(
        update={
            'redacted': True,
            'tags': [t for t in event.tags if not _is_url(t.name)],
            'sections': [s for s in event.sections if not s.private],
            'breadcrumbs': [],
            'replays': [],
            'exceptions': [
                e.model_copy(
                    update={
                        'frames': [
                            f.model_copy(update={'variables': {}})
                            for f in e.frames
                        ]
                    }
                )
                for e in event.exceptions
            ],
        }
    )


@project_errors_router.get('/{source}/{environment}/{error_id}/event')
async def get_project_error_event(
    org_slug: str,
    project_id: str,
    source: str,
    environment: str,
    error_id: ErrorId,
    org_id: organizations.MemberOrgId,
    db: graph.Pool,
    auth: ErrorReader,
    selector: typing.Annotated[
        str, fastapi.Query(pattern=_PATH_ID)
    ] = 'recommended',
) -> ErrorEvent:
    """One occurrence of an error. ``selector`` is ``recommended``,
    ``latest``, ``oldest``, or an event id. Without
    ``error:sensitive:read`` the private data is removed.
    """
    resolved, ctx = await _error_context(
        db, org_slug, org_id, project_id, source, environment
    )
    with _provider_errors():
        event = await asyncio.wait_for(
            _handler(resolved).get_event(
                ctx, _credentials(resolved), error_id, selector
            ),
            plugins.PLUGIN_TIMEOUT_SECONDS,
        )
    return event if holds(auth, 'error:sensitive:read') else redact(event)


@project_errors_router.put('/{source}/{environment}/{error_id}/ticket')
async def link_project_error_ticket(
    org_slug: str,
    project_id: str,
    source: str,
    environment: str,
    error_id: ErrorId,
    data: ErrorTicketSet,
    org_id: organizations.MemberOrgId,
    db: graph.Pool,
    store: tickets.Store,
    reader: ErrorReader,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:create')),
    ],
) -> ErrorTicket:
    """Record the ticket of an error. Create the ticket first."""
    del reader
    if environment != 'all':
        await require_org_environments(db, org_slug, [environment])
    resolved = await _resolve(db, project_id, source)
    ticket = await store.set_error_link(
        org_id,
        data.ticket_id,
        project_id,
        resolved.integration_slug,
        environment,
        error_id,
        request_actor(auth),
    )
    if ticket is None:
        raise fastapi.HTTPException(
            status_code=422,
            detail={
                'error': 'ticket_not_found',
                'message': 'The organization does not have this ticket',
            },
        )
    return ErrorTicket(id=str(ticket['id']), key=ticket['short_id'])


# -- Organization page --------------------------------------------------


async def _bulk(
    org_slug: str,
    org_id: str,
    query: ErrorQuery,
    group: list[tuple[_Project, ResolvedCapability]],
) -> dict[str, ErrorList | Exception]:
    """The lists of the projects of one integration, by project id."""
    out: dict[str, ErrorList | Exception] = {}
    misses: list[tuple[PluginContext, str]] = []
    resolved = group[0][1]
    for project, binding in group:
        ctx = _context(binding, project, org_slug, org_id)
        key = _cache_key(ctx, query)
        cached = await _cache_get(key)
        if cached is None:
            misses.append((ctx, key))
        else:
            out[project.id] = cached[1]
    if not misses:
        return out
    try:
        # shortcut: one time limit for all projects of an integration; a
        # timeout loses all of them. Limit each call if that happens.
        results = await asyncio.wait_for(
            _handler(resolved).list_errors_bulk(
                [ctx for ctx, _ in misses], _credentials(resolved), query
            ),
            plugins.PLUGIN_TIMEOUT_SECONDS * 3,
        )
    except Exception as exc:  # noqa: BLE001
        results = {ctx.project_id: exc for ctx, _ in misses}
    for ctx, key in misses:
        result = results.get(ctx.project_id)
        if result is None:
            continue
        out[ctx.project_id] = result
        if isinstance(result, ErrorList):
            await _cache_put(key, result)
    return out


def _reason(exc: Exception) -> str:
    detail: typing.Any = _failure(exc).detail
    return str(detail['error'])


_DEPLOYS_WHERE: typing.LiteralString = (
    ' FROM operations_log FINAL WHERE is_deleted = 0 AND '  # noqa: S608
    + DEPLOYED_TO_ENVIRONMENT
    + ' AND organization_id = {org_id:String}'
    ' AND environment_slug IN {production:Array(String)}'
    ' AND project_id IN (SELECT project_id FROM project_ids)'
)


async def _production_deploys(
    org_id: str, rows: list[OrgErrorRow], project_ids: list[str]
) -> dict[str, datetime.datetime]:
    """Set ``started_after_deploy`` on ``rows``; return the last
    production deployment of each project."""
    if not project_ids:
        return {}
    params: dict[str, typing.Any] = {
        'org_id': org_id,
        'production': _PRODUCTION,
    }
    ids = [(i,) for i in project_ids]
    last = await clickhouse.query(
        'SELECT project_id, max(occurred_at) AS at'
        + _DEPLOYS_WHERE
        + ' GROUP BY project_id',
        params,
        project_ids=ids,
    )
    seen = [_utc(r.first_seen) for r in rows if r.first_seen]
    if seen:
        deploys: dict[str, list[datetime.datetime]] = {}
        for row in await clickhouse.query(
            'SELECT project_id, occurred_at'
            + _DEPLOYS_WHERE
            + ' AND occurred_at >= {since:DateTime64(3)}',
            {**params, 'since': min(seen) - _AFTER_DEPLOY},
            project_ids=ids,
        ):
            deploys.setdefault(str(row['project_id']), []).append(
                _utc(row['occurred_at'])
            )
        for error in rows:
            if first := error.first_seen:
                error.started_after_deploy = any(
                    datetime.timedelta() <= _utc(first) - at < _AFTER_DEPLOY
                    for at in deploys.get(error.project_id, [])
                )
    return {str(r['project_id']): _utc(r['at']) for r in last}


@org_errors_router.get('/')
async def list_org_errors(
    org_slug: str,
    org_id: organizations.MemberOrgId,
    db: graph.Pool,
    auth: ErrorReader,
    reader: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('project:read')),
    ],
    source: str | None = None,
    range: ErrorRange = '7d',
    status: Status = 'unresolved',
    environment: str | None = None,
    q: typing.Annotated[str | None, fastapi.Query(max_length=500)] = None,
    sort: ErrorSort = 'last_seen',
    direction: Direction = 'desc',
) -> OrgErrorsResponse:
    """The errors of all projects of the organization. ``rows`` are of
    one ``source`` (the first when not given); ``projects`` has the
    counts of each source.
    """
    del auth, reader
    await require_org_environments(db, org_slug, [environment])
    projects = {p.id: p for p in await _projects(db, org_slug)}
    bound = await resolve_projects_capabilities(
        db, org_slug, list(projects), 'errors'
    )
    groups: dict[str, list[tuple[_Project, ResolvedCapability]]] = {}
    for project_id, found in bound.items():
        for resolved in found:
            groups.setdefault(resolved.integration_slug, []).append(
                (projects[project_id], resolved)
            )
    sources = [
        ErrorSource(
            slug=slug,
            provider=group[0][1].plugin_slug,
            name=str(group[0][1].integration.get('name') or slug),
        )
        for slug, group in sorted(groups.items())
    ]
    if source and source not in groups:
        raise fastapi.HTTPException(
            status_code=404,
            detail={
                'error': 'not_connected',
                'message': f'No project uses the source {source!r}',
            },
        )
    selected = source or (sources[0].slug if sources else None)
    query = _query(range, status, environment, q, sort)
    lists = await asyncio.gather(
        *(_bulk(org_slug, org_id, query, groups[s.slug]) for s in sources)
    )

    rows: list[OrgErrorRow] = []
    counts: dict[str, dict[str, ErrorCounts]] = {}
    failed: list[FailedProject] = []
    mapped: set[str] = set()
    for item, results in zip(sources, lists, strict=True):
        for project_id, result in results.items():
            if isinstance(result, plugin_errors.PluginProjectNotMapped):
                continue
            project = projects[project_id]
            mapped.add(project_id)
            if isinstance(result, Exception):
                failed.append(
                    FailedProject(
                        project_id=project_id,
                        name=project.name,
                        reason=_reason(result),
                        source=item.slug,
                    )
                )
                continue
            counts.setdefault(project_id, {})[item.slug] = ErrorCounts(
                errors=len(result.errors)
                if result.total is None
                else result.total,
                events=sum(e.events for e in result.errors),
            )
            if item.slug == selected:
                rows.extend(
                    OrgErrorRow(
                        **error.model_dump(),
                        project_id=project_id,
                        project_name=project.name,
                        project_slug=project.slug,
                        team_name=project.team_name,
                    )
                    for error in result.errors
                )
    last = await _production_deploys(org_id, rows, sorted(mapped))
    return OrgErrorsResponse(
        sources=sources,
        source=selected,
        rows=_sorted(rows, sort, direction),
        projects=[
            OrgErrorProject(
                project_id=p.id,
                name=p.name,
                slug=p.slug,
                team_name=p.team_name,
                last_production_deploy=last.get(p.id),
                counts=counts.get(p.id, {}),
            )
            for p in sorted(projects.values(), key=lambda p: p.name.lower())
            if p.id in mapped
        ],
        failed=failed,
        without_provider=len(projects) - len(mapped),
        unconnected=[
            OrgErrorProject(
                project_id=p.id,
                name=p.name,
                slug=p.slug,
                team_name=p.team_name,
            )
            for p in sorted(projects.values(), key=lambda p: p.name.lower())
            if p.id not in mapped
        ],
    )
