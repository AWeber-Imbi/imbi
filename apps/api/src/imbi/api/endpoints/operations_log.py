"""Operations log CRUD endpoints.

The plugin templates are on the top-level ``operations_log_router``.
The create, reads, updates, and deletes are on
``operations_log_org_router``, mounted under
``/organizations/{org_slug}``, and see only the rows whose
``organization_id`` is that organization. The project-scoped list is on
``operations_log_project_router``, mounted under
``/organizations/{org_slug}/projects/{project_id}``.

All reads use ``FINAL`` plus ``WHERE is_deleted = 0`` so that the
``ReplacingMergeTree`` dedupes to the latest version and tombstones
are hidden.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import typing

import fastapi
import fastapi.encoders
import fastapi.responses
import nanoid
import pydantic

from imbi.api.auth import organizations, permissions
from imbi.api.endpoints import _feed, _local_time
from imbi.api.endpoints._helpers import (
    DEPLOYED_TO_ENVIRONMENT,
    HAS_ENVIRONMENT,
)
from imbi.api.endpoints._pagination import (
    build_link_header,
    decode_cursor,
    encode_cursor,
    parse_iso,
)
from imbi.common import clickhouse, graph, iggy, models
from imbi.common import patch as json_patch
from imbi.common.plugins import OpsLogTemplate
from imbi.common.plugins.base import DeploymentEventStatus
from imbi.common.plugins.registry import list_plugins

LOGGER = logging.getLogger(__name__)

operations_log_router = fastapi.APIRouter(
    prefix='/operations-log', tags=['Operations Log']
)
operations_log_org_router = fastapi.APIRouter(
    tags=['Operations Log'],
)
operations_log_project_router = fastapi.APIRouter(tags=['Operations Log'])

READONLY_PATHS: frozenset[str] = frozenset(
    [
        '/id',
        '/project_id',
        '/occurred_at',
        '/recorded_at',
        '/recorded_by',
        '/row_version',
        '/is_deleted',
        '/organization_id',
    ]
)

DEFAULT_LIMIT: int = 50
MAX_LIMIT: int = 500


# Aggregate counts for the list-endpoint envelope. Computed once for
# the full filter universe (not paged) so the UI summary tiles stay
# accurate even when the client only loads a single page.
class OperationLogMetrics(pydantic.BaseModel):
    event_count: int
    deploys: int
    projects: int
    environments: int
    team_members: int
    deploys_by_environment: dict[str, int]


class EnvironmentDeploySeries(pydantic.BaseModel):
    """Deploys to one environment, per day (oldest day first)."""

    slug: str
    total: int
    daily: list[int]


class DeploymentMetrics(pydantic.BaseModel):
    """Per-day deploy counts of one organization, by environment."""

    since: datetime.datetime
    days: list[datetime.date]
    environments: list[EnvironmentDeploySeries]


class OperationLogListResponse(pydantic.BaseModel):
    metrics: OperationLogMetrics | None = None
    data: list[OperationLogResponse]


# Mirror of ``OperationLog`` without internal bookkeeping fields
# (``row_version``, ``is_deleted``). Declared as the ``response_model``
# so the OpenAPI schema reflects what clients actually receive.
class OperationLogResponse(pydantic.BaseModel):
    """Public projection of an OperationLog entry."""

    id: str
    occurred_at: datetime.datetime
    recorded_at: datetime.datetime
    recorded_by: str
    performed_by: str | None = None
    completed_at: datetime.datetime | None = None
    project_id: str
    project_slug: str
    environment_slug: str
    entry_type: models.OPSLOG_ENTRY_TYPES
    description: str
    link: str | None = None
    notes: str | None = None
    ticket_slug: str | None = None
    version: str | None = None
    plugin_slug: str = ''


class OperationLogFeedEntry(pydantic.BaseModel):
    """The latest state of an entry. It has no text that a person wrote;
    read the entry for that."""

    id: str
    #: The time of its last write, in microseconds. An entry that changes is
    #: in the feed again, with a new revision.
    revision: int
    entry_type: models.OPSLOG_ENTRY_TYPES
    project_id: str
    #: Empty when the stored value is not an identifier.
    project_slug: str
    environment_slug: str
    version: str | None = None
    #: The status of the deployment, when the entry records one.
    status: DeploymentEventStatus | None = None
    completed_at: datetime.datetime | None = None


_TIMESTAMP_FIELDS: frozenset[str] = frozenset(
    {'occurred_at', 'recorded_at', 'completed_at'}
)


def _row_to_response(row: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """Strip internal bookkeeping columns before returning to the client.

    ClickHouse DateTime64 values come back as naive ``datetime`` objects
    even though they are stored as UTC. Attach ``tzinfo=UTC`` so that the
    JSON serializer emits an offset (``...Z``/``+00:00``) and clients can
    parse unambiguously.
    """
    out: dict[str, typing.Any] = {}
    for k, v in row.items():
        if k in {'_row_version', 'row_version', 'is_deleted'}:
            continue
        if (
            k in _TIMESTAMP_FIELDS
            and isinstance(v, datetime.datetime)
            and v.tzinfo is None
        ):
            v = v.replace(tzinfo=datetime.UTC)
        out[k] = v
    return out


def _model_to_row(entry: models.OperationLog) -> dict[str, typing.Any]:
    """Build the ClickHouse row dict from a validated model.

    Uses by_alias=True so the ``_row_version`` column name is emitted
    instead of the Python field name ``row_version``. ``is_deleted`` is
    coerced to UInt8 (0/1) for the ClickHouse UInt8 column.
    """
    dumped = entry.model_dump(by_alias=True, mode='python')
    dumped['is_deleted'] = 1 if entry.is_deleted else 0
    return dumped


#: One poll interval of the ClickHouse sink. A row published moments
#: ago is not readable until the sink has drained it, so a read that
#: expects it waits this long once before concluding it is absent.
SINK_POLL_INTERVAL_SECONDS: typing.Final[float] = 0.25


async def _insert_row(row: dict[str, typing.Any], topic: str = 'api') -> None:
    """Publish a single ``operations_log`` row to the Iggy stream.

    The row is a column-name mapping, so it goes through
    ``publish_rows``; the ``_row_version`` alias is already rendered.
    """
    await iggy.publish_rows('operations_log', topic, [row])


def _with_status(description: str, status: str) -> str:
    """Add ``status`` to a JSON-object description, else keep it."""
    try:
        payload = json.loads(description)
    except ValueError:
        return description
    if not isinstance(payload, dict):
        return description
    payload['status'] = status
    return json.dumps(payload, sort_keys=True)


_BY_EXTERNAL_RUN_SQL: typing.Final[str] = (
    'SELECT * FROM operations_log FINAL '
    'WHERE external_run_id = {run_id:String} '
    'AND project_id = {project_id:String} '
    'AND completed_at IS NULL AND is_deleted = 0 '
    'ORDER BY _row_version DESC LIMIT 1'
)

# The latest completed row of a run, for a later terminal report that
# changes how the run ended (for example success, then rolled_back).
_COMPLETED_BY_EXTERNAL_RUN_SQL: typing.Final[str] = (
    'SELECT * FROM operations_log FINAL '
    'WHERE external_run_id = {run_id:String} '
    'AND project_id = {project_id:String} '
    'AND completed_at IS NOT NULL AND is_deleted = 0 '
    'ORDER BY completed_at DESC, _row_version DESC LIMIT 1'
)


async def complete_opslog_entry(
    external_run_id: str,
    completed_at: datetime.datetime,
    project_id: str,
    status: str | None = None,
) -> bool:
    """Mark the opslog entry of ``project_id`` for ``external_run_id``
    as completed. The project keeps a caller from completing another
    project's entry (of another organization too) with its run id.

    ``status`` is the terminal deployment status (``success``,
    ``failed``, ``rolled_back``). The row has no status column, so it
    goes into the JSON ``description`` of a deployment audit row, where
    the Recent Deployments card reads it. A free-text description is
    left as it is. When the run has no open row, a ``status`` replaces
    the status of its latest completed row, and ``completed_at`` stays.

    Looks up the latest in-progress row by ``external_run_id``, then
    re-publishes it with ``completed_at`` set and a bumped ``_row_version``
    so ReplacingMergeTree converges to the completed state.  Returns
    ``True`` when an entry was found and written, ``False`` otherwise.
    Silently no-ops when the entry is already completed or missing.

    The open row reaches ClickHouse through the sink, so when the lookup
    finds nothing it is retried once after one poll interval before the
    entry is treated as missing. The start and the completion are
    normally seconds to minutes apart, so the retry is a safety net.
    """
    args = {'run_id': external_run_id, 'project_id': project_id}
    rows = await clickhouse.client.Clickhouse.get_instance().query(
        _BY_EXTERNAL_RUN_SQL, args
    )
    if not rows:
        await asyncio.sleep(SINK_POLL_INTERVAL_SECONDS)
        rows = await clickhouse.client.Clickhouse.get_instance().query(
            _BY_EXTERNAL_RUN_SQL, args
        )
    if not rows and status is not None:
        rows = await clickhouse.client.Clickhouse.get_instance().query(
            _COMPLETED_BY_EXTERNAL_RUN_SQL, args
        )
        if rows:
            completed_at = rows[0]['completed_at']
    if not rows:
        LOGGER.debug(
            'complete_opslog_entry: no open entry for external_run_id=%s',
            external_run_id,
        )
        return False
    row = dict(rows[0])
    row['completed_at'] = completed_at
    if status is not None:
        row['description'] = _with_status(str(row['description']), status)
    row['_row_version'] = next_row_version(int(row['_row_version']))
    await _insert_row(row, 'deployments')
    return True


async def _check_ticket(
    db: graph.Pool, org_id: str, entry: models.OperationLog
) -> None:
    """Refuse an entry that has no ticket when its organization requires
    a ticket for the entry type (``opslog_ticket_required``).

    Raises:
        400: The entry needs a ticket.

    """
    if (entry.ticket_slug or '').strip():
        return
    records = await db.execute(
        'MATCH (o:Organization {{id: {org_id}}})'
        ' RETURN o.opslog_ticket_required AS types',
        {'org_id': org_id},
        columns=['types'],
    )
    required: list[str] = (
        graph.parse_agtype(records[0]['types']) if records else None
    ) or []
    if entry.entry_type in required:
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'A {entry.entry_type} entry requires a ticket',
        )


@operations_log_org_router.post(
    '/',
    status_code=201,
    response_model=OperationLogResponse,
)
async def create_operation_log(
    org_slug: str,
    org_id: organizations.MemberOrgId,
    data: dict[str, typing.Any],
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('operations_log:create'),
        ),
    ],
    db: graph.Pool,
) -> dict[str, typing.Any]:
    """Create an operations log entry for a project of the
    organization.

    Raises:
        400: The entry is not valid, or it has no ticket and the
            organization requires a ticket for its entry type.
        403: The caller is not a member of the organization, or does
            not have ``operations_log:create`` in it.
        404: The project is not in the organization.
    """
    payload = dict(data)
    for server_field in (
        'id',
        'recorded_at',
        'recorded_by',
        '_row_version',
        'row_version',
        'is_deleted',
        'organization_id',
    ):
        payload.pop(server_field, None)

    try:
        entry = models.OperationLog(
            id=nanoid.generate(),
            recorded_at=datetime.datetime.now(datetime.UTC),
            recorded_by=auth.principal_name,
            **payload,
        )
    except pydantic.ValidationError as e:
        LOGGER.warning(
            'Validation error creating opslog entry on fields=%s',
            [tuple(err['loc']) for err in e.errors()],
        )
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Validation error: {e.errors()}',
        ) from e

    await organizations.member_project_org_id(
        org_slug, entry.project_id, db, org_id
    )
    entry.organization_id = org_id
    await _check_ticket(db, org_id, entry)

    if entry.performed_by is None:
        entry.performed_by = entry.recorded_by

    row = _model_to_row(entry)
    await _insert_row(row)
    return _row_to_response(row)


_SINGLE_ENTRY_SQL: typing.Final[str] = (
    'SELECT * FROM operations_log FINAL '
    'WHERE id = {id:String} AND organization_id = {org_id:String} '
    'AND is_deleted = 0 LIMIT 1'
)


async def _fetch_current(entry_id: str, org_id: str) -> dict[str, typing.Any]:
    """Fetch the current (non-deleted) row of an entry of ``org_id``.

    Raises:
        404: No such entry in the organization.

    """
    rows = await clickhouse.query(
        _SINGLE_ENTRY_SQL, {'id': entry_id, 'org_id': org_id}
    )
    if not rows:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Operations log entry {entry_id!r} not found',
        )
    return rows[0]


_row_version_last: int = 0


def next_row_version(current_version: int) -> int:
    """Return a strictly-increasing ``_row_version`` value.

    ClickHouse ``ReplacingMergeTree`` requires the version column to
    strictly increase per key to guarantee deterministic last-write-wins
    replacement. We combine millisecond-precision wall time with a
    process-wide monotonic guard so two writers observing the same
    ``current_version`` in the same millisecond still produce distinct,
    strictly-increasing versions; the result is also kept greater than
    ``current_version`` to remain safe against any older/current values
    already in ClickHouse.
    """
    global _row_version_last
    now_ms = int(datetime.datetime.now(datetime.UTC).timestamp() * 1000)
    candidate = max(now_ms, _row_version_last + 1, current_version + 1)
    _row_version_last = candidate
    return candidate


_FILTER_FIELDS: tuple[str, ...] = (
    'organization_id',
    'project_id',
    'project_slug',
    'environment_slug',
    'entry_type',
    'ticket_slug',
    'performed_by',
)


async def _compute_metrics(
    filter_sql: str, filter_params: dict[str, typing.Any]
) -> OperationLogMetrics:
    """Run aggregate queries for the summary tiles.

    `filter_sql` is the WHERE-clause body (without `WHERE`) shared with the
    list query; `filter_params` supplies its placeholders.
    """
    totals_sql: str = (
        'SELECT '  # noqa: S608
        'count() AS event_count, '
        f'countIf({DEPLOYED_TO_ENVIRONMENT}) AS deploys, '
        'uniqExact(project_slug) AS projects, '
        "uniqExactIf(environment_slug, environment_slug != '')"
        ' AS environments, '
        'uniqExact(performed_by) AS team_members '
        'FROM operations_log FINAL WHERE '
    ) + filter_sql
    env_sql: str = (
        'SELECT environment_slug, count() AS c '
        'FROM operations_log FINAL WHERE '
        + filter_sql
        + " AND entry_type = 'Deployed' "
        'GROUP BY environment_slug'
    )
    totals_rows = await clickhouse.query(totals_sql, filter_params)
    env_rows = await clickhouse.query(env_sql, filter_params)
    totals = totals_rows[0] if totals_rows else {}
    deploys_by_env = {
        str(row['environment_slug']): int(row['c'])
        for row in env_rows
        if row.get('environment_slug')
    }
    return OperationLogMetrics(
        event_count=int(totals.get('event_count', 0) or 0),
        deploys=int(totals.get('deploys', 0) or 0),
        projects=int(totals.get('projects', 0) or 0),
        environments=int(totals.get('environments', 0) or 0),
        team_members=int(totals.get('team_members', 0) or 0),
        deploys_by_environment=deploys_by_env,
    )


async def _list_impl(
    *,
    request: fastapi.Request,
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    forced_filters: dict[str, str] | None = None,
    query_filters: dict[str, str | None] | None = None,
    since: str | None = None,
    until: str | None = None,
    has_environment: bool = False,
    include_metrics: bool = True,
) -> fastapi.Response:
    """Core implementation for listing operations log entries.

    ``forced_filters`` are applied unconditionally (e.g. project_id from the
    URL path). ``query_filters`` come from query-string parameters and are
    applied only when non-None. ``has_environment`` keeps only the entries
    that name an environment. ``include_metrics=False`` skips the metrics
    aggregates of the first page.
    """
    if limit < 1 or limit > MAX_LIMIT:
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'limit must be 1..{MAX_LIMIT}',
        )

    clauses: list[str] = ['is_deleted = 0']
    params: dict[str, typing.Any] = {}

    all_filters: dict[str, str | None] = {
        **(query_filters or {}),
        **(forced_filters or {}),
    }

    for field in _FILTER_FIELDS:
        value = all_filters.get(field)
        if value is not None:
            clauses.append(f'{field} = {{{field}:String}}')
            params[field] = value
    if has_environment:
        clauses.append(HAS_ENVIRONMENT)

    if since is not None:
        params['since'] = parse_iso(since, 'since')
        clauses.append('occurred_at >= {since:DateTime64(3)}')
    if until is not None:
        params['until'] = parse_iso(until, 'until')
        clauses.append('occurred_at < {until:DateTime64(3)}')

    # Pre-cursor clause set is also what feeds the /metrics aggregate so
    # the summary reflects the full filter universe, not the current page.
    metrics_clauses = list(clauses)
    metrics_params = dict(params)

    if cursor is not None:
        decoded = decode_cursor(cursor)
        if decoded is None:
            raise fastapi.HTTPException(
                status_code=400, detail='Invalid cursor'
            )
        cursor_ts, cursor_id = decoded
        params['cursor_ts'] = cursor_ts
        params['cursor_id'] = cursor_id
        clauses.append(
            '(occurred_at, id) < '
            '({cursor_ts:DateTime64(3)}, {cursor_id:String})'
        )

    where = ' AND '.join(clauses)
    params['row_limit'] = limit + 1
    # operations_log is sorted by ``(project_id, id)``, so ordering by
    # ``occurred_at`` can't short-circuit the LIMIT against the sort key.
    # ``SELECT * ... FINAL`` therefore reads and merges *every* column --
    # including the unbounded ``description``/``notes`` text -- for the
    # entire filter universe before sorting and discarding all but the
    # page, exhausting ClickHouse memory. Select the page's keys first
    # using only the light ``(occurred_at, id)`` columns (FINAL kept so
    # dedup/tombstone hiding is honored), then read the heavy columns
    # FINAL for just those rows.
    sql: str = (
        'SELECT * FROM operations_log FINAL '  # noqa: S608
        'WHERE (occurred_at, id) IN ('
        'SELECT occurred_at, id FROM operations_log FINAL WHERE '
        + where
        + ' ORDER BY occurred_at DESC, id DESC LIMIT {row_limit:UInt32})'
        ' ORDER BY occurred_at DESC, id DESC'
    )

    rows = await clickhouse.query(sql, params)
    next_cursor: str | None = None
    if len(rows) > limit:
        rows.pop()
        last = rows[-1]
        next_cursor = encode_cursor(last['occurred_at'], last['id'])

    # Only compute metrics on the first page (no cursor) — the client
    # stores them once and paginates through ``data`` afterward.
    metrics: OperationLogMetrics | None = None
    if cursor is None and include_metrics:
        metrics = await _compute_metrics(
            ' AND '.join(metrics_clauses), metrics_params
        )

    body = {
        'metrics': (
            metrics.model_dump(mode='json') if metrics is not None else None
        ),
        'data': [_row_to_response(r) for r in rows],
    }
    response = fastapi.responses.JSONResponse(
        fastapi.encoders.jsonable_encoder(body)
    )
    response.headers['Link'] = build_link_header(request, next_cursor)
    return response


class PluginOpsLogTemplate(pydantic.BaseModel):
    """One plugin's set of ops-log templates as exposed to the UI."""

    slug: str
    name: str
    templates: dict[str, OpsLogTemplate] = {}


