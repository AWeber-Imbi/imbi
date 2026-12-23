"""Tests for the error tracking endpoints."""

import asyncio
import datetime
import typing
import uuid
from unittest import mock

import fastapi
from fastapi import testclient

from apps.api.tests import support
from apps.api.tests.endpoints import test_agent_task_harness
from imbi.api import models, tickets
from imbi.api.auth import password, permissions
from imbi.api.endpoints import project_errors
from imbi.api.plugins.assignments import projects_bindings
from imbi.api.plugins.resolution import ResolvedCapability
from imbi.api.tickets import store as task_store
from imbi.common import graph
from imbi.common.plugins import errors as plugin_errors
from imbi.common.plugins.base import (
    ErrorBreadcrumb,
    ErrorBreakdown,
    ErrorDetail,
    ErrorEvent,
    ErrorException,
    ErrorField,
    ErrorFrame,
    ErrorList,
    ErrorReplay,
    ErrorRow,
    ErrorsCapability,
    ErrorSection,
    ProviderProject,
)

_MODULE = 'imbi.api.endpoints.project_errors'
_NOW = datetime.datetime.now(datetime.UTC)


class _Handler(ErrorsCapability):
    #: Raised by every call when set.
    error: typing.ClassVar[Exception | None] = None
    calls: typing.ClassVar[list[str]] = []

    def _row(self, error_id: str, events: int) -> ErrorRow:
        return ErrorRow(
            id=error_id,
            title='Boom',
            status='unresolved',
            events=events,
            first_seen=_NOW,
            url='https://example.com/1',
        )

    async def list_errors(self, ctx, credentials, query):  # type: ignore[no-untyped-def,override]
        if self.error:
            raise self.error
        if ctx.project_id == 'unmapped':
            raise plugin_errors.PluginProjectNotMapped()
        self.calls.append(ctx.project_id)
        return ErrorList(errors=[self._row('a', 1), self._row('b', 5)])

    async def list_provider_projects(self, ctx, credentials):  # type: ignore[no-untyped-def,override]
        if self.error:
            raise self.error
        return [ProviderProject(id=ctx.project_slug, name='Linked')]

    async def get_error(self, ctx, credentials, error_id, range='7d'):  # type: ignore[no-untyped-def,override]
        return ErrorDetail(
            **self._row(error_id, 3).model_dump(),
            breakdowns=[
                ErrorBreakdown(title='URL', values=[], private=True),
                ErrorBreakdown(title='browser', values=[]),
            ],
        )

    async def get_event(  # type: ignore[no-untyped-def,override]
        self, ctx, credentials, error_id, selector='recommended'
    ):
        return ErrorEvent(
            id='e1',
            exceptions=[
                ErrorException(
                    type='ValueError',
                    frames=[ErrorFrame(line=1, variables={'pw': 'x'})],
                )
            ],
            sections=[
                ErrorSection(title='User', fields=[], private=True),
                ErrorSection(title='Runtime', fields=[]),
            ],
            tags=[
                ErrorField(name='page', value='/a?token=x', private=True),
                ErrorField(name='os', value='linux'),
            ],
            breadcrumbs=[ErrorBreadcrumb(message='secret')],
            replays=[ErrorReplay(id='r', url='https://example.com/r')],
        )


def _resolved() -> ResolvedCapability:
    return ResolvedCapability(
        integration_id='sentry',
        integration_slug='sentry',
        plugin_slug='sentry',
        kind='errors',
        entry=mock.Mock(),
        capability_cls=_Handler,
        integration={'slug': 'sentry', 'name': 'Sentry'},
        integration_options={},
        capability_options={},
        encrypted_credentials={},
    )


def _project(project_id: str = 'p1') -> project_errors._Project:
    return project_errors._Project(
        project_id, project_id, project_id, 'team', 'Team', {}, []
    )


class _FakeValkey:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def set(self, key: str, value: str, ex: int) -> None:
        self.data[key] = value


