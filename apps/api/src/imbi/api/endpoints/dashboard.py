"""Admin dashboard system-health status endpoint.

Probes the datastores in-process (PostgreSQL/AGE, ClickHouse, Valkey,
Iggy)
and the sibling HTTP services via their ``/status`` endpoints. Every
check runs concurrently with a short timeout so the endpoint never
blocks on a degraded dependency.
"""

import asyncio
import datetime
import logging
import time
import typing

import fastapi
import httpx
import pydantic

from imbi.api import settings, version
from imbi.api.auth import organizations, permissions
from imbi.api.endpoints import _local_time
from imbi.api.endpoints._helpers import DEPLOYED_TO_ENVIRONMENT
from imbi.common import clickhouse, graph, iggy, valkey

LOGGER = logging.getLogger(__name__)

dashboard_router = fastapi.APIRouter(prefix='/admin/dashboard', tags=['Admin'])
# Mounted under ``/organizations/{org_slug}/dashboard``.
dashboard_org_router = fastapi.APIRouter(tags=['Dashboard'])

# Per-check timeout, in seconds. Keeps the endpoint responsive even when
# a dependency is hung rather than cleanly down.
_CHECK_TIMEOUT = 2.0


class DatastoreStatus(pydantic.BaseModel):
    """Health of a single backing datastore."""

    name: str
    role: str
    status: typing.Literal['ok', 'error']
    latency_ms: float | None = None
    # Bytes on disk (Postgres/ClickHouse) or resident memory (Valkey,
    # which is in-memory). ``None`` when the size probe failed. For
    # ClickHouse this is the Imbi application database; ``total_bytes``
    # carries the whole-server footprint (incl. ``system.*``).
    size_bytes: int | None = None
    total_bytes: int | None = None
    detail: str | None = None


class ServiceStatus(pydantic.BaseModel):
    """Health of a single Imbi service."""

    name: str
    status: typing.Literal['up', 'down']
    version: str | None = None
    latency_ms: float | None = None
    detail: str | None = None


class DashboardStatus(pydantic.BaseModel):
    """Aggregate system-health snapshot for the admin dashboard."""

    checked_at: datetime.datetime
    datastores: list[DatastoreStatus]
    services: list[ServiceStatus]


class MetricSeries(pydantic.BaseModel):
    """A windowed count plus per-day counts (oldest day first)."""

    total: int
    daily: list[int]


class EnvironmentCount(pydantic.BaseModel):
    """Deployment count for one environment over the window."""

    slug: str
    count: int


class DashboardMetrics(pydantic.BaseModel):
    """7-day activity metrics with daily breakdowns for the tiles."""

    since: datetime.datetime
    deployments: MetricSeries
    releases: MetricSeries
    events: MetricSeries
    ops_log: MetricSeries
    pull_requests: MetricSeries
    deployments_by_environment: list[EnvironmentCount]


class IggyTopic(iggy.TopicStatus):
    """One Iggy topic and the sink group that consumes it."""

    # @TODO: Fill `stored_offset` and `lag` when Iggy can read a group
    # offset over HTTP (apache/iggy#4279) or the Python SDK exposes the
    # offset read (apache/iggy#3997). `lag` is `current_offset` minus
    # `stored_offset`. Until then they are always `None`.
    stored_offset: int | None = None
    lag: int | None = None


class IggyTopics(pydantic.BaseModel):
    """Per-topic Iggy state for the admin dashboard."""

    checked_at: datetime.datetime
    topics: list[IggyTopic]


def _ms(start: float) -> float:
    """Milliseconds elapsed since *start* (``time.perf_counter()``)."""
    return round((time.perf_counter() - start) * 1000, 1)


async def _postgres_size(db: graph.Graph) -> int | None:
    """Total on-disk size of the current PostgreSQL database, in bytes."""
    try:
        async with db.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT pg_database_size(current_database())'
            )
            row = await cursor.fetchone()
        return int(row[0]) if row and row[0] is not None else None
    except Exception as err:  # noqa: BLE001
        LOGGER.warning('PostgreSQL size probe failed: %s', err)
        return None


async def _check_postgres(db: graph.Graph) -> DatastoreStatus:
    """Round-trip a trivial Cypher query through AGE/PostgreSQL."""
    start = time.perf_counter()
    try:
        await asyncio.wait_for(db.execute('RETURN 1'), _CHECK_TIMEOUT)
    except Exception as err:  # noqa: BLE001
        LOGGER.warning('PostgreSQL health check failed: %s', err)
        return DatastoreStatus(
            name='PostgreSQL',
            role='Primary data',
            status='error',
            detail=str(err),
        )
    latency = _ms(start)
    # Size is best-effort; a timeout must not fail the (already-ok) check.
    try:
        size = await asyncio.wait_for(_postgres_size(db), _CHECK_TIMEOUT)
    except TimeoutError:
        LOGGER.warning('PostgreSQL size probe timed out')
        size = None
    return DatastoreStatus(
        name='PostgreSQL',
        role='Primary data',
        status='ok',
        latency_ms=latency,
        size_bytes=size,
    )


