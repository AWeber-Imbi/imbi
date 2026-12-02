"""Tests for the organization (ad-hoc) logs endpoints."""

import asyncio
import contextlib
import datetime
import typing
from unittest import mock

from fastapi import testclient

from apps.api.tests import support
from imbi.api import models
from imbi.api.auth import password, permissions
from imbi.api.identity import host_integration
from imbi.api.plugins import resolution
from imbi.common import graph
from imbi.common.plugins import base, errors, registry

BASE = '/organizations/myorg/logs/'
TWO_ENVS = BASE + '?environment=production&environment=staging'

#: The contexts and queries that the fake handler received.
CALLS: list[tuple[base.PluginContext, base.LogQuery]] = []


class _FakeLogs(base.LogsCapability):
    async def search(self, ctx, credentials, query):  # type: ignore[override]
        CALLS.append((ctx, query))
        return base.LogResult(
            entries=[
                base.LogEntry(
                    timestamp=datetime.datetime(
                        2026, 1, 1, tzinfo=datetime.UTC
                    ),
                    message=f'hello {ctx.environment}',
                    level='INFO',
                    service='svc',
                    raw={},
                )
            ],
            total=1,
        )

    async def histogram(  # type: ignore[override]
        self, ctx, credentials, query, bucket_count
    ):
        CALLS.append((ctx, query))
        return [
            base.LogHistogramBucket(
                timestamp=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
                count=2,
            )
        ]

    async def schema(self, ctx, credentials):  # type: ignore[override]
        return [{'name': 'level', 'type': 'string'}]


class _BadQueryLogs(_FakeLogs):
    async def search(self, ctx, credentials, query):  # type: ignore[override]
        raise errors.PluginQueryInvalid('bad query')


def _entry(
    hints: dict[str, typing.Any] | None = None,
    handler: type[base.LogsCapability] = _FakeLogs,
) -> registry.RegistryEntry:
    if hints is None:
        hints = {'supports_adhoc': True, 'supports_histogram': True}
    return support.registry_entry(
        base.PluginManifest(
            slug='logzio',
            name='Logz.io',
            capabilities=[
                base.Capability(
                    kind='logs', label='Logs', handler=handler, hints=hints
                )
            ],
        )
    )


def _integration(
    iid: str, *, enabled: bool = True, **logs_state: typing.Any
) -> dict[str, typing.Any]:
    return {
        'id': iid,
        'slug': f'{iid}-slug',
        'name': f'{iid} name',
        'plugin': 'logzio',
        'options': {},
        'encrypted_credentials': {'token': 'x'},
        'capabilities': {'logs': {'enabled': enabled, **logs_state}},
    }


