"""Sentry ``errors`` capability: live, read-only issue and event queries.

The request parameters and response shapes follow the source of
``getsentry/sentry``. Sentry lists exceptions and frames oldest first;
Imbi wants the raise site first, so this module reverses both.
"""

from __future__ import annotations

import asyncio
import datetime
import re
import time
import typing

import httpx

from imbi.common.plugins.base import (
    ERROR_RANGES,
    ErrorActivity,
    ErrorBreadcrumb,
    ErrorBreakdown,
    ErrorBreakdownValue,
    ErrorDetail,
    ErrorEvent,
    ErrorException,
    ErrorField,
    ErrorFrame,
    ErrorList,
    ErrorQuery,
    ErrorRange,
    ErrorResultCallback,
    ErrorRow,
    ErrorsCapability,
    ErrorSection,
    ErrorSort,
    ErrorStatus,
    ErrorTrendBucket,
    PluginContext,
    ProviderProject,
)
from imbi.common.plugins.coerce import as_dict, as_list, as_text
from imbi.common.plugins.errors import (
    PluginAuthenticationFailed,
    PluginCredentialsMissing,
    PluginProjectNotMapped,
    PluginRateLimited,
    PluginResourceNotFound,
    PluginTimeoutError,
)
from imbi.plugins.sentry import client
from imbi.plugins.sentry.doctor import connection

# The issues API sorts high to low only, so ``direction`` is not sent.
_SORTS: dict[ErrorSort, str] = {
    'last_seen': 'date',
    'first_seen': 'new',
    'events': 'freq',
    'users': 'user',
}
_STATUS_QUERIES: dict[ErrorStatus, str] = {
    'unresolved': 'is:unresolved',
    'resolved': 'is:resolved',
    'muted': 'is:ignored',
}
_STATUSES: dict[str, ErrorStatus] = {
    'resolved': 'resolved',
    'ignored': 'muted',
}
#: Tags that hold personal data or secrets.
_PRIVATE_TAGS = ('url', 'user')
_ISSUE_ID_RE = re.compile(r'[0-9]+')
_SELECTOR_RE = re.compile(r'recommended|latest|oldest|[0-9a-fA-F-]{32,36}')
_PAGE_SIZE = 100
_BULK_PROJECTS = 50
# shortcut: one bulk query reads at most this many issue pages for all
# its projects together; past that, quiet projects can be incomplete
# (they are marked truncated). Raise it or query per project if so.
_BULK_PAGES = 5


class _Forbidden(PluginAuthenticationFailed):
    """Sentry also answers 403 for a project slug that does not exist."""


def _fields(values: dict[str, typing.Any]) -> list[ErrorField]:
    return [
        ErrorField(name=k, value=as_text(v))
        for k, v in values.items()
        if v not in (None, '', [], {})
    ]


def _settings(
    ctx: PluginContext, credentials: dict[str, str]
) -> client.Settings:
    if not credentials.get('auth_token'):
        raise PluginCredentialsMissing('No auth_token credential configured.')
    return client.settings(ctx, credentials)


async def _get(
    s: client.Settings,
    path: str,
    params: dict[str, str | list[str]] | None = None,
) -> httpx.Response:
    try:
        response = await client._request(  # pyright: ignore[reportPrivateUsage]
            s,
            'GET',
            f'/organizations/{s.organization_path}{path}',
            params=params,
        )
    except client.SentryClientError as exc:
        if isinstance(exc.__cause__, httpx.TimeoutException):
            raise PluginTimeoutError('Sentry did not answer in time') from exc
        raise
    status = response.status_code
    if status == 401:
        raise PluginAuthenticationFailed('Sentry rejected the auth token')
    if status == 403:
        raise _Forbidden('The Sentry auth token does not have access')
    if status == 404:
        raise PluginResourceNotFound('Sentry does not have this resource')
    if status == 429:
        reset = response.headers.get('X-Sentry-Rate-Limit-Reset', '')
        raise PluginRateLimited(
            float(reset) if reset.isdigit() else time.time() + 60
        )
    client._raise_for_error(response)  # pyright: ignore[reportPrivateUsage]
    return response