async def _check_clickhouse() -> DatastoreStatus:
    """Probe ClickHouse for the app-database and whole-server disk size.

    ``size`` is the active-part footprint of the connected (Imbi)
    database; ``total`` spans every database, including ``system.*``.
    """
    start = time.perf_counter()
    try:
        rows = await asyncio.wait_for(
            clickhouse.query(
                'SELECT'
                ' sumIf(bytes_on_disk, database = currentDatabase()) AS size,'
                ' sum(bytes_on_disk) AS total'
                ' FROM system.parts WHERE active'
            ),
            _CHECK_TIMEOUT,
        )
    except Exception as err:  # noqa: BLE001
        LOGGER.warning('ClickHouse health check failed: %s', err)
        return DatastoreStatus(
            name='ClickHouse',
            role='Timeseries data',
            status='error',
            detail=str(err),
        )
    row = rows[0] if rows else {}
    size_raw = row.get('size')
    total_raw = row.get('total')
    return DatastoreStatus(
        name='ClickHouse',
        role='Timeseries data',
        status='ok',
        latency_ms=_ms(start),
        size_bytes=int(size_raw) if size_raw is not None else None,
        total_bytes=int(total_raw) if total_raw is not None else None,
    )


async def _check_valkey() -> DatastoreStatus:
    """Read Valkey ``INFO memory`` for liveness and resident size."""
    start = time.perf_counter()
    try:
        client = valkey.get_client()
        info = await asyncio.wait_for(
            client.info('memory'),  # pyright: ignore[reportUnknownMemberType]
            _CHECK_TIMEOUT,
        )
    except Exception as err:  # noqa: BLE001
        LOGGER.warning('Valkey health check failed: %s', err)
        return DatastoreStatus(
            name='Valkey',
            role='Cache, Session, & Queues',
            status='error',
            detail=str(err),
        )
    mem = (
        typing.cast('dict[str, typing.Any]', info)
        if isinstance(info, dict)
        else {}
    )
    raw = mem.get('used_memory')
    size = int(raw) if raw is not None else None
    return DatastoreStatus(
        name='Valkey',
        role='Cache, Session, & Queues',
        status='ok',
        latency_ms=_ms(start),
        size_bytes=size,
    )


async def _check_iggy() -> DatastoreStatus:
    """Ping Iggy and total the bytes held by the topics Imbi publishes."""
    start = time.perf_counter()
    try:
        await asyncio.wait_for(iggy.ping(), _CHECK_TIMEOUT)
    except Exception as err:  # noqa: BLE001
        LOGGER.warning('Iggy health check failed: %s', err)
        return DatastoreStatus(
            name='Iggy',
            role='Event streaming',
            status='error',
            detail=str(err),
        )
    latency = _ms(start)
    # Size is best-effort; it must not fail the (already-ok) check.
    try:
        size = await asyncio.wait_for(iggy.stored_bytes(), _CHECK_TIMEOUT)
    except Exception as err:  # noqa: BLE001
        LOGGER.warning('Iggy size probe failed: %s', err)
        size = None
    return DatastoreStatus(
        name='Iggy',
        role='Event streaming',
        status='ok',
        latency_ms=latency,
        size_bytes=size,
    )


async def _check_service(
    client: httpx.AsyncClient, name: str, base_url: str
) -> ServiceStatus:
    """Probe a sibling service's ``/status`` endpoint for liveness."""
    if not base_url:
        return ServiceStatus(name=name, status='down', detail='not configured')
    start = time.perf_counter()
    try:
        response = await client.get(
            f'{base_url}/status', timeout=_CHECK_TIMEOUT
        )
        response.raise_for_status()
        payload = response.json()
    except Exception as err:  # noqa: BLE001
        LOGGER.warning('%s health check failed: %s', name, err)
        return ServiceStatus(
            name=name, status='down', latency_ms=_ms(start), detail=str(err)
        )
    return ServiceStatus(
        name=name,
        status='up',
        version=payload.get('version'),
        latency_ms=_ms(start),
    )