class PluginOpsLogTemplatesResponse(pydantic.BaseModel):
    plugins: list[PluginOpsLogTemplate]


@operations_log_router.get(
    '/plugin-templates',
    response_model=PluginOpsLogTemplatesResponse,
)
async def list_plugin_ops_log_templates(
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('operations_log:read'),
        ),
    ],
) -> PluginOpsLogTemplatesResponse:
    """Return every registered plugin's ops-log render templates.

    The UI fetches this once per session and applies templates by
    ``(plugin_slug, action)`` to format rows in the operations log
    and recent-activity views.  Plugins without ``ops_log_templates``
    declared simply emit an empty ``templates`` dict.
    """
    _ = auth
    return PluginOpsLogTemplatesResponse(
        plugins=[
            PluginOpsLogTemplate(
                slug=entry.manifest.slug,
                name=entry.manifest.name,
                templates=dict(entry.manifest.ops_log_templates or {}),
            )
            for entry in list_plugins()
        ]
    )


@operations_log_org_router.get(
    '/',
    response_model=OperationLogListResponse,
)
async def list_operation_logs(
    request: fastapi.Request,
    org_id: organizations.MemberOrgId,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('operations_log:read'),
        ),
    ],
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    project_id: str | None = None,
    project_slug: str | None = None,
    environment_slug: str | None = None,
    entry_type: str | None = None,
    ticket_slug: str | None = None,
    performed_by: str | None = None,
    since: str | None = None,
    until: str | None = None,
    has_environment: bool = False,
    include_metrics: bool = True,
) -> fastapi.Response:
    """List the operations log entries of the organization (newest
    first, keyset paginated). Set ``has_environment`` to keep only the
    entries that name an environment. Set ``include_metrics`` to false
    to get no ``metrics`` (they are an aggregate of all the matching
    entries)."""
    return await _list_impl(
        request=request,
        limit=limit,
        cursor=cursor,
        forced_filters={'organization_id': org_id},
        query_filters={
            'project_id': project_id,
            'project_slug': project_slug,
            'environment_slug': environment_slug,
            'entry_type': entry_type,
            'ticket_slug': ticket_slug,
            'performed_by': performed_by,
        },
        since=since,
        until=until,
        has_environment=has_environment,
        include_metrics=include_metrics,
    )


