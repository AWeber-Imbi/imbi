"""Tests for the admin dashboard status endpoint."""

import datetime
from unittest import mock

import httpx
from fastapi import testclient

from apps.api.tests import support
from imbi.api import models, settings
from imbi.api.auth import password, permissions
from imbi.api.endpoints import dashboard
from imbi.common import graph, iggy


def _ok_status_handler(request: httpx.Request) -> httpx.Response:
    """MockTransport handler: every /status answers ok with a version."""
    if request.url.path == '/status':
        return httpx.Response(
            200,
            json={'service': 'svc', 'status': 'ok', 'version': '2.8.0'},
        )
    return httpx.Response(404)


_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _patch_async_client(handler) -> mock._patch:
    """Patch the module's httpx.AsyncClient to use a MockTransport."""
    return mock.patch.object(
        dashboard.httpx,
        'AsyncClient',
        lambda *a, **k: _REAL_ASYNC_CLIENT(
            transport=httpx.MockTransport(handler)
        ),
    )


class DashboardStatusEndpointTestCase(support.SharedAppTestCase):
    """Test cases for GET /admin/dashboard/status."""

    def setUp(self) -> None:
        self.test_user = models.User(
            email='admin@example.com',
            display_name='Admin User',
            is_active=True,
            is_admin=True,
            password_hash=password.hash_password('testpassword123'),
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.admin_context = permissions.AuthContext(
            user=self.test_user,
            session_id='test-session',
            auth_method='jwt',
            permissions=set(),
        )

        async def mock_get_current_user():
            return self.admin_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )

        self.mock_db = mock.AsyncMock(spec=graph.Graph)
        self.mock_db.execute.return_value = [{'n': 1}]
        self.test_app.dependency_overrides[graph._inject_graph] = lambda: (
            self.mock_db
        )

        self.client = testclient.TestClient(self.test_app)

        # Datastore client patches.
        self.clickhouse_patch = mock.patch.object(
            dashboard.clickhouse,
            'query',
            new=mock.AsyncMock(return_value=[{'size': 2048}]),
        )
        valkey_client = mock.AsyncMock()
        valkey_client.info = mock.AsyncMock(
            return_value={'redis_version': '7', 'used_memory': 1024}
        )
        self.valkey_patch = mock.patch.object(
            dashboard.valkey, 'get_client', return_value=valkey_client
        )
        self.iggy_ping_patch = mock.patch.object(
            dashboard.iggy, 'ping', new=mock.AsyncMock(return_value=None)
        )
        self.iggy_size_patch = mock.patch.object(
            dashboard.iggy,
            'stored_bytes',
            new=mock.AsyncMock(return_value=512),
        )
        # Postgres size reads the psycopg pool directly; patch the helper
        # rather than mock the async connection/cursor protocol.
        self.pg_size_patch = mock.patch.object(
            dashboard, '_postgres_size', mock.AsyncMock(return_value=4096)
        )
        # All six sibling services configured.
        self.services_patch = mock.patch.object(
            dashboard.settings,
            'get_internal_services',
            return_value=settings.InternalServices(
                assistant_url='http://assistant:8002',
                gateway_url='http://gateway:8003',
                mcp_url='http://mcp:8001',
                scheduler_url='http://scheduler:8005',
                slackbot_url='http://slackbot:8004',
                workflows_url='http://workflows:8006',
            ),
        )
        self.clickhouse_patch.start()
        self.valkey_patch.start()
        self.services_patch.start()
        self.pg_size_patch.start()
        self.iggy_ping_patch.start()
        self.iggy_size_patch.start()
        self.addCleanup(self.clickhouse_patch.stop)
        self.addCleanup(self.valkey_patch.stop)
        self.addCleanup(self.services_patch.stop)
        self.addCleanup(self.pg_size_patch.stop)
        self.addCleanup(self.iggy_ping_patch.stop)
        self.addCleanup(self.iggy_size_patch.stop)

    def test_all_healthy(self) -> None:
        """Every datastore ok and every service up."""
        with _patch_async_client(_ok_status_handler):
            response = self.client.get('/admin/dashboard/status')
        self.assertEqual(200, response.status_code)
        body = response.json()
        self.assertIn('checked_at', body)

        datastores = {d['name']: d for d in body['datastores']}
        self.assertEqual(
            {'PostgreSQL', 'ClickHouse', 'Valkey', 'Iggy'}, set(datastores)
        )
        for entry in datastores.values():
            self.assertEqual('ok', entry['status'])
            self.assertIsNotNone(entry['latency_ms'])
        # Size on disk (or resident memory for Valkey) is surfaced.
        self.assertEqual(4096, datastores['PostgreSQL']['size_bytes'])
        self.assertEqual(2048, datastores['ClickHouse']['size_bytes'])
        self.assertEqual(1024, datastores['Valkey']['size_bytes'])
        self.assertEqual(512, datastores['Iggy']['size_bytes'])

        services = {s['name']: s for s in body['services']}
        self.assertEqual(
            {
                'API',
                'Assistant',
                'Gateway',
                'MCP',
                'Scheduler',
                'Slackbot',
                'Workflows',
            },
            set(services),
        )
        for entry in services.values():
            self.assertEqual('up', entry['status'])
        # API reports its own version without an HTTP hop.
        self.assertEqual(0.0, services['API']['latency_ms'])
        self.assertEqual('2.8.0', services['Assistant']['version'])

    def test_datastore_error_reported(self) -> None:
        """A failing datastore check returns status=error, not a 500."""
        self.mock_db.execute.side_effect = RuntimeError('pool closed')
        with _patch_async_client(_ok_status_handler):
            response = self.client.get('/admin/dashboard/status')
        self.assertEqual(200, response.status_code)
        datastores = {d['name']: d for d in response.json()['datastores']}
        self.assertEqual('error', datastores['PostgreSQL']['status'])
        self.assertEqual('pool closed', datastores['PostgreSQL']['detail'])
        self.assertEqual('ok', datastores['ClickHouse']['status'])

    def test_iggy_error_reported(self) -> None:
        """A failed Iggy ping returns status=error without a size probe."""
        self.iggy_ping_patch.stop()
        self.addCleanup(self.iggy_ping_patch.start)
        with mock.patch.object(
            dashboard.iggy,
            'ping',
            new=mock.AsyncMock(side_effect=RuntimeError('connection reset')),
        ):
            with _patch_async_client(_ok_status_handler):
                response = self.client.get('/admin/dashboard/status')
        self.assertEqual(200, response.status_code)
        datastores = {d['name']: d for d in response.json()['datastores']}
        self.assertEqual('error', datastores['Iggy']['status'])
        self.assertEqual('connection reset', datastores['Iggy']['detail'])
        self.assertEqual('ok', datastores['Valkey']['status'])

    def test_iggy_size_probe_failure_keeps_status_ok(self) -> None:
        """A failed size probe leaves Iggy ok with no size reported."""
        self.iggy_size_patch.stop()
        self.addCleanup(self.iggy_size_patch.start)
        with mock.patch.object(
            dashboard.iggy,
            'stored_bytes',
            new=mock.AsyncMock(side_effect=RuntimeError('no such topic')),
        ):
            with _patch_async_client(_ok_status_handler):
                response = self.client.get('/admin/dashboard/status')
        datastores = {d['name']: d for d in response.json()['datastores']}
        self.assertEqual('ok', datastores['Iggy']['status'])
        self.assertIsNone(datastores['Iggy']['size_bytes'])

    def test_service_down_reported(self) -> None:
        """A non-200 from a service marks it down without failing others."""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == 'gateway':
                return httpx.Response(503)
            return _ok_status_handler(request)

        with _patch_async_client(handler):
            response = self.client.get('/admin/dashboard/status')
        self.assertEqual(200, response.status_code)
        services = {s['name']: s for s in response.json()['services']}
        self.assertEqual('down', services['Gateway']['status'])
        self.assertEqual('up', services['Assistant']['status'])

    def test_unconfigured_service_marked_down(self) -> None:
        """An empty internal URL marks the service down as not configured."""
        self.services_patch.stop()
        with mock.patch.object(
            dashboard.settings,
            'get_internal_services',
            return_value=settings.InternalServices(
                assistant_url='http://assistant:8002',
            ),
        ):
            with _patch_async_client(_ok_status_handler):
                response = self.client.get('/admin/dashboard/status')
        services = {s['name']: s for s in response.json()['services']}
        self.assertEqual('down', services['Slackbot']['status'])
        self.assertEqual('not configured', services['Slackbot']['detail'])
        self.assertEqual('down', services['Scheduler']['status'])
        self.assertEqual('not configured', services['Scheduler']['detail'])
        self.assertEqual('down', services['Workflows']['status'])
        self.assertEqual('not configured', services['Workflows']['detail'])

    def test_requires_permission(self) -> None:
        """A non-admin without admin:dashboard:read is forbidden."""
        self.admin_context.user.is_admin = False
        self.admin_context.permissions = set()
        with _patch_async_client(_ok_status_handler):
            response = self.client.get('/admin/dashboard/status')
        self.assertEqual(403, response.status_code)