def _payload(response: httpx.Response) -> typing.Any:
    try:
        return response.json()
    except ValueError as exc:
        raise client.SentryClientError(
            'Sentry returned non-JSON response'
        ) from exc


def _next_cursor(response: httpx.Response) -> str | None:
    link = response.links.get('next', {})
    return link.get('cursor') if link.get('results') == 'true' else None


def _slug(ctx: PluginContext) -> str:
    conn = connection(ctx)
    if conn is None:
        raise PluginProjectNotMapped(
            f'Project {ctx.project_slug!r} has no Sentry project link'
        )
    # Sentry reads an id in ``project`` too, and -1 means all projects.
    slug = conn.identifier
    try:
        client._q(slug)  # pyright: ignore[reportPrivateUsage]
        valid = not slug.removeprefix('-').isdigit()
    except client.SentryClientError:
        valid = False
    if not valid:
        raise PluginProjectNotMapped(f'{slug!r} is not a Sentry project slug')
    return slug


def _environment(ctx: PluginContext, slug: str | None) -> str | None:
    """Return the Sentry environment name of an Imbi environment."""
    if not slug:
        return None
    names = as_dict(ctx.capability_options.get('environment_names'))
    return str(names.get(slug) or slug)


def _list_params(
    query: ErrorQuery, slugs: list[str], environment: str | None, limit: int
) -> dict[str, str | list[str]]:
    terms: list[str] = []
    if query.status:
        terms.append(_STATUS_QUERIES[query.status])
    if query.text:
        # Quoted, so that user text is never read as a search filter.
        text = query.text.replace('\\', '\\\\').replace('"', '\\"')
        terms.append(f'"{text}"')
    params: dict[str, str | list[str]] = {
        'project': slugs,
        # An empty query must be sent: the default is is:unresolved.
        'query': ' '.join(terms),
        'sort': _SORTS[query.sort],
        'statsPeriod': query.range,
        # ``auto`` makes the trend buckets cover ``statsPeriod``.
        'groupStatsPeriod': 'auto',
        'limit': str(limit),
    }
    if environment:
        params['environment'] = environment
    return params


def _row_values(issue: dict[str, typing.Any]) -> dict[str, typing.Any]:
    # With a date range, the top level values cover the range and
    # ``lifetime`` covers all time.
    lifetime = as_dict(issue.get('lifetime'))
    priority = issue.get('priority')
    return {
        'id': str(issue['id']),
        'short_id': issue.get('shortId'),
        'title': str(issue.get('title') or ''),
        'location': issue.get('culprit') or None,
        'status': _STATUSES.get(str(issue.get('status')), 'unresolved'),
        'substatus': issue.get('substatus'),
        'severity': priority
        if priority in ('low', 'medium', 'high')
        else None,
        'events': int(issue.get('count') or 0),
        'users': issue.get('userCount'),
        'first_seen': lifetime.get('firstSeen') or issue.get('firstSeen'),
        'last_seen': lifetime.get('lastSeen') or issue.get('lastSeen'),
        'assignee': as_dict(issue.get('assignedTo')).get('name'),
        'url': str(issue.get('permalink') or ''),
    }


def _row(issue: dict[str, typing.Any], environment: str | None) -> ErrorRow:
    """``environment`` is the Imbi slug that filtered the list."""
    stats = as_list(as_dict(issue.get('stats')).get('auto'))
    return ErrorRow(
        **_row_values(issue),
        environment=environment,
        trend=[int(point[1]) for point in stats],
    )


def _buckets(
    issue: dict[str, typing.Any], range_: ErrorRange
) -> list[ErrorTrendBucket]:
    """Sentry has 24h and 30d only; cut 7d and 14d from 30d."""
    points = as_list(
        as_dict(issue.get('stats')).get('24h' if range_ == '24h' else '30d')
    )
    since = time.time() - ERROR_RANGES[range_].total_seconds()
    return [
        ErrorTrendBucket(
            time=datetime.datetime.fromtimestamp(ts, datetime.UTC),
            count=int(count),
        )
        for ts, count in points
        if ts > since or range_ == '30d'
    ]


def _release(value: object) -> str | None:
    return as_dict(value).get('version')