#: ``position`` is when a row was written, in microseconds. A new entry
#: has ``_row_version`` 1 and a changed entry has the time of the change
#: in milliseconds, so it is the later of that and ``recorded_at``.
#:
#: A write more than 7 days after the operation is history, such as a
#: backfill or a repair by a maintenance job, so it is not in the feed.
#: That also lets ClickHouse skip the older partitions.
#:
#: The caller that makes an entry can put any text in its slugs, version,
#: and description, so only an identifier or a known status comes out.
#: The filters use ``entry.`` to compare the stored value.
_FEED_SQL: typing.Final[str] = """
WITH 1000 * greatest(toUnixTimestamp64Milli(recorded_at),
                     toInt64(_row_version)) AS position
SELECT id, position, position AS revision, id AS tie, entry_type,
       project_id, completed_at,
       if(match(entry.project_slug, {identifier:String}),
          toString(entry.project_slug), '') AS project_slug,
       if(match(entry.environment_slug, {identifier:String}),
          toString(entry.environment_slug), '') AS environment_slug,
       if(match(ifNull(entry.version, ''), {identifier:String}),
          entry.version, NULL) AS version,
       JSONExtractString(description, 'status') AS stored_status,
       if(has({statuses:Array(String)}, stored_status),
          stored_status, NULL) AS status
FROM operations_log AS entry FINAL
WHERE organization_id = {organization_id:String}
  AND is_deleted = 0
  AND occurred_at >= fromUnixTimestamp64Micro(
      {after_position:Int64}, 'UTC') - INTERVAL 7 DAY
  AND fromUnixTimestamp64Micro(position, 'UTC')
      <= occurred_at + INTERVAL 7 DAY
  AND (position, id) > ({after_position:Int64}, {after_tie:String})
  AND position <= {until_position:Int64}
  AND ({project_slug:String} = ''
       OR entry.project_slug = {project_slug:String})
  AND ({environment_slug:String} = ''
       OR entry.environment_slug = {environment_slug:String})
  AND ({entry_type:String} = '' OR entry_type = {entry_type:String})
ORDER BY position, id
LIMIT {row_limit:UInt32}
"""

