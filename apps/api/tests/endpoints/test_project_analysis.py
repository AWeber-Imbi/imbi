"""Endpoint tests for the Project Doctor analysis routes."""

from __future__ import annotations

import datetime
import json
import typing
import unittest
from unittest import mock

from fastapi import testclient

from apps.api.tests import support
from imbi.api import app, models
from imbi.api.auth import password, permissions
from imbi.api.plugins.resolution import ResolvedCapability
from imbi.common import graph
from imbi.common.plugins.base import (
    AnalysisCapability,
    AnalysisResultItem,
    Capability,
    Plugin,
    PluginManifest,
    RemediationOffer,
    RemediationResult,
    ServiceWriteback,
)
from imbi.common.plugins.registry import RegistryEntry

_MODULE = 'imbi.api.endpoints.project_analysis'


class _PassPlugin(AnalysisCapability):
    _SLUG = 'pass-plugin'
    _NAME = 'Pass'

    async def analyze(self, ctx, credentials) -> list[AnalysisResultItem]:  # type: ignore[override]
        return [
            AnalysisResultItem(
                slug='pass-plugin:ok',
                title='Looks good',
                description='no findings',
                status='pass',
            )
        ]


class _FailPlugin(AnalysisCapability):
    _SLUG = 'fail-plugin'
    _NAME = 'Fail'

    async def analyze(self, ctx, credentials) -> list[AnalysisResultItem]:  # type: ignore[override]
        return [
            AnalysisResultItem(
                slug='fail-plugin:bad',
                title='High severity finding',
                description='something bad',
                status='fail',
            ),
            AnalysisResultItem(
                slug='fail-plugin:meh',
                title='Mediocre',
                description='kinda bad',
                status='warn',
            ),
        ]


class _BoomPlugin(AnalysisCapability):
    _SLUG = 'boom-plugin'
    _NAME = 'Boom'

    async def analyze(self, ctx, credentials) -> list[AnalysisResultItem]:  # type: ignore[override]
        raise RuntimeError('boom')


class _RemediablePlugin(AnalysisCapability):
    _SLUG = 'fix-plugin'
    _NAME = 'Fix'

    async def analyze(self, ctx, credentials) -> list[AnalysisResultItem]:  # type: ignore[override]
        return [
            AnalysisResultItem(
                slug='fix-plugin:drift',
                title='Edge drift',
                description='out of sync',
                status='fail',
                remediation=RemediationOffer(id='fix-it', label='Fix it'),
            )
        ]

    async def remediate(self, ctx, credentials, remediation_id):  # type: ignore[override]
        ctx.service_writeback = ServiceWriteback(
            identifier='42',
            canonical_url='https://api.github.com/repositories/42',
        )
        ctx.fact_writeback = {'open_issues': 3}
        return RemediationResult(
            status='fixed', message=f'fixed {remediation_id}'
        )


class _ContextProbePlugin(AnalysisCapability):
    """Reports the ``project_ui_url`` it was handed as a finding."""

    _SLUG = 'probe-plugin'
    _NAME = 'Probe'

    async def analyze(self, ctx, credentials) -> list[AnalysisResultItem]:  # type: ignore[override]
        return [
            AnalysisResultItem(
                slug='probe-plugin:ui-url',
                title='UI URL',
                description=repr(ctx.project_ui_url),
                status='pass',
            )
        ]


class _FakePlugin(Plugin):
    pass


def _registry_entry(cls: type[AnalysisCapability]) -> RegistryEntry:
    return RegistryEntry(
        plugin_cls=_FakePlugin,
        manifest=PluginManifest(
            slug=cls._SLUG,
            name=cls._NAME,
            capabilities=[
                Capability(kind='analysis', label='Analysis', handler=cls)
            ],
        ),
        package_name='test-pkg',
        package_version='0',
    )


def _resolved(
    plugin_id: str, cls: type[AnalysisCapability]
) -> ResolvedCapability:
    entry = _registry_entry(cls)
    return ResolvedCapability(
        integration_id=plugin_id,
        integration_slug=f'{cls._SLUG}-prod',
        plugin_slug=cls._SLUG,
        kind='analysis',
        entry=entry,
        capability_cls=entry.manifest.get_capability('analysis').handler,
        integration={
            'id': plugin_id,
            'slug': f'{cls._SLUG}-prod',
            'plugin': cls._SLUG,
        },
        integration_options={},
        capability_options={},
        encrypted_credentials={},
    )


class ProjectAnalysisTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.test_app = app.create_app()
        self.test_user = models.User(
            id='user-1',
            email='admin@example.com',
            display_name='Admin User',
            is_active=True,
            is_admin=True,
            password_hash=password.hash_password('testpassword123'),
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.auth_context = permissions.AuthContext(
            user=self.test_user,
            session_id='test-session',
            auth_method='jwt',
            permissions={'project:read', 'project:write'},
        )

        async def mock_get_current_user() -> permissions.AuthContext:
            return self.auth_context

        support.as_org_member(self.test_app)
        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )

        self.mock_db = mock.AsyncMock(spec=graph.Graph)
        self.test_app.dependency_overrides[graph._inject_graph] = lambda: (
            self.mock_db
        )

        self.mocks: dict[str, mock.MagicMock] = {}
        self.mocks['lookup_project_slugs'] = self._start(
            mock.patch(
                f'{_MODULE}.lookup_project_slugs',
                return_value=('proj-slug', 'team'),
            )
        )
        self.mocks['lookup_project_links'] = self._start(
            mock.patch(
                f'{_MODULE}.lookup_project_links',
                return_value={},
            )
        )
        self.mocks['lookup_project_type_slugs'] = self._start(
            mock.patch(
                f'{_MODULE}.lookup_project_type_slugs',
                return_value=['service'],
            )
        )
        self.mocks['check_blueprint_compliance'] = self._start(
            mock.patch(
                f'{_MODULE}.check_blueprint_compliance',
                return_value=[],
            )
        )
        self.mocks['check_link_rules'] = self._start(
            mock.patch(f'{_MODULE}.check_link_rules', return_value=[])
        )
        self.mocks['lookup_project_exists_in'] = self._start(
            mock.patch(
                f'{_MODULE}.lookup_project_exists_in',
                return_value=[],
            )
        )
        # Remediation write-back persistence hits the graph; stub it so
        # the endpoint tests stay DB-free.
        self.mocks['persist_service_writeback'] = self._start(
            mock.patch(
                f'{_MODULE}.persist_service_writeback', return_value=None
            )
        )
        self.mocks['persist_link_writeback'] = self._start(
            mock.patch(f'{_MODULE}.persist_link_writeback')
        )
        self.mocks['fetch_project_props'] = self._start(
            mock.patch(f'{_MODULE}.fetch_project_props', return_value={})
        )
        self.mocks['set_project_facts'] = self._start(
            mock.patch(f'{_MODULE}.set_project_facts', return_value=None)
        )
        self.mocks['validate_project_facts'] = self._start(
            mock.patch(f'{_MODULE}.validate_project_facts', return_value=None)
        )
        self.mocks['enqueue_dependents'] = self._start(
            mock.patch(f'{_MODULE}.score_queue.enqueue_dependents')
        )

    def _start(self, patcher: typing.Any) -> mock.MagicMock:
        m = patcher.start()
        self.addCleanup(patcher.stop)
        return m

    def test_run_with_no_plugins_persists_empty_pass_report(self) -> None:
        with mock.patch(
            f'{_MODULE}.resolve_all_capabilities',
            return_value=[],
        ):
            with testclient.TestClient(self.test_app) as client:
                resp = client.post(
                    '/organizations/acme/projects/proj-1/analysis/run'
                )
        self.assertEqual(200, resp.status_code, resp.text)
        body = resp.json()
        self.assertEqual('pass', body['overall_status'])
        self.assertEqual([], body['results'])

    def test_run_enqueues_a_score_recompute(self) -> None:
        # An analysis_result policy scores the project on the new report,
        # so the score must not wait for another trigger (#488).
        with (
            mock.patch(
                f'{_MODULE}.resolve_all_capabilities',
                return_value=[],
            ),
            mock.patch(
                f'{_MODULE}.score_queue.enqueue_recompute',
                new_callable=mock.AsyncMock,
            ) as enqueue,
        ):
            with testclient.TestClient(self.test_app) as client:
                resp = client.post(
                    '/organizations/acme/projects/proj-1/analysis/run'
                )
        self.assertEqual(200, resp.status_code, resp.text)
        enqueue.assert_awaited_once()
        self.assertEqual(
            ('proj-1', 'analysis_report'), enqueue.await_args.args[1:3]
        )

    def test_run_hands_plugins_the_project_ui_url(self) -> None:
        # The doctor context carries the same canonical UI link the
        # lifecycle dispatcher builds, so a doctor can verify what the
        # lifecycle sync wrote (e.g. the GitHub repo homepage).
        with (
            mock.patch(
                f'{_MODULE}.resolve_all_capabilities',
                return_value=[_resolved('p1', _ContextProbePlugin)],
            ),
            mock.patch(
                'imbi.api.plugins.lifecycle_dispatch.get_server_config'
            ) as config,
        ):
            config.return_value.ui_url = 'https://imbi.example.com'
            with testclient.TestClient(self.test_app) as client:
                resp = client.post(
                    '/organizations/acme/projects/proj-1/analysis/run'
                )
        self.assertEqual(200, resp.status_code, resp.text)
        self.assertEqual(
            repr('https://imbi.example.com/projects/proj-1'),
            resp.json()['results'][0]['description'],
        )

    def test_run_returns_worst_status_and_sorted_results(self) -> None:
        with mock.patch(
            f'{_MODULE}.resolve_all_capabilities',
            return_value=[
                _resolved('p1', _PassPlugin),
                _resolved('p2', _FailPlugin),
            ],
        ):
            with testclient.TestClient(self.test_app) as client:
                resp = client.post(
                    '/organizations/acme/projects/proj-1/analysis/run'
                )
        self.assertEqual(200, resp.status_code, resp.text)
        body = resp.json()
        self.assertEqual('fail', body['overall_status'])
        statuses = [r['status'] for r in body['results']]
        # Sort puts fail first, then warn, then pass.
        self.assertEqual(['fail', 'warn', 'pass'], statuses)

    def test_run_looks_up_the_project_once_for_all_plugins(self) -> None:
        with (
            mock.patch(
                f'{_MODULE}.resolve_all_capabilities',
                return_value=[
                    _resolved('p1', _PassPlugin),
                    _resolved('p2', _FailPlugin),
                ],
            ),
            mock.patch(
                f'{_MODULE}.lookup_project_dependencies', return_value=[]
            ) as dependencies,
        ):
            with testclient.TestClient(self.test_app) as client:
                resp = client.post(
                    '/organizations/acme/projects/proj-1/analysis/run'
                )
        self.assertEqual(200, resp.status_code, resp.text)
        for name in (
            'lookup_project_slugs',
            'lookup_project_links',
            'lookup_project_type_slugs',
            'lookup_project_exists_in',
            'fetch_project_props',
        ):
            self.assertEqual(1, self.mocks[name].await_count, name)
        dependencies.assert_awaited_once()

    def test_run_returns_503_when_exists_in_lookup_fails(self) -> None:
        # A failed lookup is not a plugin failure: no report is stored,
        # so the previous report stays, and the caller can retry.
        self.mocks['lookup_project_exists_in'].side_effect = RuntimeError
        with (
            mock.patch(
                f'{_MODULE}.resolve_all_capabilities',
                return_value=[
                    _resolved('p1', _PassPlugin),
                    _resolved('p2', _FailPlugin),
                ],
            ),
            mock.patch(f'{_MODULE}._persist_report') as persist,
        ):
            with testclient.TestClient(self.test_app) as client:
                resp = client.post(
                    '/organizations/acme/projects/proj-1/analysis/run'
                )
        self.assertEqual(503, resp.status_code, resp.text)
        self.assertEqual(
            {'error': 'project_lookup_failed', 'retry': True},
            resp.json()['detail'],
        )
        persist.assert_not_called()
        # One attempt for all plugins, not one for each plugin.
        self.mocks['lookup_project_exists_in'].assert_awaited_once()

    def test_run_captures_plugin_exception_as_fail_result(self) -> None:
        with mock.patch(
            f'{_MODULE}.resolve_all_capabilities',
            return_value=[_resolved('p3', _BoomPlugin)],
        ):
            with testclient.TestClient(self.test_app) as client:
                resp = client.post(
                    '/organizations/acme/projects/proj-1/analysis/run'
                )
        self.assertEqual(200, resp.status_code, resp.text)
        body = resp.json()
        self.assertEqual('fail', body['overall_status'])
        self.assertEqual(1, len(body['results']))
        self.assertEqual(
            'boom-plugin:plugin-error', body['results'][0]['slug']
        )
        # The plugin's exception text (``'boom'``) must NOT leak into
        # the user-facing description -- only into the server log.
        self.assertNotIn('boom', body['results'][0]['description'])
        self.assertNotIn('RuntimeError', body['results'][0]['description'])

    def test_get_returns_404_when_no_report(self) -> None:
        self.mock_db.execute.return_value = []
        with testclient.TestClient(self.test_app) as client:
            resp = client.get('/organizations/acme/projects/proj-1/analysis/')
        self.assertEqual(404, resp.status_code, resp.text)

    def test_get_returns_persisted_report(self) -> None:
        created_at = datetime.datetime.now(datetime.UTC).isoformat()
        self.mock_db.execute.return_value = [
            {
                'r': json.dumps(
                    {
                        'id': 'report-1',
                        'project_id': 'proj-1',
                        'created_at': created_at,
                        'overall_status': 'warn',
                        'triggered_by_user_id': 'user-1',
                    }
                ),
                'results': json.dumps(
                    [
                        {
                            'slug': 'a',
                            'title': 'A finding',
                            'description': 'd',
                            'status': 'warn',
                            'plugin_slug': 'p',
                            'plugin_id': 'p1',
                        }
                    ]
                ),
            }
        ]
        with testclient.TestClient(self.test_app) as client:
            resp = client.get('/organizations/acme/projects/proj-1/analysis/')
        self.assertEqual(200, resp.status_code, resp.text)
        body = resp.json()
        self.assertEqual('report-1', body['id'])
        self.assertEqual('warn', body['overall_status'])
        self.assertEqual(1, len(body['results']))
        self.assertEqual('A finding', body['results'][0]['title'])

    def test_run_requires_project_write_permission(self) -> None:
        self.auth_context = permissions.AuthContext(
            user=self.test_user,
            session_id='test-session',
            auth_method='jwt',
            permissions={'project:read'},
        )
        # Force is_admin path off so permission check actually fires.
        self.auth_context.user = self.test_user.model_copy(
            update={'is_admin': False}
        )

        async def mock_get_current_user() -> permissions.AuthContext:
            return self.auth_context

        support.as_org_member(self.test_app)
        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )
        with mock.patch(
            f'{_MODULE}.resolve_all_capabilities',
            return_value=[],
        ):
            with testclient.TestClient(self.test_app) as client:
                resp = client.post(
                    '/organizations/acme/projects/proj-1/analysis/run'
                )
        self.assertEqual(403, resp.status_code, resp.text)

    def test_remediate_calls_plugin_and_persists_writeback(self) -> None:
        with mock.patch(
            f'{_MODULE}.resolve_all_capabilities',
            return_value=[_resolved('p1', _RemediablePlugin)],
        ):
            with testclient.TestClient(self.test_app) as client:
                resp = client.post(
                    '/organizations/acme/projects/proj-1/analysis/remediate',
                    json={
                        'plugin_id': 'p1',
                        'finding_slug': 'fix-plugin:drift',
                        'remediation_id': 'fix-it',
                    },
                )
        self.assertEqual(200, resp.status_code, resp.text)
        body = resp.json()
        self.assertEqual('fixed', body['result']['status'])
        self.assertEqual('fixed fix-it', body['result']['message'])
        self.assertIn('report', body)
        self.mocks['persist_service_writeback'].assert_awaited()
        self.mocks['set_project_facts'].assert_awaited_once_with(
            mock.ANY, 'proj-1', ['service'], {'open_issues': 3}
        )
        self.mocks['enqueue_dependents'].assert_awaited_once()

    def test_remediate_reports_a_refused_fact_writeback(self) -> None:
        self.mocks['set_project_facts'].return_value = 'bad fact'
        with mock.patch(
            f'{_MODULE}.resolve_all_capabilities',
            return_value=[_resolved('p1', _RemediablePlugin)],
        ):
            with testclient.TestClient(self.test_app) as client:
                resp = client.post(
                    '/organizations/acme/projects/proj-1/analysis/remediate',
                    json={
                        'plugin_id': 'p1',
                        'finding_slug': 'fix-plugin:drift',
                        'remediation_id': 'fix-it',
                    },
                )
        self.assertEqual(200, resp.status_code, resp.text)
        self.assertEqual('failed', resp.json()['result']['status'])
        self.assertEqual('bad fact', resp.json()['result']['message'])

    def test_remediate_validates_facts_before_other_writebacks(self) -> None:
        self.mocks['validate_project_facts'].return_value = 'bad fact'
        with mock.patch(
            f'{_MODULE}.resolve_all_capabilities',
            return_value=[_resolved('p1', _RemediablePlugin)],
        ):
            with testclient.TestClient(self.test_app) as client:
                resp = client.post(
                    '/organizations/acme/projects/proj-1/analysis/remediate',
                    json={
                        'plugin_id': 'p1',
                        'finding_slug': 'fix-plugin:drift',
                        'remediation_id': 'fix-it',
                    },
                )
        self.assertEqual(200, resp.status_code, resp.text)
        self.assertEqual('failed', resp.json()['result']['status'])
        self.mocks['persist_service_writeback'].assert_not_awaited()
        self.mocks['set_project_facts'].assert_not_awaited()
        self.mocks['enqueue_dependents'].assert_not_awaited()

    def test_remediate_reports_a_refused_writeback(self) -> None:
        self.mocks['persist_service_writeback'].return_value = 'refused'
        with mock.patch(
            f'{_MODULE}.resolve_all_capabilities',
            return_value=[_resolved('p1', _RemediablePlugin)],
        ):
            with testclient.TestClient(self.test_app) as client:
                resp = client.post(
                    '/organizations/acme/projects/proj-1/analysis/remediate',
                    json={
                        'plugin_id': 'p1',
                        'finding_slug': 'fix-plugin:drift',
                        'remediation_id': 'fix-it',
                    },
                )
        self.assertEqual(200, resp.status_code, resp.text)
        result = resp.json()['result']
        self.assertEqual('failed', result['status'])
        self.assertEqual('refused', result['message'])

    def test_remediate_returns_503_when_exists_in_lookup_fails(self) -> None:
        self.mocks['lookup_project_exists_in'].side_effect = RuntimeError
        with mock.patch(
            f'{_MODULE}.resolve_all_capabilities',
            return_value=[_resolved('p1', _RemediablePlugin)],
        ):
            with testclient.TestClient(self.test_app) as client:
                resp = client.post(
                    '/organizations/acme/projects/proj-1/analysis/remediate',
                    json={
                        'plugin_id': 'p1',
                        'finding_slug': 'fix-plugin:drift',
                        'remediation_id': 'fix-it',
                    },
                )
        self.assertEqual(503, resp.status_code, resp.text)
        self.assertEqual(
            'project_lookup_failed', resp.json()['detail']['error']
        )
        self.mocks['persist_service_writeback'].assert_not_called()

    def test_remediate_unknown_plugin_returns_404(self) -> None:
        with mock.patch(
            f'{_MODULE}.resolve_all_capabilities',
            return_value=[],
        ):
            with testclient.TestClient(self.test_app) as client:
                resp = client.post(
                    '/organizations/acme/projects/proj-1/analysis/remediate',
                    json={
                        'plugin_id': 'nope',
                        'finding_slug': 'x',
                        'remediation_id': 'fix-it',
                    },
                )
        self.assertEqual(404, resp.status_code, resp.text)

    def test_remediate_builtin_routes_to_blueprint(self) -> None:
        with (
            mock.patch(
                f'{_MODULE}.remediate_blueprint',
                return_value=RemediationResult(
                    status='fixed', message='set default'
                ),
            ) as rb,
            mock.patch(f'{_MODULE}.resolve_all_capabilities', return_value=[]),
        ):
            with testclient.TestClient(self.test_app) as client:
                resp = client.post(
                    '/organizations/acme/projects/proj-1/analysis/remediate',
                    json={
                        'plugin_id': 'built-in',
                        'finding_slug': 'blueprint-compliance:x:y:use-default',
                        'remediation_id': 'set-default:foo',
                    },
                )
        self.assertEqual(200, resp.status_code, resp.text)
        self.assertEqual('fixed', resp.json()['result']['status'])
        rb.assert_awaited_once()

    def test_run_includes_link_rule_findings(self) -> None:
        self.mocks['check_link_rules'].return_value = [
            AnalysisResultItem(
                slug='link-rules:grafana',
                title='Link breaks its link definition rules: grafana',
                description='d',
                status='warn',
            )
        ]
        with mock.patch(
            f'{_MODULE}.resolve_all_capabilities', return_value=[]
        ):
            with testclient.TestClient(self.test_app) as client:
                resp = client.post(
                    '/organizations/acme/projects/proj-1/analysis/run'
                )
        self.assertEqual(200, resp.status_code, resp.text)
        body = resp.json()
        self.assertEqual('warn', body['overall_status'])
        [finding] = body['results']
        self.assertEqual('link-rules', finding['plugin_slug'])
        self.assertEqual('built-in-link-rules', finding['plugin_id'])
        self.mocks['check_link_rules'].assert_awaited_once_with(
            self.mock_db, 'acme', 'proj-1'
        )

    def test_remediate_builtin_link_rules_routes_to_link_rules(self) -> None:
        with (
            mock.patch(
                f'{_MODULE}.remediate_link_rules',
                return_value=RemediationResult(
                    status='fixed', message='rewrote'
                ),
            ) as rl,
            mock.patch(f'{_MODULE}.resolve_all_capabilities', return_value=[]),
        ):
            with testclient.TestClient(self.test_app) as client:
                resp = client.post(
                    '/organizations/acme/projects/proj-1/analysis/remediate',
                    json={
                        'plugin_id': 'built-in-link-rules',
                        'finding_slug': 'link-rules:grafana',
                        'remediation_id': 'normalize-link:grafana',
                    },
                )
        self.assertEqual(200, resp.status_code, resp.text)
        self.assertEqual('fixed', resp.json()['result']['status'])
        rl.assert_awaited_once_with(
            self.mock_db, 'acme', 'proj-1', 'normalize-link:grafana'
        )

    def test_remediate_requires_project_write_permission(self) -> None:
        self.auth_context.user = self.test_user.model_copy(
            update={'is_admin': False}
        )
        self.auth_context = permissions.AuthContext(
            user=self.auth_context.user,
            session_id='test-session',
            auth_method='jwt',
            permissions={'project:read'},
        )

        async def mock_get_current_user() -> permissions.AuthContext:
            return self.auth_context

        support.as_org_member(self.test_app)
        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )
        with testclient.TestClient(self.test_app) as client:
            resp = client.post(
                '/organizations/acme/projects/proj-1/analysis/remediate',
                json={
                    'plugin_id': 'p1',
                    'finding_slug': 'x',
                    'remediation_id': 'fix-it',
                },
            )
        self.assertEqual(403, resp.status_code, resp.text)

    def test_remediate_all_best_effort(self) -> None:
        from imbi.api.endpoints.project_analysis import (
            AnalysisReport,
            AnalysisResult,
        )

        report = AnalysisReport(
            id='r1',
            project_id='proj-1',
            created_at=datetime.datetime.now(datetime.UTC),
            overall_status='warn',
            results=[
                AnalysisResult(
                    slug='blueprint-compliance:s:p:use-default',
                    title='t',
                    description='d',
                    status='warn',
                    plugin_slug='blueprint-compliance',
                    plugin_id='built-in',
                    remediation=RemediationOffer(
                        id='set-default:foo', label='Fix'
                    ),
                ),
                AnalysisResult(
                    slug='no-fix',
                    title='t2',
                    description='d2',
                    status='pass',
                    plugin_slug='p',
                    plugin_id='p9',
                ),
            ],
        )
        with (
            mock.patch(f'{_MODULE}._fetch_report', return_value=report),
            mock.patch(
                f'{_MODULE}.remediate_blueprint',
                return_value=RemediationResult(status='fixed', message='ok'),
            ),
            mock.patch(f'{_MODULE}.resolve_all_capabilities', return_value=[]),
        ):
            with testclient.TestClient(self.test_app) as client:
                resp = client.post(
                    '/organizations/acme/projects/proj-1/analysis'
                    '/remediate-all'
                )
        self.assertEqual(200, resp.status_code, resp.text)
        body = resp.json()
        # Only the fixable finding produces an outcome.
        self.assertEqual(1, len(body['outcomes']))
        self.assertEqual('fixed', body['outcomes'][0]['result']['status'])

    def test_remediate_all_captures_non_http_error(self) -> None:
        # A non-HTTPException from one finding must be captured as a failed
        # outcome, not abort the whole request (best-effort contract).
        from imbi.api.endpoints.project_analysis import (
            AnalysisReport,
            AnalysisResult,
        )

        report = AnalysisReport(
            id='r1',
            project_id='proj-1',
            created_at=datetime.datetime.now(datetime.UTC),
            overall_status='warn',
            results=[
                AnalysisResult(
                    slug='blueprint-compliance:s:p:use-default',
                    title='t',
                    description='d',
                    status='warn',
                    plugin_slug='blueprint-compliance',
                    plugin_id='built-in',
                    remediation=RemediationOffer(
                        id='set-default:foo', label='Fix'
                    ),
                ),
            ],
        )
        with (
            mock.patch(f'{_MODULE}._fetch_report', return_value=report),
            mock.patch(
                f'{_MODULE}.remediate_blueprint',
                side_effect=RuntimeError('boom'),
            ),
            mock.patch(f'{_MODULE}.resolve_all_capabilities', return_value=[]),
        ):
            with testclient.TestClient(self.test_app) as client:
                resp = client.post(
                    '/organizations/acme/projects/proj-1/analysis'
                    '/remediate-all'
                )
        self.assertEqual(200, resp.status_code, resp.text)
        body = resp.json()
        self.assertEqual(1, len(body['outcomes']))
        self.assertEqual('failed', body['outcomes'][0]['result']['status'])

    def test_remediate_all_keeps_outcomes_when_exists_in_fails(self) -> None:
        # A persistent EXISTS_IN failure also fails the closing refresh.
        # The outcomes must still be returned, with the previous report.
        from imbi.api.endpoints.project_analysis import (
            AnalysisReport,
            AnalysisResult,
        )

        self.mocks['lookup_project_exists_in'].side_effect = RuntimeError
        report = AnalysisReport(
            id='r1',
            project_id='proj-1',
            created_at=datetime.datetime.now(datetime.UTC),
            overall_status='warn',
            results=[
                AnalysisResult(
                    slug='fix-plugin:drift',
                    title='t',
                    description='d',
                    status='warn',
                    plugin_slug='fix-plugin',
                    plugin_id='p1',
                    remediation=RemediationOffer(id='fix-it', label='Fix'),
                ),
            ],
        )
        with (
            mock.patch(f'{_MODULE}._fetch_report', return_value=report),
            mock.patch(
                f'{_MODULE}.resolve_all_capabilities',
                return_value=[_resolved('p1', _RemediablePlugin)],
            ),
        ):
            with testclient.TestClient(self.test_app) as client:
                resp = client.post(
                    '/organizations/acme/projects/proj-1/analysis'
                    '/remediate-all'
                )
        self.assertEqual(200, resp.status_code, resp.text)
        body = resp.json()
        self.assertEqual(1, len(body['outcomes']))
        self.assertEqual('failed', body['outcomes'][0]['result']['status'])
        self.assertEqual('r1', body['report']['id'])

    def _remediate_with_failed_refresh(
        self, previous: typing.Any
    ) -> typing.Any:
        from imbi.api.endpoints.project_analysis import ProjectLookupFailed

        with (
            mock.patch(
                f'{_MODULE}.remediate_blueprint',
                return_value=RemediationResult(status='fixed', message='ok'),
            ),
            mock.patch(
                f'{_MODULE}.run_and_persist',
                side_effect=ProjectLookupFailed(),
            ),
            mock.patch(f'{_MODULE}._fetch_report', return_value=previous),
        ):
            with testclient.TestClient(self.test_app) as client:
                return client.post(
                    '/organizations/acme/projects/proj-1/analysis/remediate',
                    json={
                        'plugin_id': 'built-in',
                        'finding_slug': 'x',
                        'remediation_id': 'set-default:foo',
                    },
                )

    def test_remediate_keeps_result_when_refresh_fails(self) -> None:
        # The fix is applied, so a failed refresh must not report a 503.
        from imbi.api.endpoints.project_analysis import AnalysisReport

        previous = AnalysisReport(
            id='r1',
            project_id='proj-1',
            created_at=datetime.datetime.now(datetime.UTC),
            overall_status='warn',
            results=[],
        )
        resp = self._remediate_with_failed_refresh(previous)
        self.assertEqual(200, resp.status_code, resp.text)
        body = resp.json()
        self.assertEqual('fixed', body['result']['status'])
        self.assertEqual('r1', body['report']['id'])

    def test_remediate_refresh_fails_without_previous_report(self) -> None:
        resp = self._remediate_with_failed_refresh(None)
        self.assertEqual(503, resp.status_code, resp.text)