def _activity(item: dict[str, typing.Any]) -> ErrorActivity:
    user = as_dict(item.get('user'))
    text = str(item.get('type') or '').replace('_', ' ')
    note = as_dict(item.get('data')).get('text')
    return ErrorActivity(
        time=item['dateCreated'],
        text=f'{text}: {note}' if note else text,
        actor=user.get('name') or user.get('email'),
    )


def _breakdowns(tags: list[typing.Any]) -> list[ErrorBreakdown]:
    result: list[ErrorBreakdown] = []
    for tag in map(as_dict, tags):
        values = [
            ErrorBreakdownValue(value=str(v['value']), count=v.get('count', 0))
            for v in map(as_dict, as_list(tag.get('topValues')))
            if v.get('value') and v.get('count')
        ]
        if values:
            result.append(
                ErrorBreakdown(
                    title=str(tag.get('name') or tag.get('key')),
                    total=tag.get('totalValues'),
                    values=values,
                    private=str(tag.get('key')).lower() in _PRIVATE_TAGS,
                )
            )
    return result


def _frame(frame: dict[str, typing.Any]) -> ErrorFrame:
    return ErrorFrame(
        function=frame.get('function'),
        file=frame.get('filename')
        or frame.get('absPath')
        or frame.get('module'),
        line=frame.get('lineNo'),
        column=frame.get('colNo'),
        in_app=bool(frame.get('inApp')),
        source_lines=[
            (int(number), str(text or ''))
            for number, text in as_list(frame.get('context'))
        ],
        variables={
            str(k): as_text(v) for k, v in as_dict(frame.get('vars')).items()
        },
    )


def _exception(value: dict[str, typing.Any]) -> ErrorException:
    frames = as_list(as_dict(value.get('stacktrace')).get('frames'))
    return ErrorException(
        type=str(value.get('type') or 'Error'),
        value=str(value.get('value') or ''),
        frames=[_frame(as_dict(f)) for f in reversed(frames)],
    )


def _breadcrumb(crumb: dict[str, typing.Any]) -> ErrorBreadcrumb:
    data = crumb.get('data')
    return ErrorBreadcrumb(
        time=crumb.get('timestamp'),
        category=crumb.get('category') or crumb.get('type'),
        level=crumb.get('level'),
        message=str(crumb.get('message') or ''),
        data=as_text(data) if data else None,
    )


def _sections(
    event: dict[str, typing.Any], request: dict[str, typing.Any]
) -> list[ErrorSection]:
    contexts = {
        name: {k: v for k, v in as_dict(value).items() if k != 'type'}
        for name, value in as_dict(event.get('contexts')).items()
    }
    runtime: dict[str, typing.Any] = {}
    for name in ('runtime', 'browser', 'os'):
        context = contexts.pop(name, {})
        runtime[name] = ' '.join(
            str(context[k]) for k in ('name', 'version') if context.get(k)
        )
    sdk = as_dict(event.get('sdk'))
    runtime['sdk'] = ' '.join(
        str(sdk[k]) for k in ('name', 'version') if sdk.get(k)
    )
    trace = contexts.pop('trace', {})
    sections = [
        ('User', as_dict(event.get('user')), True),
        ('Request', request, True),
        ('Runtime', runtime, False),
        (
            'Trace',
            {k: trace.get(k) for k in ('trace_id', 'span_id')},
            False,
        ),
        # Every other context is application data, so it is private.
        *((name, values, True) for name, values in contexts.items()),
        ('Extra', as_dict(event.get('context')), True),
    ]
    return [
        ErrorSection(title=title, fields=fields, private=private)
        for title, values, private in sections
        if (fields := _fields(values))
    ]