@dashboard_router.get('/status', response_model=DashboardStatus)
async def get_dashboard_status(
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('admin:dashboard:read')
        ),
    ],
) -> DashboardStatus:
    """Return a system-health snapshot of datastores and services."""
    internal = settings.get_internal_services()
    async with httpx.AsyncClient() as http_client:
        datastores, services = await asyncio.gather(
            asyncio.gather(
                _check_postgres(db),
                _check_clickhouse(),
                _check_valkey(),
                _check_iggy(),
            ),
            asyncio.gather(
                _check_service(
                    http_client, 'Assistant', internal.assistant_url
                ),
                _check_service(http_client, 'Gateway', internal.gateway_url),
                _check_service(http_client, 'MCP', internal.mcp_url),
                _check_service(
                    http_client, 'Scheduler', internal.scheduler_url
                ),
                _check_service(http_client, 'Slackbot', internal.slackbot_url),
                _check_service(
                    http_client, 'Workflows', internal.workflows_url
                ),
            ),
        )
    # The API is this process -- report its own version without an HTTP hop.
    api_status = ServiceStatus(
        name='API', status='up', version=version, latency_ms=0.0
    )
    return DashboardStatus(
        checked_at=datetime.datetime.now(datetime.UTC),
        datastores=list(datastores),
        services=[api_status, *services],
    )


# Reads one topic and one group per topic, all in flight together, so
# it gets more time than a single health check.
_IGGY_TOPICS_TIMEOUT = 5.0


@dashboard_router.get('/iggy', response_model=IggyTopics)
async def get_dashboard_iggy(
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('admin:dashboard:read')
        ),
    ],
) -> IggyTopics:
    """Return each Iggy topic with its sink group's members."""
    try:
        topics = await asyncio.wait_for(
            iggy.topic_status(), _IGGY_TOPICS_TIMEOUT
        )
    except Exception as err:
        LOGGER.warning('Iggy topic status failed: %s', err)
        raise fastapi.HTTPException(
            status_code=503, detail='Iggy topic status is unavailable'
        ) from err
    return IggyTopics(
        checked_at=datetime.datetime.now(datetime.UTC),
        topics=[IggyTopic(**topic.model_dump()) for topic in topics],
    )


_METRICS_WINDOW_DAYS = 7


def _build_series(
    rows: list[dict[str, typing.Any]], days: list[str]
) -> MetricSeries:
    """Align ``{day, c}`` ClickHouse rows onto the *days* grid."""
    counts: dict[str, int] = {}
    for row in rows:
        counts[str(row.get('day'))[:10]] = int(row.get('c') or 0)
    daily = [counts.get(day, 0) for day in days]
    return MetricSeries(total=sum(daily), daily=daily)


async def _active_project_ids(
    db: graph.Graph, org_ids: list[str]
) -> list[str]:
    """IDs of the projects of ``org_ids`` that are not archived."""
    query: typing.LiteralString = """
    MATCH (p:Project)-[:OWNED_BY]->(:Team)-[:BELONGS_TO]->(o:Organization)
    WHERE o.id IN {org_ids} AND coalesce(p.archived, false) = false
    RETURN p.id AS id
    """
    records = await db.execute(query, {'org_ids': org_ids}, ['id'])
    return [
        graph.parse_agtype(r['id'])
        for r in records
        if graph.parse_agtype(r['id'])
    ]