class RemediateAllSweepableTestCase(unittest.IsolatedAsyncioTestCase):
    """``sweepable_only`` applies only offers marked sweepable."""

    def _report(self, *offers: RemediationOffer) -> typing.Any:
        from imbi.api.endpoints.project_analysis import (
            AnalysisReport,
            AnalysisResult,
        )

        return AnalysisReport(
            id='r1',
            project_id='proj-1',
            created_at=datetime.datetime.now(datetime.UTC),
            overall_status='fail',
            results=[
                AnalysisResult(
                    slug=f'finding-{index}',
                    title='t',
                    description='d',
                    status='fail',
                    plugin_slug='blueprint-compliance',
                    plugin_id='built-in',
                    remediation=offer,
                )
                for index, offer in enumerate(offers)
            ],
        )

    async def test_filters_to_sweepable_offers(self) -> None:
        from imbi.api.endpoints import project_analysis

        report = self._report(
            RemediationOffer(id='safe', label='Fix', sweepable=True),
            RemediationOffer(id='create', label='Create', destructive=True),
        )
        fixer = mock.AsyncMock(
            return_value=RemediationResult(status='fixed', message='ok')
        )
        with (
            mock.patch(f'{_MODULE}._fetch_report', return_value=report),
            mock.patch(f'{_MODULE}.remediate_blueprint', fixer),
            mock.patch(f'{_MODULE}.resolve_all_capabilities', return_value=[]),
            mock.patch(
                f'{_MODULE}.lookup_project_type_slugs', return_value=[]
            ),
            mock.patch(
                f'{_MODULE}.run_and_persist', return_value=report
            ) as rerun,
        ):
            response = await project_analysis.remediate_all_for_project(
                mock.AsyncMock(),
                org_slug='acme',
                project_id='proj-1',
                auth=mock.Mock(),
                sweepable_only=True,
            )
        assert response is not None
        self.assertEqual(['finding-0'], [o.slug for o in response.outcomes])
        self.assertEqual('safe', fixer.await_args.args[3])
        rerun.assert_awaited_once()

    async def test_nothing_sweepable_skips_reanalysis(self) -> None:
        from imbi.api.endpoints import project_analysis

        report = self._report(RemediationOffer(id='create', label='Create'))
        with (
            mock.patch(f'{_MODULE}._fetch_report', return_value=report),
            mock.patch(f'{_MODULE}.resolve_all_capabilities', return_value=[]),
            mock.patch(
                f'{_MODULE}.lookup_project_type_slugs', return_value=[]
            ),
            mock.patch(f'{_MODULE}.run_and_persist') as rerun,
        ):
            response = await project_analysis.remediate_all_for_project(
                mock.AsyncMock(),
                org_slug='acme',
                project_id='proj-1',
                auth=mock.Mock(),
                sweepable_only=True,
            )
        assert response is not None
        self.assertEqual([], response.outcomes)
        rerun.assert_not_called()