class DashboardIggyEndpointTestCase(support.SharedAppTestCase):
    """Test cases for GET /admin/dashboard/iggy."""

    def setUp(self) -> None:
        self.admin_context = permissions.AuthContext(
            user=models.User(
                email='admin@example.com',
                display_name='Admin User',
                is_active=True,
                is_admin=True,
                password_hash=password.hash_password('testpassword123'),
                created_at=datetime.datetime.now(datetime.UTC),
            ),
            session_id='test-session',
            auth_method='jwt',
            permissions=set(),
        )

        async def mock_get_current_user():
            return self.admin_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )
        self.client = testclient.TestClient(self.test_app)
        self.topic_status = self.enterContext(
            mock.patch.object(
                dashboard.iggy,
                'topic_status',
                new=mock.AsyncMock(
                    return_value=[
                        iggy.TopicStatus(
                            stream='operations_log',
                            topic='deployments',
                            messages=223,
                            current_offset=222,
                            size_bytes=4096,
                            consumer_group='operations_log',
                            members=2,
                            members_owning=1,
                        )
                    ]
                ),
            )
        )

    def test_returns_each_topic(self) -> None:
        response = self.client.get('/admin/dashboard/iggy')
        self.assertEqual(200, response.status_code)
        [topic] = response.json()['topics']
        self.assertEqual('operations_log', topic['stream'])
        self.assertEqual(222, topic['current_offset'])
        self.assertEqual(2, topic['members'])
        self.assertEqual(1, topic['members_owning'])
        # Iggy cannot return a group offset over HTTP yet.
        self.assertIsNone(topic['stored_offset'])
        self.assertIsNone(topic['lag'])

    def test_iggy_failure_is_503(self) -> None:
        self.topic_status.side_effect = RuntimeError('disconnected')
        response = self.client.get('/admin/dashboard/iggy')
        self.assertEqual(503, response.status_code)

    def test_requires_permission(self) -> None:
        self.admin_context.user.is_admin = False
        response = self.client.get('/admin/dashboard/iggy')
        self.assertEqual(403, response.status_code)