async def _activity_metrics(
    db: graph.Graph,
    zone: _local_time.LocalZone,
    org_ids: list[str],
    env_org_ids: set[str],
) -> DashboardMetrics:
    """Count 7 days of activity of ``org_ids``, per day in ``zone``.

    The pull request series skips drafts and archived projects. The
    per-environment rollup counts only the deploys of ``env_org_ids``.
    """
    today = datetime.datetime.now(zone).date()
    start_date = today - datetime.timedelta(days=_METRICS_WINDOW_DAYS - 1)
    since = datetime.datetime.combine(start_date, datetime.time.min, zone)
    days = [
        (start_date + datetime.timedelta(days=offset)).isoformat()
        for offset in range(_METRICS_WINDOW_DAYS)
    ]
    params: dict[str, typing.Any] = {
        'since': since,
        'tz': zone.key,
        'org_ids': org_ids,
    }
    # One scan of the (FINAL, merge-on-read) deploy rows yields both the
    # per-day series and the per-environment rollup.
    deploys, releases, events, ops, prs = await asyncio.gather(
        clickhouse.query(
            'SELECT toDate(occurred_at, {tz:String}) AS day,'  # noqa: S608
            ' organization_id AS org_id, environment_slug AS slug,'
            ' count() AS c'
            ' FROM operations_log FINAL'
            ' WHERE is_deleted = 0 AND '
            + DEPLOYED_TO_ENVIRONMENT
            + ' AND organization_id IN {org_ids:Array(String)}'
            ' AND occurred_at >= {since:DateTime64(3)}'
            ' GROUP BY day, organization_id, environment_slug',
            params,
        ),
        # A library writes a 'Released' row for each release action, so
        # count each (project, version) once, on the day of its first
        # action. A blocker delete is not a release: any project writes
        # one.
        # ponytail: scans all time to find the first action; store a
        # first-release timestamp if operations_log grows large.
        clickhouse.query(
            'SELECT toDate(first, {tz:String}) AS day, count() AS c'
            ' FROM (SELECT min(occurred_at) AS first'
            ' FROM operations_log FINAL'
            " WHERE is_deleted = 0 AND entry_type = 'Released'"
            " AND JSONExtractString(description, 'action')"
            " != 'blocker-deleted'"
            ' AND organization_id IN {org_ids:Array(String)}'
            ' GROUP BY project_id, version'
            ' HAVING first >= {since:DateTime64(3)})'
            ' GROUP BY day',
            params,
        ),
        clickhouse.query(
            'SELECT toDate(recorded_at, {tz:String}) AS day, count() AS c'
            ' FROM events'
            ' WHERE organization_id IN {org_ids:Array(String)}'
            ' AND recorded_at >= {since:DateTime64(3)}'
            ' GROUP BY day',
            params,
        ),
        clickhouse.query(
            'SELECT toDate(occurred_at, {tz:String}) AS day, count() AS c'
            ' FROM operations_log FINAL'
            ' WHERE is_deleted = 0'
            ' AND organization_id IN {org_ids:Array(String)}'
            ' AND occurred_at >= {since:DateTime64(3)}'
            ' GROUP BY day',
            params,
        ),
        clickhouse.query(
            'SELECT toDate(created_at, {tz:String}) AS day, count() AS c'
            ' FROM pull_requests FINAL'
            ' WHERE created_at >= {since:DateTime64(3)}'
            ' AND NOT draft'
            ' AND organization_id IN {org_ids:Array(String)}'
            ' AND project_id IN (SELECT project_id FROM project_ids)'
            ' GROUP BY day',
            params,
            project_ids=await _active_project_ids(db, params['org_ids']),
        ),
    )
    deploys_by_day: dict[str, int] = {}
    by_env: dict[str, int] = {}
    for row in deploys:
        count = int(row.get('c') or 0)
        day = str(row.get('day'))[:10]
        deploys_by_day[day] = deploys_by_day.get(day, 0) + count
        if row.get('org_id') in env_org_ids:
            slug = str(row['slug'])
            by_env[slug] = by_env.get(slug, 0) + count
    deploys_daily = [deploys_by_day.get(day, 0) for day in days]
    environments = [
        EnvironmentCount(slug=slug, count=count)
        for slug, count in sorted(
            by_env.items(), key=lambda item: item[1], reverse=True
        )
    ]
    return DashboardMetrics(
        since=since,
        deployments=MetricSeries(
            total=sum(deploys_daily), daily=deploys_daily
        ),
        releases=_build_series(releases, days),
        events=_build_series(events, days),
        ops_log=_build_series(ops, days),
        pull_requests=_build_series(prs, days),
        deployments_by_environment=environments,
    )


@dashboard_router.get('/metrics', response_model=DashboardMetrics)
async def get_dashboard_metrics(
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('admin:dashboard:read')
        ),
    ],
    zone: _local_time.LocalZone,
    org: str | None = None,
) -> DashboardMetrics:
    """Return 7-day activity metrics with per-day counts for the tiles.

    The days are calendar days in the requester's ``tz``.  ``org``
    limits the per-environment rollup to one of the caller's
    organizations; the series always cover all of them.
    """
    orgs = await permissions.member_organizations(db, auth)
    # An ``org`` that the caller is not a member of has no id here, so
    # it matches no row.
    env_org_ids: set[str] = set(orgs.values())
    if org:
        env_org_ids = {orgs[org]} if org in orgs else set()
    return await _activity_metrics(db, zone, list(orgs.values()), env_org_ids)


@dashboard_org_router.get('/metrics', response_model=DashboardMetrics)
async def get_org_dashboard_metrics(
    db: graph.Pool,
    org_id: organizations.MemberOrgId,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('project:read')),
    ],
    zone: _local_time.LocalZone,
) -> DashboardMetrics:
    """Return 7-day activity metrics of one organization for the tiles.

    The days are calendar days in the requester's ``tz``.
    """
    return await _activity_metrics(db, zone, [org_id], {org_id})