class ProjectErrorsTestCase(support.SharedAppTestCase):
    def setUp(self) -> None:
        user = models.User(
            email='dev@example.com',
            display_name='Dev',
            is_active=True,
            password_hash=password.hash_password('testpassword123'),
            created_at=_NOW,
        )
        self.auth = permissions.AuthContext(
            user=user,
            session_id='s',
            auth_method='jwt',
            permissions={'error:read', 'project:read'},
        )

        async def current_user() -> permissions.AuthContext:
            return self.auth

        support.as_org_member(self.test_app)
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = current_user
        overrides[graph._inject_graph] = lambda: mock.AsyncMock(
            spec=graph.Graph
        )
        self.store = mock.AsyncMock(spec=task_store.TicketStore)
        self.store.error_link.return_value = None
        overrides[tickets._inject_store] = lambda: self.store
        _Handler.error = None
        _Handler.calls = []
        self._patch(
            'resolve_capability', mock.AsyncMock(return_value=_resolved())
        )
        self._patch('_projects', mock.AsyncMock(return_value=[_project()]))
        self._patch(
            'decrypt_integration_credentials',
            mock.Mock(return_value={'token': 'x'}),
        )
        self.query = self._patch(
            'clickhouse.query', mock.AsyncMock(return_value=[])
        )
        self._patch('valkey.get_client', mock.Mock(return_value=_FakeValkey()))
        self.client = testclient.TestClient(self.test_app)

    def _patch(self, name: str, value: typing.Any) -> typing.Any:
        patcher = mock.patch(f'{_MODULE}.{name}', value)
        patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def url(self, path: str = '') -> str:
        return f'/organizations/o/projects/p1/errors/{path}'

    def test_list_is_sorted_and_cached(self) -> None:
        url = self.url('?sort=events&direction=asc')
        first, response = self.client.get(url), self.client.get(url)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual([e['id'] for e in data['errors']], ['a', 'b'])
        self.assertEqual(data['provider'], 'sentry')
        self.assertEqual(_Handler.calls, ['p1'])

    def test_provider_failures_have_codes(self) -> None:
        for error, status, code in (
            (plugin_errors.PluginProjectNotMapped(), 409, 'not_mapped'),
            (plugin_errors.PluginAuthenticationFailed(), 502, 'credentials'),
            (plugin_errors.PluginCredentialsMissing(), 502, 'credentials'),
            (plugin_errors.PluginResourceNotFound(), 404, 'not_found'),
            (plugin_errors.PluginRateLimited(0), 503, 'rate_limited'),
            (plugin_errors.PluginTimeoutError(), 504, 'timeout'),
            (TimeoutError(), 504, 'timeout'),
            (plugin_errors.PluginQueryInvalid(), 400, 'query_invalid'),
            (RuntimeError('boom'), 502, 'provider_error'),
        ):
            with self.subTest(error=type(error).__name__):
                _Handler.error = error
                response = self.client.get(self.url())
                self.assertEqual(response.status_code, status, response.text)
                self.assertEqual(response.json()['detail']['error'], code)

    def test_not_connected(self) -> None:
        self._patch(
            'resolve_capability',
            mock.AsyncMock(side_effect=fastapi.HTTPException(404, 'none')),
        )
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()['detail']['error'], 'not_connected')

    def test_provider_projects_need_project_write(self) -> None:
        url = self.url('provider-projects?source=sentry')
        self.assertEqual(self.client.get(url).status_code, 403)
        self.auth.permissions = {'project:write'}
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), [{'id': 'p1', 'name': 'Linked'}])
        _Handler.error = plugin_errors.PluginTimeoutError()
        response = self.client.get(url)
        self.assertEqual(response.json()['detail']['error'], 'timeout')

    def test_needs_error_read(self) -> None:
        self.auth.permissions = {'project:read'}
        self.assertEqual(self.client.get(self.url()).status_code, 403)

    def test_event_is_redacted_without_the_permission(self) -> None:
        data = self.client.get(self.url('sentry/all/1/event')).json()
        self.assertTrue(data['redacted'])
        self.assertEqual([s['title'] for s in data['sections']], ['Runtime'])
        self.assertEqual([t['name'] for t in data['tags']], ['os'])
        self.assertEqual(data['breadcrumbs'], [])
        self.assertEqual(data['replays'], [])
        self.assertEqual(data['exceptions'][0]['frames'][0]['variables'], {})

    def test_event_is_complete_with_the_permission(self) -> None:
        self.auth.permissions = {'error:read', 'error:sensitive:read'}
        data = self.client.get(self.url('sentry/all/1/event')).json()
        self.assertFalse(data['redacted'])
        self.assertEqual(len(data['sections']), 2)
        self.assertEqual(len(data['tags']), 2)
        self.assertEqual(
            data['exceptions'][0]['frames'][0]['variables'], {'pw': 'x'}
        )

    def test_detail(self) -> None:
        self.query.return_value = [
            {
                'occurred_at': _NOW.replace(tzinfo=None),
                'version': '1.0',
                'environment_slug': 'production',
            }
        ]
        ticket_id = uuid.uuid4()
        self.store.error_link.return_value = {
            'id': ticket_id,
            'short_id': 'T-7',
        }
        response = self.client.get(self.url('sentry/all/1'))
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data['detail']['id'], '1')
        self.assertEqual(data['deployments'][0]['version'], '1.0')
        self.assertEqual(data['ticket'], {'id': str(ticket_id), 'key': 'T-7'})
        self.assertEqual(data['first_seen_after']['version'], '1.0')
        self.assertEqual(
            [b['title'] for b in data['detail']['breakdowns']], ['browser']
        )
        self.auth.permissions = {'error:read', 'error:sensitive:read'}
        data = self.client.get(self.url('sentry/all/1')).json()
        self.assertEqual(len(data['detail']['breakdowns']), 2)

    def test_detail_names_the_deployment_and_the_repository(self) -> None:
        project = _project()._replace(
            links={'github-repository': 'https://github.com/o/r'}
        )
        self._patch('_projects', mock.AsyncMock(return_value=[project]))
        self.query.return_value = [
            {
                'occurred_at': _NOW - datetime.timedelta(minutes=minutes),
                'version': version,
                'environment_slug': 'production',
            }
            for minutes, version in ((90, '1.0'), (30, '1.1'))
        ]
        data = self.client.get(self.url('sentry/all/1')).json()
        self.assertEqual(data['first_seen_after']['version'], '1.1')
        self.assertEqual(
            data['detail']['repository_url'], 'https://github.com/o/r'
        )

    def test_slow_project_does_not_fail_the_others(self) -> None:
        class Slow(_Handler):
            async def list_errors(self, ctx, credentials, query):  # type: ignore[no-untyped-def,override]
                if ctx.project_id == 'slow':
                    await asyncio.sleep(60)
                return await super().list_errors(ctx, credentials, query)

        resolved = _resolved()._replace(capability_cls=Slow)
        self._patch(
            '_projects',
            mock.AsyncMock(return_value=[_project(i) for i in ('p1', 'slow')]),
        )
        self._patch(
            'resolve_projects_capabilities',
            mock.AsyncMock(
                return_value={'p1': [resolved], 'slow': [resolved]}
            ),
        )
        with mock.patch(f'{_MODULE}.plugins.PLUGIN_TIMEOUT_SECONDS', 0.2):
            data = self.client.get('/organizations/o/errors/').json()
        self.assertEqual(
            [(f['project_id'], f['reason']) for f in data['failed']],
            [('slow', 'timeout')],
        )
        self.assertEqual({r['project_id'] for r in data['rows']}, {'p1'})

    def test_link_needs_ticket_create_and_a_ticket(self) -> None:
        url = self.url('sentry/all/1/ticket')
        response = self.client.put(url, json={'ticket_id': 'T-1'})
        self.assertEqual(response.status_code, 403)
        self.auth.permissions = {'error:read', 'ticket:create'}
        self.store.set_error_link.return_value = None
        response = self.client.put(url, json={'ticket_id': 'T-1'})
        self.assertEqual(response.status_code, 422, response.text)

    def test_organization_page(self) -> None:
        self._patch(
            '_projects',
            mock.AsyncMock(
                return_value=[_project(i) for i in ('p1', 'unmapped', 'none')]
            ),
        )
        self._patch(
            'resolve_projects_capabilities',
            mock.AsyncMock(
                return_value={
                    'p1': [_resolved()],
                    'unmapped': [_resolved()],
                    'none': [],
                }
            ),
        )
        self.query.side_effect = [
            [{'project_id': 'p1', 'at': _NOW}],
            [
                {
                    'project_id': 'p1',
                    'occurred_at': _NOW - datetime.timedelta(minutes=5),
                }
            ],
        ]
        response = self.client.get('/organizations/o/errors/?sort=events')
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data['source'], 'sentry')
        self.assertEqual([r['id'] for r in data['rows']], ['b', 'a'])
        self.assertTrue(data['rows'][0]['started_after_deploy'])
        self.assertFalse(data['truncated'])
        self.assertEqual(
            [p['name'] for p in data['unconnected']], ['none', 'unmapped']
        )
        self.assertEqual(data['failed'], [])
        (project,) = data['projects']
        self.assertEqual(
            project['counts'],
            {
                'sentry': {
                    'errors': 2,
                    'events': 6,
                    'errors_partial': False,
                    'events_partial': False,
                }
            },
        )

    def test_organization_page_names_failed_projects(self) -> None:
        _Handler.error = plugin_errors.PluginAuthenticationFailed()
        self._patch(
            'resolve_projects_capabilities',
            mock.AsyncMock(return_value={'p1': [_resolved()]}),
        )
        data = self.client.get('/organizations/o/errors/').json()
        self.assertEqual(data['failed'][0]['reason'], 'credentials')
        self.assertEqual(data['failed'][0]['source'], 'sentry')


