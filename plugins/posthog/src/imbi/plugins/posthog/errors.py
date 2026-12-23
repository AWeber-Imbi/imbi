"""The ``errors`` capability: live queries of PostHog error tracking.

A PostHog project is an Imbi *environment*; an Imbi project is a set of
event property filters inside it. The request and response shapes follow
``products/error_tracking/backend/presentation/views/query.py`` of
PostHog/posthog. The routes are under ``/api/projects/``; PostHog marks
the ``/api/environments/`` alias as deprecated.

No list or event query is sent without a filter, because that would
return the errors of other Imbi projects.
"""

import asyncio
import collections
import collections.abc
import contextlib
import datetime
import email.utils
import time
import typing
import urllib.parse
import uuid

import httpx

from imbi.common.plugins import base
from imbi.common.plugins.coerce import as_dict, as_list, as_text
from imbi.common.plugins.errors import (
    PluginAuthenticationFailed,
    PluginCredentialsMissing,
    PluginProjectNotMapped,
    PluginQueryInvalid,
    PluginRateLimited,
    PluginResourceNotFound,
    PluginTimeoutError,
)

DEFAULT_HOST = 'https://us.posthog.com'
DEFAULT_FILTERS = {'application': '{project_name}'}
_TIMEOUT_SECONDS = 10.0
#: The maximum page size of the ``issues`` query.
_MAX_ISSUES = 100

_BUCKETS = {'24h': 24, '7d': 7, '14d': 14, '30d': 30}
_ORDER_BY = {
    'last_seen': 'last_seen',
    'first_seen': 'first_seen',
    'events': 'occurrences',
    'users': 'users',
}
#: The API filters one exact status, so some need two queries.
_QUERY_STATUS: dict[base.ErrorStatus | None, tuple[str, ...]] = {
    None: ('all',),
    'unresolved': ('active',),
    'resolved': ('resolved', 'pending_release'),
    'muted': ('suppressed', 'archived'),
}
_STATUS: dict[str, base.ErrorStatus] = {
    'active': 'unresolved',
    'resolved': 'resolved',
    'pending_release': 'resolved',
    'suppressed': 'muted',
    'archived': 'muted',
}
_INCLUDE = [
    'exception',
    'stacktrace',
    'code_variables',
    'environment',
    'release',
    'navigation',
    'correlation',
    'diagnostics',
]
_BREAKDOWNS = {
    'screen': 'Screen',
    'browser': 'Browser',
    'os': 'Operating system',
    'library': 'Library',
    'library_version': 'Library version',
    'app_version': 'App version',
    'path': 'Path',
    'url': 'URL',
}
#: A URL can hold personal data or secrets.
_PRIVATE_BREAKDOWNS = ('path', 'url')
_TAGS = [
    '$exception_level',
    '$lib',
    '$lib_version',
    '$browser',
    '$browser_version',
    '$os',
    '$os_version',
    '$app_namespace',
    '$app_version',
    '$device_type',
]
_SHARED_NOTE = (
    'The counts and breakdowns include every application that shares '
    'this error, not only this project.'
)

type _Record = dict[str, typing.Any]


def _records(value: object) -> list[_Record]:
    return [as_dict(item) for item in as_list(value)]


def _optional(value: object) -> str | None:
    return None if value is None or value == '' else as_text(value)


def _count(value: object) -> int:
    return int(value) if isinstance(value, int | float) else 0


def _optional_count(value: object) -> int | None:
    return int(value) if isinstance(value, int | float) else None


def filter_group(ctx: base.PluginContext) -> list[_Record]:
    """Return the PostHog property filters that select this project.

    Raises :class:`PluginProjectNotMapped` when there is no filter, or a
    filter needs a value that the context does not have.
    """
    configured = ctx.capability_options.get('filters')
    filters = DEFAULT_FILTERS if configured is None else as_dict(configured)
    values = {
        '{project_name}': ctx.project_name,
        '{project_slug}': ctx.project_slug,
        '{team_slug}': ctx.team_slug,
    }
    result: list[_Record] = []
    for name, template in filters.items():
        key, separator, operator = str(name).rpartition(':')
        if not separator:
            key, operator = operator, 'exact'
        value = str(template)
        for placeholder, replacement in values.items():
            if placeholder in value:
                if not replacement:
                    raise PluginProjectNotMapped(
                        f'The filter needs {placeholder}, and the project '
                        'has no value for it'
                    )
                value = value.replace(placeholder, replacement)
        if not key or not value:
            raise PluginProjectNotMapped(f'The filter {name!r} is empty')
        result.append(
            {'type': 'event', 'key': key, 'operator': operator, 'value': value}
        )
    if not result:
        raise PluginProjectNotMapped('No PostHog search filter is set')
    return result