class DashboardMetricsEndpointTestCase(support.SharedAppTestCase):
    """Test cases for GET /admin/dashboard/metrics."""

    def setUp(self) -> None:
        self.test_user = models.User(
            email='admin@example.com',
            display_name='Admin User',
            is_active=True,
            is_admin=True,
            password_hash=password.hash_password('testpassword123'),
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.admin_context = permissions.AuthContext(
            user=self.test_user,
            session_id='test-session',
            auth_method='jwt',
            permissions=set(),
        )

        async def mock_get_current_user():
            return self.admin_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )
        # The PR series scopes to non-archived projects read from the graph.
        self.mock_db = mock.AsyncMock(spec=graph.Graph)
        self.mock_db.execute.return_value = [{'id': '"proj-1"'}]
        self.test_app.dependency_overrides[graph._inject_graph] = lambda: (
            self.mock_db
        )
        org_ids = mock.patch.object(
            dashboard.permissions,
            'member_organizations',
            new=mock.AsyncMock(return_value={'acme': 'org-1'}),
        )
        org_ids.start()
        self.addCleanup(org_ids.stop)
        self.client = testclient.TestClient(self.test_app)

    def test_metrics_ops_log_reads_only_the_caller_orgs(self) -> None:
        query = mock.AsyncMock(return_value=[])
        with mock.patch.object(dashboard.clickhouse, 'query', query):
            response = self.client.get('/admin/dashboard/metrics')
        self.assertEqual(200, response.status_code, response.text)
        calls = [
            call
            for call in query.call_args_list
            if 'FROM operations_log' in call.args[0]
        ]
        self.assertEqual(3, len(calls))
        for call in calls:
            self.assertIn(
                'organization_id IN {org_ids:Array(String)}', call.args[0]
            )
            self.assertEqual(['org-1'], call.args[1]['org_ids'])

    def test_metrics_deployments_skip_release_rows(self) -> None:
        """Released rows count as releases, not deployments."""
        query = mock.AsyncMock(return_value=[])
        with mock.patch.object(dashboard.clickhouse, 'query', query):
            response = self.client.get('/admin/dashboard/metrics')
        self.assertEqual(200, response.status_code, response.text)
        self.assertIn(
            "environment_slug != ''", query.call_args_list[0].args[0]
        )
        releases_sql = query.call_args_list[1].args[0]
        self.assertIn("entry_type = 'Released'", releases_sql)
        self.assertIn("!= 'blocker-deleted'", releases_sql)
        self.assertIn('GROUP BY project_id, version', releases_sql)

    def test_metrics_aggregates_and_aligns_daily(self) -> None:
        now = datetime.datetime.now(datetime.UTC).date()
        yesterday = (now - datetime.timedelta(days=1)).isoformat()
        today = now.isoformat()
        # gather() evaluates args in order: deploys, releases, events,
        # ops, prs. The deploys scan carries the env rollup too.
        query = mock.AsyncMock(
            side_effect=[
                [
                    {
                        'day': today,
                        'org_id': 'org-1',
                        'slug': 'production',
                        'c': 4,
                    },
                    {
                        'day': yesterday,
                        'org_id': 'org-1',
                        'slug': 'staging',
                        'c': 2,
                    },
                ],
                [{'day': yesterday, 'c': 7}, {'day': today, 'c': 3}],
                [{'day': today, 'c': 5}],
                [{'day': today, 'c': 8}],
                [{'day': today, 'c': 2}],
            ]
        )
        with mock.patch.object(dashboard.clickhouse, 'query', query):
            response = self.client.get('/admin/dashboard/metrics')
        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual(6, body['deployments']['total'])
        self.assertEqual(10, body['releases']['total'])
        self.assertEqual(5, body['events']['total'])
        self.assertEqual(8, body['ops_log']['total'])
        self.assertEqual(2, body['pull_requests']['total'])
        # Seven daily buckets, each row on its own day.
        self.assertEqual([0, 0, 0, 0, 0, 2, 4], body['deployments']['daily'])
        self.assertEqual([0, 0, 0, 0, 0, 7, 3], body['releases']['daily'])
        # Environments derived from the same scan, sorted by count desc.
        self.assertEqual(
            [
                {'slug': 'production', 'count': 4},
                {'slug': 'staging', 'count': 2},
            ],
            body['deployments_by_environment'],
        )

    def test_metrics_environments_are_of_the_selected_org(self) -> None:
        """The series cover all orgs; the rollup only the org given."""
        today = datetime.datetime.now(datetime.UTC).date().isoformat()
        query = mock.AsyncMock(
            side_effect=[
                [
                    {
                        'day': today,
                        'org_id': 'org-1',
                        'slug': 'production',
                        'c': 5,
                    },
                    {
                        'day': today,
                        'org_id': 'org-2',
                        'slug': 'production',
                        'c': 10,
                    },
                ],
                [],
                [],
                [],
                [],
            ]
        )
        orgs = mock.AsyncMock(return_value={'acme': 'org-1', 'beta': 'org-2'})
        with (
            mock.patch.object(dashboard.clickhouse, 'query', query),
            mock.patch.object(
                dashboard.permissions, 'member_organizations', orgs
            ),
        ):
            response = self.client.get(
                '/admin/dashboard/metrics', params={'org': 'acme'}
            )
        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual(15, body['deployments']['total'])
        self.assertEqual(
            [{'slug': 'production', 'count': 5}],
            body['deployments_by_environment'],
        )
        orgs.assert_awaited_once()

    def test_metrics_pr_series_skips_drafts_and_archived(self) -> None:
        query = mock.AsyncMock(return_value=[])
        with mock.patch.object(dashboard.clickhouse, 'query', query):
            response = self.client.get('/admin/dashboard/metrics')
        self.assertEqual(200, response.status_code, response.text)
        pr_sql = query.call_args_list[4].args[0]
        self.assertIn('FROM pull_requests FINAL', pr_sql)
        self.assertIn('AND NOT draft', pr_sql)
        self.assertIn(
            'project_id IN (SELECT project_id FROM project_ids)', pr_sql
        )
        self.assertEqual(
            ['proj-1'], query.call_args_list[4].kwargs['project_ids']
        )
        cypher = self.mock_db.execute.call_args.args[0]
        self.assertIn('coalesce(p.archived, false) = false', cypher)

    def test_metrics_empty(self) -> None:
        query = mock.AsyncMock(return_value=[])
        with mock.patch.object(dashboard.clickhouse, 'query', query):
            response = self.client.get('/admin/dashboard/metrics')
        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual(0, body['events']['total'])
        self.assertEqual([0] * 7, body['ops_log']['daily'])
        self.assertEqual([], body['deployments_by_environment'])

    def test_metrics_days_are_in_the_requester_zone(self) -> None:
        """8 PM in New York on 10 November ends the window on the 10th."""
        now = datetime.datetime(2026, 11, 11, 1, tzinfo=datetime.UTC)
        query = mock.AsyncMock(
            side_effect=[[], [], [], [], [{'day': '2026-11-10', 'c': 3}]]
        )
        with (
            mock.patch.object(dashboard.clickhouse, 'query', query),
            mock.patch.object(
                dashboard.datetime, 'datetime', wraps=datetime.datetime
            ) as dt,
        ):
            dt.now.side_effect = now.astimezone
            response = self.client.get(
                '/admin/dashboard/metrics',
                params={'tz': 'America/New_York'},
            )
        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual(3, body['pull_requests']['daily'][-1])
        self.assertEqual(
            datetime.datetime.fromisoformat(body['since']),
            datetime.datetime(2026, 11, 4, 5, tzinfo=datetime.UTC),
        )
        for call in query.call_args_list:
            self.assertIn('{tz:String}', call.args[0])
            self.assertEqual('America/New_York', call.args[1]['tz'])

    def test_metrics_rejects_an_unknown_time_zone(self) -> None:
        response = self.client.get(
            '/admin/dashboard/metrics', params={'tz': 'Mars/Olympus'}
        )
        self.assertEqual(422, response.status_code)
        self.assertEqual(['query', 'tz'], response.json()['detail'][0]['loc'])

    def test_metrics_requires_permission(self) -> None:
        self.admin_context.user.is_admin = False
        self.admin_context.permissions = set()
        response = self.client.get('/admin/dashboard/metrics')
        self.assertEqual(403, response.status_code)