class ErrorStorageTests(test_agent_task_harness.HarnessTestCase):
    """The real graph queries and the ticket link table."""

    async def test_link_is_scoped_to_the_organization(self) -> None:
        actor = task_store.Actor('human', self.email, 'web')
        key = ('p1', 'sentry', 'all', '1')
        for ticket in ('t-1', self.task['id']):
            row = await self.store.set_error_link(
                self.org, ticket, *key, actor
            )
            assert row is not None
            self.assertEqual(row['short_id'], 'T-1')
        found = await self.store.error_link(self.org, *key)
        assert found is not None
        self.assertEqual(str(found['id']), self.task['id'])
        # The same error, read with an environment filter.
        filtered = await self.store.error_link(
            self.org, 'p1', 'sentry', 'production', '1'
        )
        assert filtered is not None
        self.assertEqual(str(filtered['id']), self.task['id'])
        self.assertIsNone(await self.store.error_link('other', *key))
        self.assertIsNone(
            await self.store.set_error_link('other', 'T-1', *key, actor)
        )

    async def test_projects_and_bindings(self) -> None:
        pid = f'p-{uuid.uuid4().hex}'
        iid = f'i-{uuid.uuid4().hex}'
        await self.graph.execute(
            'MATCH (o:Organization {{slug: {org}}}) '
            'CREATE (t:Team {{id: {pid}, slug: {pid}, name: "Core"}})'
            '-[:BELONGS_TO]->(o) '
            'CREATE (p:Project {{id: {pid}, slug: "api", name: "API"}})'
            '-[:OWNED_BY]->(t) '
            'CREATE (i:Integration {{id: {iid}, slug: {iid}, plugin: "x",'
            ' capabilities: {caps}}})-[:BELONGS_TO]->(o) '
            'CREATE (p)-[:EXISTS_IN {{identifier: "42"}}]->(i) '
            'CREATE (p)-[:USES {{capability: "errors",'
            ' options: {options}}}]->(i) RETURN 1 AS ok',
            {
                'org': self.org,
                'pid': pid,
                'iid': iid,
                'caps': '{"errors": {"enabled": true}}',
                'options': '{"a": 1}',
            },
            ['ok'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (n) WHERE n.id IN [{pid}, {iid}] DETACH DELETE n'
            ' RETURN 1 AS ok',
            {'pid': pid, 'iid': iid},
            ['ok'],
        )
        for project_id in ('', pid):
            found = await project_errors._projects(
                self.graph, self.org, project_id
            )
            # The harness organization already has a project.
            (project,) = [p for p in found if p.id == pid]
            self.assertEqual(
                (project.name, project.team_name), ('API', 'Core')
            )
            self.assertEqual(project.connections[0].identifier, '42')
        self.assertEqual(
            await project_errors._projects(self.graph, 'other', pid), []
        )
        bindings = await asyncio.wait_for(
            projects_bindings(self.graph, self.org, [pid], 'errors'), 30
        )
        (binding,) = bindings[pid]
        self.assertEqual(binding.capability_options, {'a': 1})
