"""Tests for the PostHog errors capability, with mocked HTTP."""

import json
import time
import typing
import unittest
from unittest import mock

import httpx
import respx

from imbi.common.plugins import base, errors
from imbi.plugins.posthog import errors as posthog

ISSUE = '01890000-0000-7000-8000-000000000001'
EVENT = '01890000-0000-7000-8000-000000000002'
CREDENTIALS = {'api_key': 'phx_test'}
ENVIRONMENTS = {'production': '1', 'staging': '2'}
FILTER = {
    'type': 'event',
    'key': 'application',
    'operator': 'exact',
    'value': 'My App',
}


def context(**kwargs: typing.Any) -> base.PluginContext:
    kwargs.setdefault(
        'capability_options', {'environment_projects': ENVIRONMENTS}
    )
    kwargs.setdefault('project_name', 'My App')
    return base.PluginContext(
        project_id='p1',
        project_slug='my-app',
        org_slug='org',
        **kwargs,
    )


def url(project: str, name: str) -> str:
    return (
        f'https://us.posthog.com/api/projects/{project}'
        f'/error_tracking/query/{name}/'
    )


def body(route: respx.Route) -> dict[str, typing.Any]:
    sent: dict[str, typing.Any] = json.loads(route.calls.last.request.content)
    return sent


def issue(last_seen: str, **kwargs: typing.Any) -> dict[str, typing.Any]:
    return {
        'id': ISSUE,
        'name': 'ValueError',
        'status': 'active',
        'last_seen': last_seen,
        **kwargs,
    }


class FilterTestCase(unittest.TestCase):
    def test_default(self) -> None:
        self.assertEqual([FILTER], posthog.filter_group(context()))

    def test_operator_and_placeholders(self) -> None:
        ctx = context(
            team_slug='core',
            capability_options={
                'filters': {'svc:icontains': '{team_slug}/{project_slug}'}
            },
        )
        self.assertEqual(
            [
                {
                    'type': 'event',
                    'key': 'svc',
                    'operator': 'icontains',
                    'value': 'core/my-app',
                }
            ],
            posthog.filter_group(ctx),
        )

    def test_never_unfiltered(self) -> None:
        for ctx in (
            context(capability_options={'filters': {}}),
            context(capability_options={'filters': {'a': ''}}),
            context(capability_options={'filters': {'a': '{team_slug}'}}),
            context(project_name=None),
        ):
            with self.assertRaises(errors.PluginProjectNotMapped):
                posthog.filter_group(ctx)


class ErrorsTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.router = respx.mock(assert_all_called=False)
        self.router.start()
        self.addCleanup(self.router.stop)
        self.capability = posthog.PostHogErrors()

    async def test_list_every_environment(self) -> None:
        first = self.router.post(url('1', 'issues')).respond(
            json={
                'results': [
                    issue(
                        '2026-01-01T00:00:00Z',
                        aggregations={
                            'occurrences': 3.0,
                            'users': 2.0,
                            'volume_buckets': [{'label': 'x', 'value': 3}],
                        },
                    )
                ],
                'hasMore': True,
            }
        )
        self.router.post(url('2', 'issues')).respond(
            json={
                'results': [issue('2026-01-02T00:00:00Z', status='suppressed')]
            }
        )
        result = await self.capability.list_errors(
            context(), CREDENTIALS, base.ErrorQuery(sort='last_seen')
        )
        self.assertEqual(
            [('staging', 'muted', 0), ('production', 'unresolved', 3)],
            [(r.environment, r.status, r.events) for r in result.errors],
        )
        self.assertEqual([3], result.errors[1].trend)
        self.assertTrue(result.truncated)
        sent = body(first)
        self.assertEqual([FILTER], sent['filterGroup'])
        self.assertEqual('active', sent['status'])
        self.assertEqual(
            'Bearer phx_test',
            first.calls.last.request.headers['authorization'],
        )

    async def test_status_with_two_provider_states(self) -> None:
        route = self.router.post(url('2', 'issues')).respond(
            json={'results': []}
        )
        await self.capability.list_errors(
            context(),
            CREDENTIALS,
            base.ErrorQuery(environment='staging', status='muted'),
        )
        self.assertEqual(
            ['archived', 'suppressed'],
            sorted(
                json.loads(call.request.content)['status']
                for call in route.calls
            ),
        )

    async def test_limit_covers_both_provider_states(self) -> None:
        self.router.post(url('2', 'issues')).respond(
            json={'results': [issue('2026-01-01T00:00:00Z')]}
        )
        result = await self.capability.list_errors(
            context(),
            CREDENTIALS,
            base.ErrorQuery(environment='staging', status='muted', limit=1),
        )
        self.assertEqual(1, len(result.errors))
        self.assertTrue(result.truncated)

    def test_retry_after_date(self) -> None:
        self.assertEqual(
            1_800_000_000,
            posthog._retry_at('Fri, 15 Jan 2027 08:00:00 GMT'),
        )

    async def test_list_one_environment(self) -> None:
        route = self.router.post(url('2', 'issues')).respond(
            json={'results': []}
        )
        await self.capability.list_errors(
            context(),
            CREDENTIALS,
            base.ErrorQuery(
                environment='staging', status=None, sort='events', text='boom'
            ),
        )
        sent = body(route)
        self.assertEqual(
            ('all', 'occurrences', 'boom'),
            (sent['status'], sent['orderBy'], sent['searchQuery']),
        )
        self.assertEqual(1, len(self.router.calls))

    async def test_bulk_ascending(self) -> None:
        first = self.router.post(url('1', 'issues')).respond(
            json={'results': [issue('2026-01-02T00:00:00Z')]}
        )
        self.router.post(url('2', 'issues')).respond(
            json={'results': [issue('2026-01-01T00:00:00Z')]}
        )
        arrived = mock.AsyncMock()
        results = await self.capability.list_errors_bulk(
            [context()],
            CREDENTIALS,
            base.ErrorQuery(direction='asc'),
            call_timeout=10,
            on_result=arrived,
        )
        (result,) = results.values()
        assert isinstance(result, base.ErrorList)
        self.assertEqual(
            ['production', 'staging'],
            sorted(r.environment or '' for r in result.errors),
        )
        seen = [r.last_seen for r in result.errors if r.last_seen]
        self.assertEqual(sorted(seen), seen)
        self.assertEqual('ASC', body(first)['orderDirection'])
        arrived.assert_awaited_once_with(context().project_id, result)

    async def test_unmapped_sends_nothing(self) -> None:
        for ctx, query in (
            (context(capability_options={}), base.ErrorQuery()),
            (context(), base.ErrorQuery(environment='qa')),
        ):
            with self.assertRaises(errors.PluginProjectNotMapped):
                await self.capability.list_errors(ctx, CREDENTIALS, query)
        with self.assertRaises(errors.PluginProjectNotMapped):
            await self.capability.get_error(context(), CREDENTIALS, ISSUE)
        self.assertEqual(0, len(self.router.calls))

    async def test_configuration_errors(self) -> None:
        with self.assertRaises(errors.PluginCredentialsMissing):
            await self.capability.list_errors(context(), {}, base.ErrorQuery())
        ctx = context(
            capability_options={'environment_projects': {'qa': '../x'}}
        )
        with self.assertRaises(errors.PluginQueryInvalid):
            await self.capability.list_errors(
                ctx, CREDENTIALS, base.ErrorQuery()
            )

    async def test_status_codes(self) -> None:
        self.match_events()
        route = self.router.post(url('1', 'issue'))
        ctx = context(environment='production')
        for status, expected in (
            (400, errors.PluginQueryInvalid),
            (401, errors.PluginAuthenticationFailed),
            (403, errors.PluginAuthenticationFailed),
            (404, errors.PluginResourceNotFound),
            (500, httpx.HTTPStatusError),
        ):
            route.respond(status)
            with self.assertRaises(expected):
                await self.capability.get_error(ctx, CREDENTIALS, ISSUE)
        route.respond(429, headers={'retry-after': '30'})
        with self.assertRaises(errors.PluginRateLimited) as raised:
            await self.capability.get_error(ctx, CREDENTIALS, ISSUE)
        self.assertAlmostEqual(
            time.time() + 30, raised.exception.retry_at, delta=5
        )
        route.mock(side_effect=httpx.ReadTimeout('slow'))
        with self.assertRaises(errors.PluginTimeoutError):
            await self.capability.get_error(ctx, CREDENTIALS, ISSUE)

    def match_events(self, *results: dict[str, str]) -> respx.Route:
        return self.router.post(url('1', 'issue_events')).respond(
            json={'results': list(results) or [{'uuid': EVENT}]}
        )

    async def test_get_error_of_another_project(self) -> None:
        events = self.router.post(url('1', 'issue_events')).respond(
            json={'results': []}
        )
        detail = self.router.post(url('1', 'issue'))
        with self.assertRaises(errors.PluginResourceNotFound):
            await self.capability.get_error(
                context(environment='production'), CREDENTIALS, ISSUE
            )
        sent = body(events)
        self.assertEqual(
            ([FILTER], {'date_from': 'all'}, 1),
            (sent['filterGroup'], sent['dateRange'], sent['limit']),
        )
        self.assertFalse(detail.called)

    async def test_get_error(self) -> None:
        self.match_events()
        route = self.router.post(url('1', 'issue')).respond(
            json=issue(
                '2026-01-02T00:00:00Z',
                description='bad value',
                impact={'occurrences': 9.0, 'users': 4.0},
                top_in_app_frame={'source': 'app.py', 'line': 7},
                latest_release={'version': '1.2', 'commit_id': 'abc'},
                sparkline=[1.0, 2.0],
                breakdown={
                    'occurrences': 9,
                    'top_values': {
                        'browser': [{'value': 'Firefox', 'count': 9}],
                        'URL': [{'value': 'https://x/?t=1', 'count': 9}],
                    },
                },
                external_issues=[
                    {'title': 'Bug', 'external_url': 'https://i'}
                ],
                summary={'suggested_next_step': 'look'},
            )
        )
        result = await self.capability.get_error(
            context(environment='production'), CREDENTIALS, ISSUE, '24h'
        )
        self.assertTrue(body(route)['includeBreakdown'])
        self.assertEqual(
            ('production', 9, 'app.py:7', 'bad value', '1.2', 'abc'),
            (
                result.environment,
                result.events,
                result.location,
                result.message,
                result.latest_release,
                result.commit,
            ),
        )
        self.assertEqual([1, 2], [b.count for b in result.buckets])
        self.assertEqual(
            [('Browser', False), ('URL', True)],
            [(b.title, b.private) for b in result.breakdowns],
        )
        self.assertEqual('https://i', result.linked_issues[0].url)
        assert result.summary is not None
        self.assertEqual('look', result.summary.next_step)
        self.assertIn('every application', result.notes[0])

    async def test_get_event(self) -> None:
        route = self.router.post(url('1', 'issue_events')).respond(
            json={
                'results': [
                    {
                        'uuid': EVENT,
                        'timestamp': '2026-01-02T00:00:00Z',
                        'distinct_id': 'user-1',
                        'properties': {
                            '$exception_list': [
                                {
                                    'type': 'ValueError',
                                    'value': 'bad',
                                    'stacktrace': {
                                        'frames': [
                                            {'mangled_name': 'main'},
                                            {
                                                'resolved_name': 'boom',
                                                'source': 'app.py',
                                                'line': 7,
                                                'in_app': True,
                                                'code_variables': {'n': 1},
                                            },
                                        ]
                                    },
                                }
                            ],
                            '$current_url': 'https://x/',
                            '$session_id': 's/1',
                            '$browser': 'Firefox',
                            '$exception_release': {'version': '1.2'},
                        },
                    }
                ]
            }
        )
        ctx = context(environment='production')
        event = await self.capability.get_event(ctx, CREDENTIALS, ISSUE)
        raised = event.exceptions[0].frames[0]
        self.assertEqual(
            ('boom', 'app.py', 7, True, {'n': '1'}),
            (
                raised.function,
                raised.file,
                raised.line,
                raised.in_app,
                raised.variables,
            ),
        )
        self.assertEqual(
            {'User': True, 'Request': True, 'Release': False},
            {s.title: s.private for s in event.sections},
        )
        self.assertEqual(
            'https://us.posthog.com/project/1/replay/s%2F1',
            event.replays[0].url,
        )
        self.assertEqual(['browser'], [t.name for t in event.tags])
        sent = body(route)
        self.assertEqual([FILTER], sent['filterGroup'])
        self.assertFalse(sent['onlyAppFrames'])
        self.assertEqual('DESC', sent['orderDirection'])

        await self.capability.get_event(ctx, CREDENTIALS, ISSUE, 'oldest')
        self.assertEqual('ASC', body(route)['orderDirection'])
        await self.capability.get_event(ctx, CREDENTIALS, ISSUE, EVENT)
        self.assertEqual(
            [FILTER, EVENT],
            [
                body(route)['filterGroup'][0],
                body(route)['filterGroup'][1]['value'],
            ],
        )

        route.respond(json={'results': []})
        with self.assertRaises(errors.PluginResourceNotFound):
            await self.capability.get_event(ctx, CREDENTIALS, ISSUE)
        with self.assertRaises(errors.PluginResourceNotFound):
            await self.capability.get_event(ctx, CREDENTIALS, ISSUE, 'nope')