def _event(event: dict[str, typing.Any]) -> ErrorEvent:
    entries = {
        str(e.get('type')): as_dict(e.get('data'))
        for e in map(as_dict, as_list(event.get('entries')))
    }
    exceptions = as_list(entries.get('exception', {}).get('values'))
    crumbs = as_list(entries.get('breadcrumbs', {}).get('values'))
    missing = [
        str(e.get('message'))
        for e in map(as_dict, as_list(event.get('errors')))
        if str(e.get('type')).startswith(('js_', 'native_', 'proguard_'))
    ]
    return ErrorEvent(
        id=str(event.get('eventID') or event.get('id')),
        time=event.get('dateCreated') or event.get('dateReceived'),
        exceptions=[_exception(as_dict(v)) for v in reversed(exceptions)],
        sections=_sections(event, entries.get('request', {})),
        tags=[
            ErrorField(
                name=str(t['key']),
                value=str(t['value']),
                private=str(t['key']).lower() in _PRIVATE_TAGS,
            )
            for t in map(as_dict, as_list(event.get('tags')))
            if t.get('value') is not None
        ],
        breadcrumbs=[_breadcrumb(as_dict(c)) for c in crumbs],
        missing_symbols='; '.join(dict.fromkeys(missing)) or None,
    )


async def _issue(
    ctx: PluginContext,
    s: client.Settings,
    slug: str,
    error_id: str,
    collapse: list[str],
) -> dict[str, typing.Any]:
    """Return the issue, only if it belongs to the linked project.

    The endpoint reads any issue of the organization, so without this
    check a user of one project could read the errors of another.
    """
    if not _ISSUE_ID_RE.fullmatch(error_id):
        raise PluginResourceNotFound(f'{error_id!r} is not a Sentry issue id')
    params: dict[str, str | list[str]] = {'collapse': collapse}
    if environment := _environment(ctx, ctx.environment):
        params['environment'] = environment
    issue = as_dict(_payload(await _get(s, f'/issues/{error_id}/', params)))
    if as_dict(issue.get('project')).get('slug') != slug:
        raise PluginResourceNotFound(
            f'Issue {error_id} is not in Sentry project {slug!r}'
        )
    return issue