#: One word, such as a slug, a tag, or a commit.
_IDENTIFIER = r'^[A-Za-z0-9._+@/:-]{1,128}$'


@operations_log_org_router.get(
    '/feed',
    response_model=_feed.FeedPage[OperationLogFeedEntry],
    openapi_extra={'x-imbi-ai-tool': False},
)
async def read_operation_log_feed(
    org_id: organizations.MemberOrgId,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('operations_log:read'),
        ),
    ],
    after: str | None = None,
    since: str | None = None,
    project_slug: str | None = None,
    environment_slug: str | None = None,
    entry_type: str | None = None,
    limit: _feed.Limit = 100,
) -> dict[str, typing.Any]:
    """Read the operations log of the organization in the order of its
    writes, oldest first.

    With no ``after`` the page has no entries and the current position.
    Give ``cursor`` as ``after`` to read the writes that come later.
    ``since`` is the earliest write to read. An entry that changes, such
    as a deployment that completes, is in the feed again with a new
    ``revision``. An entry that changes two times between two reads is in
    it one time, as it is now. A write is in the feed about 10 seconds
    after it happens. A write more than 7 days after ``occurred_at`` is
    not. Delivery is best effort: a write that reaches the log late,
    after the cursor moved past its time, is not in the feed.

    Raises:
        400: ``after`` or ``since`` is not valid.
        403: The caller is not a member of the org.

    """
    page = await _feed.read(
        _FEED_SQL,
        {
            'organization_id': org_id,
            'project_slug': project_slug or '',
            'environment_slug': environment_slug or '',
            'entry_type': entry_type or '',
            'identifier': _IDENTIFIER,
            'statuses': list(typing.get_args(DeploymentEventStatus)),
        },
        after=after,
        since=since,
        limit=limit,
    )
    page['data'] = [_row_to_response(row) for row in page['data']]
    return page