class OrgDashboardMetricsEndpointTestCase(support.SharedAppTestCase):
    """Test cases for GET /organizations/{org_slug}/dashboard/metrics."""

    URL = '/organizations/acme/dashboard/metrics'

    def setUp(self) -> None:
        self.context = permissions.AuthContext(
            user=models.User(
                email='member@example.com',
                display_name='Member',
                is_active=True,
                is_admin=False,
                created_at=datetime.datetime.now(datetime.UTC),
            ),
            session_id='test-session',
            auth_method='jwt',
            permissions={'project:read'},
        )
        self.test_app.dependency_overrides[permissions.get_current_user] = (
            lambda: self.context
        )
        self.mock_db = mock.AsyncMock(spec=graph.Graph)
        self.mock_db.execute.return_value = [{'id': '"proj-1"'}]
        self.test_app.dependency_overrides[graph._inject_graph] = lambda: (
            self.mock_db
        )
        support.as_org_member(self.test_app, 'org-1')
        self.client = testclient.TestClient(self.test_app)

    def test_counts_only_the_organization(self) -> None:
        today = datetime.datetime.now(datetime.UTC).date().isoformat()
        query = mock.AsyncMock(
            side_effect=[
                [{'day': today, 'org_id': 'org-1', 'slug': 'prod', 'c': 3}],
                [],
                [{'day': today, 'c': 5}],
                [],
                [],
            ]
        )
        with mock.patch.object(dashboard.clickhouse, 'query', query):
            response = self.client.get(self.URL)
        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual(5, body['events']['total'])
        self.assertEqual(
            [{'slug': 'prod', 'count': 3}], body['deployments_by_environment']
        )
        self.assertEqual(5, len(query.call_args_list))
        for call in query.call_args_list:
            self.assertEqual(['org-1'], call.args[1]['org_ids'])
        self.assertEqual(
            {'org_ids': ['org-1']}, self.mock_db.execute.call_args.args[1]
        )

    def test_requires_project_read(self) -> None:
        self.context.permissions = set()
        response = self.client.get(self.URL)
        self.assertEqual(403, response.status_code)