class SentryErrors(ErrorsCapability):
    """Errors of a project's linked Sentry project."""

    async def list_errors(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        query: ErrorQuery,
    ) -> ErrorList:
        slug = _slug(ctx)
        s = _settings(ctx, credentials)
        environment = _environment(ctx, query.environment)
        limit = max(1, min(query.limit, _PAGE_SIZE))
        try:
            response = await _get(
                s,
                '/issues/',
                _list_params(query, [slug], environment, limit),
            )
        except PluginResourceNotFound:
            if environment:  # Sentry has never seen this environment.
                return ErrorList(total=0)
            raise
        except _Forbidden as forbidden:
            try:
                project = await client.get_project(s, slug)
            except client.SentryClientError:
                raise forbidden from None
            if project is None:
                raise PluginProjectNotMapped(
                    f'Sentry project {slug!r} does not exist'
                ) from None
            raise
        hits = response.headers.get('X-Hits', '')
        return ErrorList(
            errors=[
                _row(i, query.environment)
                for i in map(as_dict, as_list(_payload(response)))
                if as_dict(i.get('project')).get('slug') == slug
            ],
            total=int(hits) if hits.isdigit() else None,
            truncated=_next_cursor(response) is not None,
        )

    async def list_errors_bulk(
        self,
        contexts: list[PluginContext],
        credentials: dict[str, str],
        query: ErrorQuery,
        *,
        concurrency: int = 4,
        call_timeout: float | None = None,
        on_result: ErrorResultCallback | None = None,
    ) -> dict[str, ErrorList | Exception]:
        results: dict[str, ErrorList | Exception] = {}
        groups: dict[str | None, list[tuple[PluginContext, str]]] = {}
        for ctx in contexts:
            try:
                slug = _slug(ctx)
            except PluginProjectNotMapped as exc:
                results[ctx.project_id] = exc
                if on_result:
                    await on_result(ctx.project_id, exc)
                continue
            environment = _environment(ctx, query.environment)
            groups.setdefault(environment, []).append((ctx, slug))
        for environment, members in groups.items():
            for start in range(0, len(members), _BULK_PROJECTS):
                chunk = members[start : start + _BULK_PROJECTS]
                try:
                    found = await asyncio.wait_for(
                        self._list_chunk(
                            chunk, credentials, query, environment
                        ),
                        call_timeout,
                    )
                except _Forbidden:
                    # One stale link fails the whole call; ask one by one.
                    # The base method calls ``on_result`` itself.
                    results |= await super().list_errors_bulk(
                        [ctx for ctx, _ in chunk],
                        credentials,
                        query,
                        concurrency=concurrency,
                        call_timeout=call_timeout,
                        on_result=on_result,
                    )
                    continue
                except Exception as exc:  # noqa: BLE001
                    found = {ctx.project_id: exc for ctx, _ in chunk}
                results |= found
                if on_result:
                    for project_id, result in found.items():
                        await on_result(project_id, result)
        return results

    async def _list_chunk(
        self,
        chunk: list[tuple[PluginContext, str]],
        credentials: dict[str, str],
        query: ErrorQuery,
        environment: str | None,
    ) -> dict[str, ErrorList | Exception]:
        s = _settings(chunk[0][0], credentials)
        params = _list_params(
            query, [slug for _, slug in chunk], environment, _PAGE_SIZE
        )
        issues: list[dict[str, typing.Any]] = []
        cursor: str | None = None
        for _page in range(_BULK_PAGES):
            if cursor:
                params['cursor'] = cursor
            try:
                response = await _get(s, '/issues/', params)
            except PluginResourceNotFound:
                if environment:
                    break
                raise
            issues += [as_dict(i) for i in as_list(_payload(response))]
            cursor = _next_cursor(response)
            if not cursor:
                break
        results: dict[str, ErrorList | Exception] = {}
        limit = max(1, min(query.limit, _PAGE_SIZE))
        for ctx, slug in chunk:
            rows = [
                _row(i, query.environment)
                for i in issues
                if as_dict(i.get('project')).get('slug') == slug
            ]
            truncated = cursor is not None or len(rows) > limit
            results[ctx.project_id] = ErrorList(
                errors=rows[:limit],
                total=None if cursor else len(rows),
                truncated=truncated,
            )
        return results

    async def get_error(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        error_id: str,
        range: ErrorRange = '7d',
    ) -> ErrorDetail:
        slug = _slug(ctx)
        s = _settings(ctx, credentials)
        issue = await _issue(ctx, s, slug, error_id, ['tags'])
        params: dict[str, str | list[str]] = {'statsPeriod': range}
        if environment := _environment(ctx, ctx.environment):
            params['environment'] = environment
        tags = _payload(await _get(s, f'/issues/{error_id}/tags/', params))
        buckets = _buckets(issue, range)
        values = _row_values(issue)
        # The issue's own count covers all time.
        values['events'] = sum(b.count for b in buckets)
        unhandled = issue.get('isUnhandled')
        return ErrorDetail(
            **values,
            trend=[b.count for b in buckets],
            buckets=buckets,
            message=as_dict(issue.get('metadata')).get('value'),
            level=issue.get('level'),
            handled=None if unhandled is None else not unhandled,
            first_release=_release(issue.get('firstRelease')),
            latest_release=_release(issue.get('lastRelease')),
            breakdowns=_breakdowns(as_list(tags)),
            activity=[
                _activity(as_dict(a)) for a in as_list(issue.get('activity'))
            ],
            notes=['Sentry counts the affected users over all time.'],
        )

    async def get_event(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        error_id: str,
        selector: str = 'recommended',
    ) -> ErrorEvent:
        slug = _slug(ctx)
        s = _settings(ctx, credentials)
        if not _SELECTOR_RE.fullmatch(selector):
            raise PluginResourceNotFound(f'{selector!r} is not an event')
        await _issue(ctx, s, slug, error_id, ['tags', 'release', 'stats'])
        params: dict[str, str | list[str]] = {}
        if environment := _environment(ctx, ctx.environment):
            params['environment'] = environment
        response = await _get(
            s, f'/issues/{error_id}/events/{selector}/', params
        )
        return _event(as_dict(_payload(response)))

    async def list_provider_projects(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
    ) -> list[ProviderProject]:
        s = _settings(ctx, credentials)
        params: dict[str, str | list[str]] = {'per_page': '100'}
        projects: list[ProviderProject] = []
        while True:
            response = await _get(s, '/projects/', params)
            projects += [
                # The EXISTS_IN identifier is the slug, not the id.
                ProviderProject(id=str(p['slug']), name=str(p['name']))
                for p in map(as_dict, as_list(_payload(response)))
            ]
            cursor = _next_cursor(response)
            if not cursor:
                return projects
            params['cursor'] = cursor