@operations_log_org_router.get('/deployment-metrics')
async def get_deployment_metrics(
    org_id: organizations.MemberOrgId,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('operations_log:read'),
        ),
    ],
    zone: _local_time.LocalZone,
    days: typing.Annotated[int, fastapi.Query(ge=1, le=90)] = 7,
) -> DeploymentMetrics:
    """Count the deploys of the organization per day and environment
    over the last ``days`` calendar days in the requester's ``tz``.
    Environments are sorted by total, most first."""
    start = datetime.datetime.now(zone).date() - datetime.timedelta(
        days=days - 1
    )
    since = datetime.datetime.combine(start, datetime.time.min, zone)
    grid = [start + datetime.timedelta(days=n) for n in range(days)]
    rows = await clickhouse.query(
        'SELECT toDate(occurred_at, {tz:String}) AS day,'  # noqa: S608
        ' environment_slug AS slug, count() AS c'
        ' FROM operations_log FINAL'
        ' WHERE is_deleted = 0 AND '
        + DEPLOYED_TO_ENVIRONMENT
        + ' AND organization_id = {org_id:String}'
        ' AND occurred_at >= {since:DateTime64(3)}'
        ' GROUP BY day, environment_slug',
        {'tz': zone.key, 'org_id': org_id, 'since': since},
    )
    counts: dict[str, dict[str, int]] = {}
    for row in rows:
        by_day = counts.setdefault(str(row['slug']), {})
        by_day[str(row['day'])[:10]] = int(row.get('c') or 0)
    # The total counts only the days of the grid: a row dated after
    # today is not in a bar, so it is not in the total either.
    series: list[EnvironmentDeploySeries] = []
    for slug, by_day in counts.items():
        daily = [by_day.get(day.isoformat(), 0) for day in grid]
        if any(daily):
            series.append(
                EnvironmentDeploySeries(
                    slug=slug, total=sum(daily), daily=daily
                )
            )
    series.sort(key=lambda item: item.total, reverse=True)
    return DeploymentMetrics(since=since, days=grid, environments=series)