def _environment_projects(ctx: base.PluginContext) -> dict[str, str]:
    """Return the ``Imbi environment -> PostHog project id`` map."""
    mapping = {
        str(env): str(project).strip()
        for env, project in as_dict(
            ctx.capability_options.get('environment_projects')
        ).items()
    }
    if not mapping:
        raise PluginProjectNotMapped(
            'No environment is mapped to a PostHog project'
        )
    for project in mapping.values():
        # The id goes into the URL path.
        if not project.isdecimal():
            raise PluginQueryInvalid(
                f'{project!r} is not a PostHog project ID (a number)'
            )
    return mapping


def _project_for(ctx: base.PluginContext, environment: str | None) -> str:
    project = _environment_projects(ctx).get(environment or '')
    if project is None:
        raise PluginProjectNotMapped(
            f'The environment {environment!r} is not mapped to a PostHog '
            'project'
        )
    return project


def _host(ctx: base.PluginContext) -> str:
    host = str(ctx.integration_options.get('host') or '').strip()
    return (host or DEFAULT_HOST).rstrip('/')


def _issue_url(ctx: base.PluginContext, project: str, issue_id: str) -> str:
    return f'{_host(ctx)}/project/{project}/error_tracking/{issue_id}'


def _uuid(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except ValueError as exc:
        raise PluginResourceNotFound(f'{value!r} is not a PostHog ID') from exc


def _date_range(
    range_: base.ErrorRange, now: datetime.datetime
) -> dict[str, str]:
    return {
        'date_from': (now - base.ERROR_RANGES[range_]).isoformat(),
        'date_to': now.isoformat(),
    }


def _client(
    ctx: base.PluginContext, credentials: dict[str, str]
) -> httpx.AsyncClient:
    key = credentials.get('api_key')
    if not key:
        raise PluginCredentialsMissing(
            'The PostHog integration has no personal API key'
        )
    return httpx.AsyncClient(
        base_url=_host(ctx),
        timeout=_TIMEOUT_SECONDS,
        headers={'Authorization': f'Bearer {key}'},
    )


async def _query(
    client: httpx.AsyncClient, project: str, name: str, body: _Record
) -> _Record:
    path = f'/api/projects/{project}/error_tracking/query/{name}/'
    try:
        response = await client.post(path, json=body)
    except httpx.TimeoutException as exc:
        raise PluginTimeoutError('PostHog did not answer in time') from exc
    status = response.status_code
    if status in (401, 403):
        raise PluginAuthenticationFailed(
            f'PostHog rejected the API key ({status}): {response.text}'
        )
    if status == 429:
        raise PluginRateLimited(
            _retry_at(response.headers.get('retry-after', '')),
            'PostHog rate limit',
        )
    if status == 404:
        raise PluginResourceNotFound(
            f'PostHog has no such resource in project {project}'
        )
    if status == 400:
        raise PluginQueryInvalid(
            f'PostHog rejected the query: {response.text}'
        )
    response.raise_for_status()
    return as_dict(response.json())


def _retry_at(header: str) -> float:
    """``Retry-After`` is a delay in seconds or an HTTP date."""
    with contextlib.suppress(ValueError):
        return time.time() + float(header)
    with contextlib.suppress(ValueError):
        return email.utils.parsedate_to_datetime(header).timestamp()
    return time.time() + 60.0


def _row_fields(issue: _Record) -> _Record:
    """The :class:`ErrorRow` fields that both issue queries answer."""
    return {
        'id': str(issue['id']),
        'title': issue.get('name') or 'Unnamed error',
        'status': _STATUS.get(str(issue.get('status')), 'unresolved'),
        'severity': issue.get('severity') or None,
        'first_seen': issue.get('first_seen'),
        'last_seen': issue.get('last_seen'),
    }


def _list_row(
    ctx: base.PluginContext, project: str, environment: str, issue: _Record
) -> base.ErrorRow:
    totals = as_dict(issue.get('aggregations'))
    return base.ErrorRow(
        **_row_fields(issue),
        location=_optional(issue.get('source')),
        environment=environment,
        events=_count(totals.get('occurrences')),
        users=_optional_count(totals.get('users')),
        sessions=_optional_count(totals.get('sessions')),
        trend=[
            _count(bucket.get('value'))
            for bucket in _records(totals.get('volume_buckets'))
        ],
        url=_issue_url(ctx, project, str(issue['id'])),
    )


def _sort_key(sort: base.ErrorSort, row: base.ErrorRow) -> float:
    if sort in ('last_seen', 'first_seen'):
        seen = row.last_seen if sort == 'last_seen' else row.first_seen
        return seen.timestamp() if seen else 0.0
    return float((row.events if sort == 'events' else row.users) or 0)


def _location(frame: _Record) -> str | None:
    source = frame.get('source')
    if not source:
        return None
    line = frame.get('line')
    return f'{source}:{line}' if line else str(source)


def _detail(
    ctx: base.PluginContext,
    project: str,
    issue: _Record,
    range_: base.ErrorRange,
    now: datetime.datetime,
) -> base.ErrorDetail:
    impact = as_dict(issue.get('impact'))
    latest = as_dict(issue.get('latest_release'))
    breakdown = as_dict(issue.get('breakdown'))
    summary = as_dict(issue.get('summary'))
    sparkline = typing.cast('list[object]', issue.get('sparkline') or [])
    trend = [_count(value) for value in sparkline]
    step = base.ERROR_RANGES[range_] / _BUCKETS[range_]
    # Match the names without case, so that ``URL`` is private too.
    top_values = {
        key.lower(): value
        for key, value in as_dict(breakdown.get('top_values')).items()
    }
    url = _issue_url(ctx, project, str(issue['id']))
    return base.ErrorDetail(
        **_row_fields(issue),
        location=_location(as_dict(issue.get('top_in_app_frame'))),
        environment=ctx.environment,
        events=_count(impact.get('occurrences')),
        users=_optional_count(impact.get('users')),
        sessions=_optional_count(impact.get('sessions')),
        first_release=_optional(
            as_dict(issue.get('first_release')).get('version')
        ),
        trend=trend,
        url=url,
        message=_optional(issue.get('description')),
        latest_release=_optional(latest.get('version')),
        commit=_optional(latest.get('commit_id')),
        buckets=[
            base.ErrorTrendBucket(
                time=now - base.ERROR_RANGES[range_] + step * index,
                count=count,
            )
            for index, count in enumerate(trend)
        ],
        breakdowns=[
            base.ErrorBreakdown(
                title=title,
                private=name in _PRIVATE_BREAKDOWNS,
                total=_optional_count(breakdown.get('occurrences')),
                values=[
                    base.ErrorBreakdownValue(
                        value=str(item.get('value')),
                        count=_count(item.get('count')),
                    )
                    for item in _records(top_values.get(name))
                ],
            )
            for name, title in _BREAKDOWNS.items()
            if top_values.get(name)
        ],
        summary=base.ErrorSummary(
            what_happened=summary.get('what_happened'),
            likely_cause=summary.get('likely_cause'),
            who_is_affected=summary.get('who_is_affected'),
            next_step=summary.get('suggested_next_step'),
        )
        if summary
        else None,
        linked_issues=[
            base.ErrorLink(
                title=link.get('title') or link['external_url'],
                url=link['external_url'],
            )
            for link in _records(issue.get('external_issues'))
            if link.get('external_url')
        ],
        notes=[_SHARED_NOTE],
    )


def _frame(frame: _Record) -> base.ErrorFrame:
    context = as_dict(frame.get('context'))
    lines = [
        *_records(context.get('before')),
        as_dict(context.get('line')),
        *_records(context.get('after')),
    ]
    return base.ErrorFrame(
        function=_optional(
            frame.get('resolved_name') or frame.get('mangled_name')
        ),
        file=_optional(frame.get('source')),
        line=_optional_count(frame.get('line')),
        column=_optional_count(frame.get('column')),
        in_app=frame.get('in_app') is True,
        source_lines=[
            (line['number'], line['line'])
            for line in lines
            if 'number' in line
        ],
        variables={
            str(name): as_text(value)
            for name, value in as_dict(frame.get('code_variables')).items()
        },
    )


def _exception(exception: _Record) -> base.ErrorException:
    frames = _records(as_dict(exception.get('stacktrace')).get('frames'))
    return base.ErrorException(
        type=str(exception.get('type') or 'Error'),
        value=as_text(exception.get('value') or ''),
        # PostHog orders frames from the outermost call to the raise.
        frames=[_frame(frame) for frame in reversed(frames)],
    )


def _fields(properties: _Record, names: list[str]) -> list[base.ErrorField]:
    return [
        base.ErrorField(name=name.lstrip('$'), value=value)
        for name in names
        if (value := _optional(properties.get(name))) is not None
    ]


def _event(
    ctx: base.PluginContext, project: str, event: _Record
) -> base.ErrorEvent:
    properties = as_dict(event.get('properties'))
    release = as_dict(properties.get('$exception_release'))
    git = as_dict(as_dict(release.get('metadata')).get('git'))
    sections = [
        base.ErrorSection(title=title, fields=fields, private=private)
        for title, fields, private in (
            ('User', _fields(event, ['distinct_id']), True),
            (
                'Request',
                _fields(
                    properties,
                    ['$current_url', '$referrer', '$screen_name'],
                ),
                True,
            ),
            (
                'Release',
                _fields(release, ['version', 'project'])
                + _fields(git, ['commit_id', 'branch']),
                False,
            ),
            (
                'Trace',
                _fields(
                    properties,
                    ['$trace_id', '$span_id', '$ai_trace_id', '$ai_span_id'],
                ),
                False,
            ),
        )
        if fields
    ]
    session = _optional(properties.get('$session_id'))
    errors = properties.get('$cymbal_errors')
    return base.ErrorEvent(
        id=str(event.get('uuid')),
        time=event.get('timestamp'),
        exceptions=[
            _exception(item)
            for item in _records(properties.get('$exception_list'))
        ],
        sections=sections,
        tags=_fields(properties, _TAGS),
        replays=[
            base.ErrorReplay(
                id=session,
                url=f'{_host(ctx)}/project/{project}/replay/'
                f'{urllib.parse.quote(session, safe="")}',
            )
        ]
        if session
        else [],
        missing_symbols=_optional(
            '; '.join(map(as_text, typing.cast('list[object]', errors)))
            if isinstance(errors, list)
            else errors
        ),
    )


class PostHogErrors(base.ErrorsCapability):
    """Errors capability backed by PostHog error tracking.

    ``list_provider_projects`` keeps the empty default: an Imbi project
    does not link to one PostHog project.
    """

    #: The HTTP client of a running bulk call.
    _shared: httpx.AsyncClient | None = None

    @contextlib.asynccontextmanager
    async def _session(
        self, ctx: base.PluginContext, credentials: dict[str, str]
    ) -> collections.abc.AsyncGenerator[httpx.AsyncClient]:
        if self._shared:
            yield self._shared
            return
        async with _client(ctx, credentials) as client:
            yield client

    async def list_errors_bulk(
        self,
        contexts: list[base.PluginContext],
        credentials: dict[str, str],
        query: base.ErrorQuery,
        *,
        concurrency: int = 4,
        call_timeout: float | None = None,
        on_result: base.ErrorResultCallback | None = None,
    ) -> dict[str, base.ErrorList | Exception]:
        if not contexts:
            return {}
        # One integration, so one host and key for every project.
        async with _client(contexts[0], credentials) as client:
            self._shared = client
            try:
                return await super().list_errors_bulk(
                    contexts,
                    credentials,
                    query,
                    concurrency=concurrency,
                    call_timeout=call_timeout,
                    on_result=on_result,
                )
            finally:
                self._shared = None

    async def list_errors(
        self,
        ctx: base.PluginContext,
        credentials: dict[str, str],
        query: base.ErrorQuery,
    ) -> base.ErrorList:
        filters = filter_group(ctx)
        projects = _environment_projects(ctx)
        if query.environment is not None:
            projects = {
                query.environment: _project_for(ctx, query.environment)
            }
        body: _Record = {
            'dateRange': _date_range(
                query.range, datetime.datetime.now(datetime.UTC)
            ),
            'orderBy': _ORDER_BY[query.sort],
            'orderDirection': query.direction.upper(),
            'limit': max(1, min(query.limit, _MAX_ISSUES)),
            'volumeResolution': _BUCKETS[query.range],
            'filterGroup': filters,
        }
        if query.text:
            body['searchQuery'] = query.text[:500]
        reads = [
            (environment, project, status)
            for environment, project in projects.items()
            for status in _QUERY_STATUS[query.status]
        ]
        async with self._session(ctx, credentials) as client:
            pages = await asyncio.gather(
                *(
                    _query(
                        client, project, 'issues', body | {'status': status}
                    )
                    for _, project, status in reads
                )
            )
        rows = [
            _list_row(ctx, project, environment, issue)
            for (environment, project, _), page in zip(
                reads, pages, strict=True
            )
            for issue in _records(page.get('results'))
        ]
        rows.sort(
            key=lambda row: _sort_key(query.sort, row),
            reverse=query.direction == 'desc',
        )
        # A status with two provider states reads two pages of ``limit``.
        kept: list[base.ErrorRow] = []
        counts: collections.Counter[str | None] = collections.Counter()
        for row in rows:
            counts[row.environment] += 1
            if counts[row.environment] <= body['limit']:
                kept.append(row)
        return base.ErrorList(
            errors=kept,
            truncated=len(kept) < len(rows)
            or any(page.get('hasMore') for page in pages),
        )

    async def get_error(
        self,
        ctx: base.PluginContext,
        credentials: dict[str, str],
        error_id: str,
        range: base.ErrorRange = '7d',
    ) -> base.ErrorDetail:
        filters = filter_group(ctx)
        project = _project_for(ctx, ctx.environment)
        now = datetime.datetime.now(datetime.UTC)
        async with _client(ctx, credentials) as client:
            # The ``issue`` query takes no filter. Without this check an
            # ID gives the details of another application's error.
            match = await _query(
                client,
                project,
                'issue_events',
                {
                    'issueId': _uuid(error_id),
                    'dateRange': {'date_from': 'all'},
                    'filterGroup': filters,
                    'limit': 1,
                },
            )
            if not _records(match.get('results')):
                raise PluginResourceNotFound(
                    'This project has no events for that error'
                )
            issue = await _query(
                client,
                project,
                'issue',
                {
                    'issueId': _uuid(error_id),
                    'dateRange': _date_range(range, now),
                    'volumeResolution': _BUCKETS[range],
                    'includeSparkline': True,
                    'includeBreakdown': True,
                },
            )
        return _detail(ctx, project, issue, range, now)

    async def get_event(
        self,
        ctx: base.PluginContext,
        credentials: dict[str, str],
        error_id: str,
        selector: str = 'recommended',
    ) -> base.ErrorEvent:
        """PostHog has no recommended event; it means the latest one."""
        filters = filter_group(ctx)
        project = _project_for(ctx, ctx.environment)
        if selector not in ('recommended', 'latest', 'oldest'):
            filters.append(
                {
                    'type': 'event_metadata',
                    'key': 'uuid',
                    'operator': 'exact',
                    'value': _uuid(selector),
                }
            )
        async with _client(ctx, credentials) as client:
            page = await _query(
                client,
                project,
                'issue_events',
                {
                    'issueId': _uuid(error_id),
                    # The default is 7 days, which loses older events.
                    'dateRange': {'date_from': 'all'},
                    'filterGroup': filters,
                    'orderDirection': 'ASC'
                    if selector == 'oldest'
                    else 'DESC',
                    'limit': 1,
                    'include': _INCLUDE,
                    'onlyAppFrames': False,
                },
            )
        events = _records(page.get('results'))
        if not events:
            raise PluginResourceNotFound('PostHog has no matching event')
        return _event(ctx, project, events[0])
