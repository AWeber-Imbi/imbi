"""Tests for the Sentry ``errors`` capability."""

import time
import unittest

import httpx
import respx

import imbi.plugins.sentry
from imbi.common.plugins.base import (
    ErrorQuery,
    PluginContext,
    ServiceConnection,
)
from imbi.common.plugins.errors import (
    PluginAuthenticationFailed,
    PluginCredentialsMissing,
    PluginProjectNotMapped,
    PluginRateLimited,
    PluginResourceNotFound,
    PluginTimeoutError,
)
from imbi.plugins.sentry.errors import SentryErrors

_API = 'https://sentry.io/api/0/organizations/acme'
_ISSUES = f'{_API}/issues/'
_CREDS = {'auth_token': 't'}
_EVENT_ID = 'a' * 32


def _ctx(
    slug: str | None = 'demo',
    project_id: str = 'p1',
    environment: str | None = None,
) -> PluginContext:
    return PluginContext(
        project_id=project_id,
        project_slug='imbi-name',
        org_slug='org',
        environment=environment,
        integration_slug='sentry',
        integration_options={'organization': 'acme'},
        capability_options={'environment_names': {'prod': 'production'}},
        service_connections=[
            ServiceConnection(integration_slug='sentry', identifier=slug)
        ]
        if slug
        else [],
    )


def _issue(slug: str = 'demo', **values: object) -> dict[str, object]:
    now = int(time.time())
    return {
        'id': '7',
        'shortId': 'DEMO-7',
        'title': 'TypeError: boom',
        'culprit': 'app.handler',
        'status': 'ignored',
        'substatus': 'archived_forever',
        'priority': 'high',
        'count': '12',
        'userCount': 3,
        'firstSeen': '2026-12-20T00:00:00Z',
        'lastSeen': '2026-12-22T00:00:00Z',
        'lifetime': {'firstSeen': '2026-01-01T00:00:00Z'},
        'assignedTo': {'type': 'team', 'name': 'core'},
        'permalink': 'https://acme.sentry.io/issues/7/',
        'project': {'slug': slug},
        'stats': {
            'auto': [[now - 3600, 4], [now, 8]],
            '24h': [[now - 3600, 1]],
            '30d': [[now - d * 86400, 1] for d in range(29, -1, -1)],
        },
        **values,
    }