class FetchReportParsingTestCase(unittest.IsolatedAsyncioTestCase):
    """Regression: ``_fetch_report`` must decode collected result rows.

    ``collect(res)`` serialised each finding as a ``::vertex`` agtype that
    ``parse_agtype`` could not turn into a list, so persisted reports read
    back empty and "Fix all" became a no-op even with fixable findings.
    The query returns ``collect(properties(res))`` — plain property maps —
    which parse into findings with their remediation offers intact.
    """

    _REPORT_VERTEX = (
        '{"id": 1, "label": "AnalysisReport", "properties": '
        '{"id": "rep1", "created_at": "2026-07-02T21:05:25.264906+00:00", '
        '"project_id": "proj1", "overall_status": "warn", '
        '"triggered_by_user_id": "user1"}}::vertex'
    )
    # Shape of ``collect(properties(res))``: a JSON array of plain property
    # maps, with ``remediation`` stored as a JSON string ('' when none).
    _RESULTS = (
        '[{"slug": "dashboard-url-match", "title": "Dashboard URL match", '
        '"status": "warn", "plugin_id": "pid1", "report_id": "rep1", '
        '"description": "mismatch", "plugin_slug": "github-doctor", '
        '"remediation": "{\\"id\\": \\"repair-edge\\", \\"label\\": '
        '\\"Repair\\", \\"confirm\\": null, \\"destructive\\": false}"}, '
        '{"slug": "canonical-url-shape", "title": "Canonical URL shape", '
        '"status": "warn", "plugin_id": "pid1", "report_id": "rep1", '
        '"description": "no url", "plugin_slug": "github-doctor", '
        '"remediation": ""}]'
    )

    async def test_parses_findings_and_decodes_remediation(self) -> None:
        from imbi.api.endpoints import project_analysis as pa

        db = mock.AsyncMock(spec=graph.Graph)
        db.execute.return_value = [
            {'r': self._REPORT_VERTEX, 'results': self._RESULTS}
        ]
        report = await pa._fetch_report(db, 'proj1')
        self.assertIsNotNone(report)
        assert report is not None
        self.assertEqual('warn', report.overall_status)
        self.assertEqual(2, len(report.results))
        by_slug = {r.slug: r for r in report.results}
        # Fixable finding keeps its decoded remediation offer.
        offer = by_slug['dashboard-url-match'].remediation
        self.assertIsNotNone(offer)
        assert offer is not None
        self.assertEqual('repair-edge', offer.id)
        # Non-fixable finding ('' remediation) decodes to None.
        self.assertIsNone(by_slug['canonical-url-shape'].remediation)

    def test_query_returns_property_maps_not_raw_vertices(self) -> None:
        from imbi.api.endpoints import project_analysis as pa

        # A bare ``collect(res)`` serialises ::vertex agtype that
        # parse_agtype cannot decode into a list; property maps are
        # required for the persisted report to round-trip on read.
        self.assertIn('collect(properties(res))', pa._FETCH_REPORT_QUERY)