@operations_log_project_router.get(
    '/',
    response_model=OperationLogListResponse,
)
async def list_project_operation_logs(
    request: fastapi.Request,
    org_slug: str,
    project_id: str,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('operations_log:read'),
        ),
    ],
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    environment_slug: str | None = None,
    entry_type: str | None = None,
    ticket_slug: str | None = None,
    performed_by: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> fastapi.Response:
    """List operations log entries for a specific project."""
    del org_slug
    return await _list_impl(
        request=request,
        limit=limit,
        cursor=cursor,
        forced_filters={'project_id': project_id},
        query_filters={
            'environment_slug': environment_slug,
            'entry_type': entry_type,
            'ticket_slug': ticket_slug,
            'performed_by': performed_by,
        },
        since=since,
        until=until,
    )


@operations_log_org_router.get(
    '/{entry_id}',
    response_model=OperationLogResponse,
)
async def get_operation_log(
    entry_id: str,
    org_id: organizations.MemberOrgId,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('operations_log:read'),
        ),
    ],
) -> dict[str, typing.Any]:
    """Get a single operations log entry of the organization."""
    return _row_to_response(await _fetch_current(entry_id, org_id))


@operations_log_org_router.patch(
    '/{entry_id}',
    response_model=OperationLogResponse,
)
async def patch_operation_log(
    entry_id: str,
    org_id: organizations.MemberOrgId,
    operations: list[json_patch.PatchOperation],
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('operations_log:update'),
        ),
    ],
    db: graph.Pool,
) -> dict[str, typing.Any]:
    """Apply a JSON Patch to an operations log entry of the
    organization.

    Raises:
        400: The patch changes the entry type or the ticket, and the
            organization requires a ticket that the entry does not have.

    """
    current = await _fetch_current(entry_id, org_id)

    target = dict(current)
    target['row_version'] = target.pop('_row_version')
    target.pop('is_deleted', None)

    patched = json_patch.apply_patch(target, operations, READONLY_PATHS)

    try:
        entry = models.OperationLog.model_validate(patched)
    except pydantic.ValidationError as e:
        LOGGER.warning(
            'Validation error patching opslog entry on fields=%s',
            [tuple(err['loc']) for err in e.errors()],
        )
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Validation error: {e.errors()}',
        ) from e

    # An edit of another field keeps an entry from before the setting.
    if (entry.entry_type, entry.ticket_slug) != (
        current['entry_type'],
        current['ticket_slug'],
    ):
        await _check_ticket(db, org_id, entry)

    entry.id = entry_id
    entry.occurred_at = current['occurred_at']
    entry.recorded_at = current['recorded_at']
    entry.recorded_by = current['recorded_by']
    entry.project_id = current['project_id']
    entry.organization_id = org_id
    entry.row_version = next_row_version(int(current['_row_version']))
    entry.is_deleted = False

    row = _model_to_row(entry)
    await _insert_row(row)
    return _row_to_response(row)


@operations_log_org_router.delete('/{entry_id}', status_code=204)
async def delete_operation_log(
    entry_id: str,
    org_id: organizations.MemberOrgId,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('operations_log:delete'),
        ),
    ],
) -> fastapi.Response:
    """Soft-delete an operations log entry of the organization
    (tombstone insert)."""
    current = await _fetch_current(entry_id, org_id)

    tombstone = dict(current)
    tombstone['_row_version'] = next_row_version(int(current['_row_version']))
    tombstone['is_deleted'] = 1

    await _insert_row(tombstone)
    return fastapi.Response(status_code=204)