class _Case(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        respx.mock.start()
        self.addCleanup(respx.mock.stop, quiet=True)
        self.errors = SentryErrors()


class ListTests(_Case):
    def test_manifest(self) -> None:
        capability = imbi.plugins.sentry.PLUGIN.manifest.get_capability(
            'errors'
        )
        assert capability is not None
        self.assertIs(SentryErrors, capability.handler)

    async def test_list_errors(self) -> None:
        route = respx.get(_ISSUES).respond(
            200,
            json=[_issue()],
            headers={
                'X-Hits': '40',
                'Link': '<https://x>; rel="next"; results="true"; '
                'cursor="0:100:0"',
            },
        )
        result = await self.errors.list_errors(
            _ctx(),
            _CREDS,
            ErrorQuery(environment='prod', text='a "b"', sort='events'),
        )
        params = route.calls.last.request.url.params
        self.assertEqual('demo', params['project'])
        self.assertEqual('production', params['environment'])
        self.assertEqual('is:unresolved "a \\"b\\""', params['query'])
        self.assertEqual('freq', params['sort'])
        self.assertEqual('7d', params['statsPeriod'])
        self.assertEqual('auto', params['groupStatsPeriod'])
        row = result.errors[0]
        self.assertEqual(
            ('muted', 'high', 12, [4, 8], 'core'),
            (row.status, row.severity, row.events, row.trend, row.assignee),
        )
        assert row.first_seen is not None
        self.assertEqual(1, row.first_seen.month)
        self.assertEqual((40, True), (result.total, result.truncated))

    async def test_identifier_that_is_not_a_slug(self) -> None:
        for identifier in ('-1', '42', '', 'a/b'):
            ctx = _ctx()
            ctx.service_connections = [
                ServiceConnection(
                    integration_slug='sentry', identifier=identifier
                )
            ]
            with self.assertRaises(PluginProjectNotMapped):
                await self.errors.list_errors(ctx, _CREDS, ErrorQuery())
        self.assertEqual(0, len(respx.calls))

    async def test_list_drops_rows_of_other_projects(self) -> None:
        respx.get(_ISSUES).respond(200, json=[_issue('other'), _issue()])
        result = await self.errors.list_errors(_ctx(), _CREDS, ErrorQuery())
        self.assertEqual(1, len(result.errors))

    async def test_every_status_sends_an_empty_query(self) -> None:
        route = respx.get(_ISSUES).respond(200, json=[])
        await self.errors.list_errors(_ctx(), _CREDS, ErrorQuery(status=None))
        self.assertIn('query=', str(route.calls.last.request.url))
        self.assertEqual('', route.calls.last.request.url.params['query'])

    async def test_unknown_environment_is_empty(self) -> None:
        respx.get(_ISSUES).respond(404)
        result = await self.errors.list_errors(
            _ctx(), _CREDS, ErrorQuery(environment='qa')
        )
        self.assertEqual([], result.errors)

    async def test_error_statuses(self) -> None:
        cases = (
            (401, PluginAuthenticationFailed),
            (403, PluginAuthenticationFailed),
            (404, PluginResourceNotFound),
        )
        respx.get('https://sentry.io/api/0/projects/acme/demo/').respond(
            200, json={'slug': 'demo'}
        )
        for status, error in cases:
            respx.get(_ISSUES).respond(status)
            with self.assertRaises(error):
                await self.errors.list_errors(_ctx(), _CREDS, ErrorQuery())

    async def test_forbidden_missing_project_is_not_mapped(self) -> None:
        respx.get(_ISSUES).respond(403)
        respx.get('https://sentry.io/api/0/projects/acme/demo/').respond(404)
        with self.assertRaises(PluginProjectNotMapped):
            await self.errors.list_errors(_ctx(), _CREDS, ErrorQuery())

    async def test_rate_limit(self) -> None:
        respx.get(_ISSUES).respond(
            429, headers={'X-Sentry-Rate-Limit-Reset': '1800000000'}
        )
        with self.assertRaises(PluginRateLimited) as caught:
            await self.errors.list_errors(_ctx(), _CREDS, ErrorQuery())
        self.assertEqual(1800000000, caught.exception.retry_at)

    async def test_timeout_and_configuration(self) -> None:
        respx.get(_ISSUES).mock(side_effect=httpx.ReadTimeout('slow'))
        with self.assertRaises(PluginTimeoutError):
            await self.errors.list_errors(_ctx(), _CREDS, ErrorQuery())
        with self.assertRaises(PluginCredentialsMissing):
            await self.errors.list_errors(_ctx(), {}, ErrorQuery())
        with self.assertRaises(PluginProjectNotMapped):
            await self.errors.list_errors(_ctx(None), _CREDS, ErrorQuery())

    async def test_bulk_is_one_call_split_by_project(self) -> None:
        route = respx.get(_ISSUES).respond(
            200, json=[_issue('one'), _issue('two'), _issue('one')]
        )
        results = await self.errors.list_errors_bulk(
            [_ctx('one', 'p1'), _ctx('two', 'p2'), _ctx(None, 'p3')],
            _CREDS,
            ErrorQuery(),
        )
        self.assertEqual(1, route.call_count)
        self.assertEqual(
            ['one', 'two'],
            route.calls.last.request.url.params.get_list('project'),
        )
        one, two = results['p1'], results['p2']
        assert not isinstance(one, Exception)
        assert not isinstance(two, Exception)
        self.assertEqual((2, 1), (len(one.errors), len(two.errors)))
        self.assertIsInstance(results['p3'], PluginProjectNotMapped)

    async def test_bulk_forbidden_asks_each_project(self) -> None:
        def answer(request: httpx.Request) -> httpx.Response:
            if request.url.params.get_list('project') == ['one']:
                return httpx.Response(200, json=[_issue('one')])
            return httpx.Response(403)

        respx.get(_ISSUES).mock(side_effect=answer)
        respx.get('https://sentry.io/api/0/projects/acme/two/').respond(404)
        results = await self.errors.list_errors_bulk(
            [_ctx('one', 'p1'), _ctx('two', 'p2')], _CREDS, ErrorQuery()
        )
        self.assertNotIsInstance(results['p1'], Exception)
        self.assertIsInstance(results['p2'], PluginProjectNotMapped)

    async def test_bulk_failure_is_per_project(self) -> None:
        respx.get(_ISSUES).respond(500)
        results = await self.errors.list_errors_bulk(
            [_ctx('one', 'p1')], _CREDS, ErrorQuery()
        )
        self.assertIsInstance(results['p1'], Exception)

    async def test_provider_projects_paginate(self) -> None:
        respx.get(f'{_API}/projects/').mock(
            side_effect=[
                httpx.Response(
                    200,
                    json=[{'id': '1', 'slug': 'a', 'name': 'A'}],
                    headers={
                        'Link': '<https://x>; rel="next"; results="true"; '
                        'cursor="0:100:0"'
                    },
                ),
                httpx.Response(
                    200, json=[{'id': '2', 'slug': 'b', 'name': 'B'}]
                ),
            ]
        )
        projects = await self.errors.list_provider_projects(_ctx(), _CREDS)
        self.assertEqual(['a', 'b'], [p.id for p in projects])


class DetailTests(_Case):
    async def test_get_error(self) -> None:
        route = respx.get(f'{_ISSUES}7/').respond(
            200,
            json=_issue(
                metadata={'value': 'boom'},
                level='error',
                isUnhandled=True,
                firstRelease={'version': 'demo@1'},
                lastRelease={'version': 'demo@2'},
                activity=[
                    {
                        'type': 'note',
                        'data': {'text': 'looking'},
                        'dateCreated': '2026-12-22T00:00:00Z',
                        'user': {'name': 'Sam'},
                    }
                ],
            ),
        )
        respx.get(f'{_ISSUES}7/tags/').respond(
            200,
            json=[
                {
                    'key': 'browser',
                    'name': 'Browser',
                    'totalValues': 9,
                    'topValues': [{'value': 'Firefox', 'count': 9}],
                },
                {
                    'key': 'User',
                    'topValues': [{'value': 'email:a@b.c', 'count': 1}],
                },
            ],
        )
        detail = await self.errors.get_error(
            _ctx(environment='prod'), _CREDS, '7', '14d'
        )
        self.assertEqual(
            'production', route.calls.last.request.url.params['environment']
        )
        self.assertEqual((14, 14), (len(detail.buckets), detail.events))
        self.assertEqual(
            [('Browser', False), ('User', True)],
            [(b.title, b.private) for b in detail.breakdowns],
        )
        self.assertEqual('demo@1', detail.first_release)
        self.assertEqual('demo@2', detail.latest_release)
        self.assertEqual('note: looking', detail.activity[0].text)
        self.assertFalse(detail.handled)

    async def test_issue_of_another_project_is_not_found(self) -> None:
        respx.get(f'{_ISSUES}7/').respond(200, json=_issue('other'))
        with self.assertRaises(PluginResourceNotFound):
            await self.errors.get_error(_ctx(), _CREDS, '7')
        with self.assertRaises(PluginResourceNotFound):
            await self.errors.get_event(_ctx(), _CREDS, '7')

    async def test_bad_ids_make_no_request(self) -> None:
        with self.assertRaises(PluginResourceNotFound):
            await self.errors.get_error(_ctx(), _CREDS, '../7')
        with self.assertRaises(PluginResourceNotFound):
            await self.errors.get_event(_ctx(), _CREDS, '7', '../x')
        self.assertEqual(0, len(respx.calls))

    async def test_get_event(self) -> None:
        respx.get(f'{_ISSUES}7/').respond(200, json=_issue())
        frames = [
            {'function': 'main', 'filename': 'a.py', 'lineNo': 1},
            {
                'function': 'raise_it',
                'filename': 'b.py',
                'lineNo': 2,
                'inApp': True,
                'context': [[1, 'x = None'], [2, 'x[0]']],
                'vars': {'x': None, 'y': "'s'"},
            },
        ]
        respx.get(f'{_ISSUES}7/events/{_EVENT_ID}/').respond(
            200,
            json={
                'eventID': _EVENT_ID,
                'dateCreated': '2026-12-22T00:00:00Z',
                'entries': [
                    {
                        'type': 'exception',
                        'data': {
                            'values': [
                                {'type': 'KeyError', 'value': 'cause'},
                                {
                                    'type': 'TypeError',
                                    'stacktrace': {'frames': frames},
                                },
                            ]
                        },
                    },
                    {
                        'type': 'breadcrumbs',
                        'data': {
                            'values': [
                                {
                                    'category': 'query',
                                    'message': 'SELECT 1',
                                    'timestamp': '2026-12-22T00:00:00Z',
                                    'data': {'rows': 1},
                                }
                            ]
                        },
                    },
                    {
                        'type': 'request',
                        'data': {'method': 'GET', 'url': 'https://x/y'},
                    },
                ],
                'user': {'email': 'a@b.c', 'id': None},
                'contexts': {
                    'runtime': {
                        'type': 'runtime',
                        'name': 'CPython',
                        'version': '3.14',
                    },
                    'trace': {'type': 'trace', 'trace_id': 't1'},
                    'account': {'type': 'default', 'id': 4},
                },
                'context': {'payload': {'a': 1}},
                'tags': [
                    {'key': 'server_name', 'value': 'web-1'},
                    {'key': 'User', 'value': 'email:a@b.c'},
                    {'key': 'URL', 'value': 'https://x/?t=1'},
                ],
                'errors': [
                    {'type': 'js_no_source', 'message': 'No source'},
                    {'type': 'invalid_data', 'message': 'Discarded'},
                ],
            },
        )
        event = await self.errors.get_event(_ctx(), _CREDS, '7', _EVENT_ID)
        self.assertEqual(
            ['TypeError', 'KeyError'], [e.type for e in event.exceptions]
        )
        frame = event.exceptions[0].frames[0]
        self.assertEqual('raise_it', frame.function)
        self.assertEqual([(1, 'x = None'), (2, 'x[0]')], frame.source_lines)
        self.assertEqual({'x': 'null', 'y': "'s'"}, frame.variables)
        self.assertEqual(
            {
                'User': True,
                'Request': True,
                'Runtime': False,
                'Trace': False,
                'account': True,
                'Extra': True,
            },
            {s.title: s.private for s in event.sections},
        )
        self.assertEqual(
            [('server_name', False), ('User', True), ('URL', True)],
            [(t.name, t.private) for t in event.tags],
        )
        self.assertEqual('{"rows": 1}', event.breadcrumbs[0].data)
        self.assertEqual('No source', event.missing_symbols)