class OrgLogsTestCase(support.SharedAppTestCase):
    def setUp(self) -> None:
        CALLS.clear()
        self.auth_context = permissions.AuthContext(
            user=models.User(
                email='dev@example.com',
                display_name='Dev',
                is_active=True,
                is_admin=False,
                password_hash=password.hash_password('testpassword123'),
                created_at=datetime.datetime.now(datetime.UTC),
            ),
            session_id='test-session',
            auth_method='jwt',
            permissions={'logs:read'},
        )

        async def current_user() -> permissions.AuthContext:
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            current_user
        )
        self.mock_db = mock.AsyncMock(spec=graph.Graph)
        self.test_app.dependency_overrides[graph._inject_graph] = lambda: (
            self.mock_db
        )
        self.integrations: dict[str, dict[str, typing.Any]] = {
            'i1': _integration('i1')
        }
        self.entry = _entry()
        self.plugin_enabled = True

    @contextlib.contextmanager
    def _patches(self) -> typing.Iterator[None]:
        async def org_integrations(_db: object, org_slug: str) -> object:
            self.assertEqual(org_slug, 'myorg')
            return self.integrations

        async def enabled_map(_db: object) -> dict[str, bool]:
            return {'logzio': self.plugin_enabled}

        with (
            mock.patch(
                'imbi.api.plugins.assignments.org_integrations',
                side_effect=org_integrations,
            ),
            mock.patch(
                'imbi.api.plugins.resolution.get_plugin',
                return_value=self.entry,
            ),
            mock.patch(
                'imbi.api.plugins.assignments.get_plugin',
                return_value=self.entry,
            ),
            mock.patch(
                'imbi.api.plugins.resolution.get_enabled_map',
                side_effect=enabled_map,
            ),
            mock.patch(
                'imbi.api.endpoints.org_logs.decrypt_integration_credentials',
                return_value={'token': 'x'},
            ),
        ):
            yield

    def _get(self, path: str, member: bool = True) -> typing.Any:
        if member:
            support.as_org_member(self.test_app)
        with self._patches(), testclient.TestClient(self.test_app) as client:
            return client.get(path)

    def _two_envs(self) -> None:
        self.mock_db.execute.return_value = [
            {'slug': 'production'},
            {'slug': 'staging'},
        ]

    def test_sources_lists_adhoc_integrations(self) -> None:
        self.integrations['i1']['capabilities']['logs']['options'] = {
            'default_environments': 'production, staging'
        }
        response = self._get(BASE + 'sources')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            [
                {
                    'slug': 'i1-slug',
                    'name': 'i1 name',
                    'plugin': 'logzio',
                    'supports_histogram': True,
                    'default_environments': ['production', 'staging'],
                    'query_help': None,
                }
            ],
        )

    def test_sources_returns_query_help_hint(self) -> None:
        self.entry = _entry(
            {'supports_adhoc': True, 'query_help': 'A Lucene query.'}
        )
        response = self._get(BASE + 'sources')
        self.assertEqual(response.json()[0]['query_help'], 'A Lucene query.')

    def test_sources_filter(self) -> None:
        def no_hint() -> None:
            self.entry = _entry({'supports_histogram': True})

        def capability_disabled() -> None:
            self.integrations['i1'] = _integration('i1', enabled=False)

        def plugin_disabled() -> None:
            self.plugin_enabled = False

        for change in (no_hint, capability_disabled, plugin_disabled):
            with self.subTest(change.__name__):
                self.setUp()
                change()
                response = self._get(BASE + 'sources')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), [])
                self.assertEqual(self._get(BASE).status_code, 404)

    def test_adhoc_hint_names_required_option(self) -> None:
        self.entry = _entry({'supports_adhoc': 'adhoc_groups'})
        for options, listed in (
            ({}, False),
            ({'adhoc_groups': '  '}, False),
            ({'adhoc_groups': '/shared'}, True),
        ):
            with self.subTest(options=options):
                self.integrations['i1'] = _integration('i1', options=options)
                response = self._get(BASE + 'sources')
                self.assertEqual(len(response.json()), int(listed))
                self.assertEqual(
                    self._get(BASE).status_code, 200 if listed else 404
                )

    def test_ambiguous_source_returns_400(self) -> None:
        self.integrations['i2'] = _integration('i2')
        response = self._get(BASE)
        self.assertEqual(response.status_code, 400)
        self.assertIn('?source=', response.json()['detail'])
        for source in ('i2-slug', 'i2'):
            with self.subTest(source):
                response = self._get(f'{BASE}?source={source}')
                self.assertEqual(response.status_code, 200)

    def test_unknown_source_returns_404(self) -> None:
        response = self._get(BASE + '?source=nope')
        self.assertEqual(response.status_code, 404)

    def test_without_logs_read_returns_403(self) -> None:
        self.auth_context.permissions = {'project:logs:read'}
        for path in ('sources', '', 'histogram', 'schema'):
            with self.subTest(path):
                self.assertEqual(self._get(BASE + path).status_code, 403)

    def test_non_member_returns_403(self) -> None:
        self.mock_db.execute.return_value = [{'id': 'org-1', 'member': False}]
        response = self._get(BASE, member=False)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(CALLS, [])

    def test_adhoc_context_has_no_project(self) -> None:
        response = self._get(BASE + '?q=status:500')
        self.assertEqual(response.status_code, 200)
        ctx, query = CALLS[0]
        self.assertEqual(ctx.project_id, '')
        self.assertEqual(ctx.project_slug, '')
        self.assertTrue(ctx.adhoc)
        self.assertEqual(ctx.org_slug, 'myorg')
        self.assertEqual(ctx.org_id, 'org-1')
        self.assertEqual(query.query, 'status:500')
        self.assertEqual(response.json()['entries'][0]['service'], 'svc')

    def test_q_passed_to_histogram(self) -> None:
        response = self._get(BASE + 'histogram?q=status:500')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()[0]['count'], 2)
        self.assertEqual(CALLS[0][1].query, 'status:500')

    def test_multi_env_fan_out(self) -> None:
        self._two_envs()
        response = self._get(TWO_ENVS)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            sorted(e['message'] for e in response.json()['entries']),
            ['hello production', 'hello staging'],
        )

    def test_reversed_time_range_returns_400(self) -> None:
        times = (
            '?start_time=2026-01-02T00:00:00Z&end_time=2026-01-01T00:00:00Z'
        )
        for path in (BASE, BASE + 'histogram'):
            with self.subTest(path):
                response = self._get(path + times)
                self.assertEqual(response.status_code, 400)
                self.assertIn('start_time', response.json()['detail'])
        self.assertEqual(CALLS, [])

    def test_unknown_environment_returns_422(self) -> None:
        self.mock_db.execute.return_value = []
        response = self._get(BASE + '?environment=other-org-env')
        self.assertEqual(response.status_code, 422)
        self.assertEqual(CALLS, [])

    def test_plugin_query_invalid_returns_400(self) -> None:
        self.entry = _entry(handler=_BadQueryLogs)
        for path in (BASE + '?q=x', TWO_ENVS):
            with self.subTest(path):
                self._two_envs()
                response = self._get(path)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()['detail'], 'bad query')

    def test_schema(self) -> None:
        response = self._get(BASE + 'schema')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(), [{'name': 'level', 'type': 'string'}]
        )

    def test_identity_from_separate_integration(self) -> None:
        self.integrations['i1'] = _integration(
            'i1', identity_integration_id='idp'
        )
        seen: list[str | None] = []

        async def attach(
            _db: object,
            ctx: base.PluginContext,
            resolved: resolution.ResolvedCapability,
            *_args: object,
            **_kwargs: object,
        ) -> base.PluginContext:
            seen.append(
                host_integration.effective_identity_integration_id(resolved)
            )
            return ctx

        with (
            mock.patch(
                'imbi.api.endpoints._logs.attach_identity', side_effect=attach
            ),
            mock.patch(
                'imbi.api.endpoints._logs.identity_resolution'
                '.load_plugin_options',
                new=mock.AsyncMock(return_value={}),
            ) as load,
        ):
            response = self._get(BASE)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(seen, ['idp'])
        load.assert_awaited_once_with(self.mock_db, 'idp')

    def test_no_identity_id_uses_same_integration_fallback(self) -> None:
        self.integrations['i1']['capabilities']['identity'] = {'enabled': True}
        with self._patches():
            resolved = asyncio.run(
                resolution.resolve_org_capability(
                    self.mock_db, 'myorg', 'logs', None
                )
            )
        self.assertIsNone(resolved.identity_integration_id)
        self.assertEqual(
            host_integration.effective_identity_integration_id(resolved), 'i1'
        )
