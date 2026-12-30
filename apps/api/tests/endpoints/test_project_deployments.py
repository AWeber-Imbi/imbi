"""Tests for the project deployment plugin endpoints."""

import asyncio
import contextlib
import datetime
import json
import logging
import typing
import unittest
import uuid
from unittest import mock

import fastapi
import httpx
import psycopg
from fastapi import testclient

from apps.api.tests import support
from imbi.api import models, scoring
from imbi.api.auth import organizations, password, permissions
from imbi.api.endpoints import (
    _helpers,
    _local_time,
    project_deployments,
    releases,
)
from imbi.api.endpoints.project_deployments import (
    DraftReleaseNotes,
    _EnvFlags,
    persist_link_writeback,
)
from imbi.api.llm.dependencies import _get_anthropic_client
from imbi.api.plugins.resolution import ResolvedCapability
from imbi.api.release_promote import service as release_promote_service
from imbi.common import deployments as common_deployments
from imbi.common import graph, versioning
from imbi.common import models as common_models
from imbi.common.llm import AnthropicClient, CompletionResult
from imbi.common.models import SEMVER_TAG_FORMAT, TagFormat
from imbi.common.plugins import errors as plugin_errors
from imbi.common.plugins.base import (
    ArtifactRun,
    Capability,
    Commit,
    CompareResult,
    DeploymentCapability,
    DeploymentRun,
    EnvironmentDeploymentState,
    LinkWriteback,
    Plugin,
    PluginManifest,
    Ref,
    RefInfo,
    ReleaseInfo,
    RemoteDeployment,
    RemoteRelease,
    WorkflowFile,
)
from imbi.common.plugins.registry import RegistryEntry


class _FakeDeploymentPlugin(DeploymentCapability):
    async def list_refs(  # type: ignore[override]
        self, ctx, credentials, kind='all', query=None
    ):
        return [
            Ref(name='main', kind='default', sha='m-sha', is_default=True),
            Ref(name='feature/x', kind='branch', sha='fx'),
        ]

    async def list_commits(  # type: ignore[override]
        self, ctx, credentials, ref, limit=25
    ):
        return [
            Commit(
                sha='abc1234567',
                short_sha='abc1234',
                message='Top',
                is_head=True,
            ),
            Commit(sha='def5678901', short_sha='def5678', message='prev'),
        ]

    async def resolve_committish(  # type: ignore[override]
        self, ctx, credentials, committish
    ):
        return Commit(sha=committish, short_sha=committish[:7], message='hi')

    async def compare(  # type: ignore[override]
        self, ctx, credentials, base, head
    ):
        return CompareResult(base_sha=base, head_sha=head, ahead=1, behind=0)

    async def trigger_deployment(  # type: ignore[override]
        self, ctx, credentials, ref_or_sha, inputs=None
    ):
        return DeploymentRun(
            run_id='42',
            run_url='https://gh/runs/42',
            status='queued',
        )

    async def get_deployment_status(  # type: ignore[override]
        self, ctx, credentials, run_id
    ):
        return DeploymentRun(run_id=run_id, status='in_progress')

    async def create_tag(  # type: ignore[override]
        self, ctx, credentials, sha, tag, message
    ):
        return RefInfo(name=f'refs/tags/{tag}', sha=sha)

    async def create_release(  # type: ignore[override]
        self, ctx, credentials, tag, name, body_markdown, prerelease=False
    ):
        return ReleaseInfo(
            id='rel-1',
            tag=tag,
            name=name,
            html_url=f'https://gh/releases/{tag}',
            url=f'https://api.gh/releases/{tag}',
            prerelease=prerelease,
        )

    async def list_recent_deployments(  # type: ignore[override]
        self, ctx, credentials, environments, limit=1
    ):
        # Override per-test by setting ``_recent`` on the instance.
        # Record the limit so tests can assert it was threaded through.
        self._last_limit = limit  # type: ignore[attr-defined]
        return getattr(self, '_recent', [])


class _DispatchingDeploymentPlugin(_FakeDeploymentPlugin):
    """Implements the artifact-dispatch half of the capability.

    Records every dispatch on the class so a test driving the endpoint
    through ``TestClient`` can assert what reached the remote.
    """

    dispatches: typing.ClassVar[list[dict[str, typing.Any]]] = []
    run_id: typing.ClassVar[str | None] = '4242'

    async def create_deployment_artifact(  # type: ignore[override]
        self, ctx, credentials, ref, version, inputs=None
    ):
        type(self).dispatches.append(
            {'ref': ref, 'version': version, 'inputs': dict(inputs or {})}
        )
        return ArtifactRun(
            run_id=type(self).run_id,
            run_url='https://ghe/run/4242' if type(self).run_id else None,
            status='queued',
        )

    async def get_artifact_run_status(  # type: ignore[override]
        self, ctx, credentials, run_id
    ):
        return ArtifactRun(run_id=run_id, status='in_progress')


def _listing_plugin(
    *paths: str,
    ids: tuple[str, ...] = (),
    raises: bool = False,
) -> type[DeploymentCapability]:
    """A dispatching plugin whose ``list_workflows`` answers *paths*.

    ``_DispatchingDeploymentPlugin`` deliberately leaves the method
    unimplemented -- that is the capability default, and the preflight
    fails open on it, which is what keeps every other dispatch test on
    this path.  *raises* models a listing call that reaches the remote and
    errors, which must fail open the same way.
    """

    class _ListingPlugin(_DispatchingDeploymentPlugin):
        async def list_workflows(  # type: ignore[override]
            self, ctx, credentials
        ):
            if raises:
                raise RuntimeError('workflows unavailable')
            return [
                WorkflowFile(
                    id=ids[index] if index < len(ids) else str(index),
                    path=path,
                    name=path.rsplit('/', 1)[-1],
                )
                for index, path in enumerate(paths)
            ]

    return _ListingPlugin


def _ci_plugin(
    status: str = 'fail',
    *,
    raises: bool = False,
    base: type[DeploymentCapability] = _FakeDeploymentPlugin,
) -> type[DeploymentCapability]:
    """A deployment plugin whose ``get_check_status`` answers *status*.

    ``_FakeDeploymentPlugin`` deliberately does *not* override
    ``get_check_status`` -- it inherits the capability's ``'unknown'``
    default, which is the status that never gates a promote, so every
    other test in this module stays unaffected by the CI gate.
    """

    class _CiPlugin(base):  # type: ignore[valid-type, misc]
        async def get_check_status(  # type: ignore[override]
            self, ctx, credentials, committish
        ):
            if raises:
                raise RuntimeError('check-runs unavailable')
            return status

    return _CiPlugin


class _FakeNoSyncDeploymentPlugin(_FakeDeploymentPlugin):
    """Deployment plugin that opts *out* of resync."""


class _RelocatingDeploymentPlugin(_FakeDeploymentPlugin):
    """Deployment plugin that reports a repo rename on every call.

    Mirrors how the real GitHub plugin stashes a
    ``LinkWriteback`` on ``ctx`` after following a 301.
    """

    @staticmethod
    def _report(ctx: typing.Any) -> None:
        ctx.link_writeback = LinkWriteback(
            link_key='github-repository',
            new_url='https://github.com/octo/renamed',
            old_owner_repo='octo/demo',
            new_owner_repo='octo/renamed',
        )

    async def list_commits(  # type: ignore[override]
        self, ctx, credentials, ref, limit=25
    ):
        self._report(ctx)
        return await super().list_commits(ctx, credentials, ref, limit)

    async def trigger_deployment(  # type: ignore[override]
        self, ctx, credentials, ref_or_sha, inputs=None
    ):
        self._report(ctx)
        return await super().trigger_deployment(
            ctx, credentials, ref_or_sha, inputs
        )


class _FakePlugin(Plugin):
    pass


def _manifest(
    handler: type[DeploymentCapability],
    *,
    slug: str = 'github-deployment',
    name: str = 'GitHub Deployment',
    sync: bool = True,
) -> PluginManifest:
    hints = {'supports_deployment_sync': True} if sync else {}
    return PluginManifest(
        slug=slug,
        name=name,
        capabilities=[
            Capability(
                kind='deployment',
                label='Deployment',
                handler=handler,
                hints=hints,
            )
        ],
    )


def _entry(
    handler: type[DeploymentCapability] = _FakeDeploymentPlugin,
    *,
    slug: str = 'github-deployment',
    name: str = 'GitHub Deployment',
    sync: bool = True,
) -> RegistryEntry:
    return RegistryEntry(
        plugin_cls=_FakePlugin,
        manifest=_manifest(handler, slug=slug, name=name, sync=sync),
        package_name='imbi-plugin-github',
        package_version='0.1.0',
    )


def _make_resolved(
    handler: type[DeploymentCapability] = _FakeDeploymentPlugin,
    *,
    slug: str = 'github-deployment',
    name: str = 'GitHub Deployment',
    sync: bool = True,
    options: dict[str, typing.Any] | None = None,
    capability_options: dict[str, typing.Any] | None = None,
    env_payloads: dict[str, dict[str, typing.Any]] | None = None,
) -> ResolvedCapability:
    entry = _entry(handler, slug=slug, name=name, sync=sync)
    return ResolvedCapability(
        integration_id='p-1',
        integration_slug=f'{slug}-prod',
        plugin_slug=slug,
        kind='deployment',
        entry=entry,
        capability_cls=entry.manifest.get_capability('deployment').handler,
        integration={'id': 'p-1', 'slug': f'{slug}-prod', 'plugin': slug},
        integration_options=options or {},
        capability_options=capability_options or {},
        encrypted_credentials={},
        env_payloads=env_payloads,
    )


_MODULE = 'imbi.api.endpoints.project_deployments'
_UPDATE_LINK = 'imbi.api.endpoints._helpers.update_project_link'


class _FakeValkey:
    """The Valkey calls that the release-notes drafts make."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.ttls: set[int] = set()

    async def get(self, key: str) -> bytes | None:
        value = self.data.get(key)
        return None if value is None else value.encode()

    async def set(self, key: str, value: str, ex: int) -> None:
        self.data[key] = value
        self.ttls.add(ex)


class ProjectDeploymentsTestCase(support.SharedAppTestCase):
    def setUp(self) -> None:
        # The release-period and stage gates have their own graph tests;
        # here they must not consume the scripted ``execute`` results.
        for target in (
            'release_periods.assert_not_in_release_period',
            'release_periods.resolve_sha',
            'stage_approvals.assert_approved',
        ):
            gate = mock.patch(
                f'imbi.api.{target}',
                new=mock.AsyncMock(return_value=None),
            )
            gate.start()
            self.addCleanup(gate.stop)
        self.test_user = models.User(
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
            permissions={
                'project:deployment:read',
                'project:deployment:write',
            },
        )

        async def mock_get_current_user() -> permissions.AuthContext:
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )
        self.mock_db = mock.AsyncMock(spec=graph.Graph)
        # Default every ad-hoc Cypher read to "no rows".  Without this the
        # AsyncMock hands back a truthy MagicMock, which reads as a match to
        # any caller that treats a non-empty result as a hit (e.g. the
        # release-block gate).  Tests needing rows set their own side_effect.
        self.mock_db.execute = mock.AsyncMock(return_value=[])
        support.lock_on_execute(self.mock_db)
        self.test_app.dependency_overrides[graph._inject_graph] = lambda: (
            self.mock_db
        )
        # Org scoping has its own real-graph tests (test_organizations).
        support.as_org_member(self.test_app, 'org-id')

        self.mock_anthropic = mock.MagicMock(spec=AnthropicClient)
        self.mock_anthropic.complete_json = mock.AsyncMock(
            return_value=CompletionResult(
                data=DraftReleaseNotes(
                    bump='minor',
                    version='v1.1.0',
                    reasoning='added feature foo',
                    notes_markdown='## Foo',
                ),
                degraded=False,
            )
        )
        self.mock_anthropic.default_model = 'claude-test'
        self.test_app.dependency_overrides[_get_anthropic_client] = lambda: (
            self.mock_anthropic
        )
        # A saved draft must not reach another test.
        self.valkey = _FakeValkey()
        self.test_app.dependency_overrides[scoring._inject_optional_client] = (
            lambda: self.valkey
        )

        self.mocks = {
            'claim_build': self._start(
                mock.patch(
                    f'{_MODULE}.release_promote_service.claim_build',
                    return_value=True,
                )
            ),
            'resolve_capability': self._start(
                mock.patch(
                    f'{_MODULE}.resolve_capability',
                    return_value=self._resolved(),
                )
            ),
            'lookup_project_slugs': self._start(
                mock.patch(
                    f'{_MODULE}.lookup_project_slugs',
                    return_value=('proj', 'team'),
                )
            ),
            'lookup_project_owner': self._start(
                mock.patch(
                    f'{_MODULE}.lookup_project_owner',
                    return_value=('proj', 'team', 'org-1'),
                )
            ),
            'attach_identity': self._start(
                mock.patch(
                    f'{_MODULE}.attach_identity',
                    side_effect=lambda db, ctx, resolved, auth: ctx,
                )
            ),
            'decrypt_integration_credentials': self._start(
                mock.patch(
                    f'{_MODULE}.decrypt_integration_credentials',
                    return_value={'access_token': 'gho_test'},
                )
            ),
            'append_deployment_event': self._start(
                mock.patch(
                    f'{_MODULE}.append_deployment_event',
                    return_value=None,
                )
            ),
            # Default env flags: deploy + promote both allowed.  Tests
            # exercising the 400 guardrails override this on the mock.
            '_load_env_flags': self._start(
                mock.patch(
                    f'{_MODULE}._load_env_flags',
                    return_value=_EnvFlags(
                        found=True,
                        can_deploy=True,
                        can_promote=True,
                    ),
                )
            ),
            # Default tag-format policy: none configured (any tag allowed).
            # Tests exercising the policy guardrails override the return.
            '_resolve_tag_formats': self._start(
                mock.patch(
                    f'{_MODULE}._resolve_tag_formats',
                    return_value=[],
                )
            ),
            'clickhouse': self._start(
                mock.patch(
                    f'{_MODULE}.clickhouse.client.Clickhouse.get_instance',
                    return_value=mock.MagicMock(
                        initialize=mock.AsyncMock(return_value=True),
                        setup_schema=mock.AsyncMock(return_value=None),
                        aclose=mock.AsyncMock(return_value=None),
                        close=mock.AsyncMock(return_value=None),
                    ),
                )
            ),
            # The operations_log audit row is published to Iggy.
            'publish_rows': self._start(
                mock.patch(
                    f'{_MODULE}.iggy.publish_rows',
                    new_callable=mock.AsyncMock,
                )
            ),
        }

    def _published_audit_row(self) -> dict[str, typing.Any]:
        publish = self.mocks['publish_rows']
        publish.assert_awaited_once()
        stream, topic, rows = publish.await_args.args
        self.assertEqual(('operations_log', 'deployments'), (stream, topic))
        self.assertEqual(1, len(rows))
        return rows[0]

    def _start(self, patcher: typing.Any) -> mock.MagicMock:
        m = patcher.start()
        self.addCleanup(patcher.stop)
        return m

    def _resolved(self) -> ResolvedCapability:
        return _make_resolved(options={'owner': 'octo', 'repo': 'demo'})

    def test_list_refs(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            response = client.get(
                '/organizations/myorg/projects/proj1/deployments/refs'
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 2)
        self.assertEqual(data[0]['name'], 'main')
        self.assertTrue(data[0]['is_default'])

    def test_list_commits(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            response = client.get(
                '/organizations/myorg/projects/proj1/deployments/'
                'refs/main/commits'
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 2)
        self.assertTrue(data[0]['is_head'])

    def test_resolve_commit(self) -> None:
        verdicts = mock.AsyncMock(return_value={'abc1234': False})
        tags = mock.AsyncMock(return_value={'abc1234': 'v1.2.3'})
        with (
            mock.patch('imbi.api.drift.verdicts_by_sha', new=verdicts),
            mock.patch(f'{_MODULE}._tags_by_sha', new=tags),
            testclient.TestClient(self.test_app) as client,
        ):
            response = client.get(
                '/organizations/myorg/projects/proj1/deployments/'
                'commits/abc1234'
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['sha'], 'abc1234')
        # Enriched like the commit list, not left at schema defaults.
        self.assertFalse(data['drift_detected'])
        self.assertEqual(data['tag'], 'v1.2.3')
        verdicts.assert_awaited_once_with('proj1', ['abc1234'])

    def test_compare(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            response = client.get(
                '/organizations/myorg/projects/proj1/deployments/'
                'compare?base=v1&head=v2'
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['ahead'], 1)
        self.assertEqual(data['head_sha'], 'v2')

    def test_compare_missing_query_param_400(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            response = client.get(
                '/organizations/myorg/projects/proj1/deployments/compare'
            )
        self.assertEqual(response.status_code, 422)

    def _fail_compare(self, exc: BaseException) -> None:
        """Make the plugin's ``compare`` raise *exc*."""

        class _FailingCompare(_FakeDeploymentPlugin):
            async def compare(  # type: ignore[override]
                self, ctx, credentials, base, head
            ):
                raise exc

        self.mocks['resolve_capability'].return_value = _make_resolved(
            _FailingCompare
        )

    def test_compare_refused_by_source_host_is_422(self) -> None:
        """A host 404 or 422 is not retryable, so each names its reason."""
        reasons = {
            404: 'does not have one of these refs',
            422: 'rejected the comparison',
        }
        for status, reason in reasons.items():
            with self.subTest(status=status):
                self._fail_compare(_http_status_error(status))
                with testclient.TestClient(self.test_app) as client:
                    response = client.get(
                        '/organizations/myorg/projects/proj1/deployments/'
                        'compare?base=9.9.9&head=v2'
                    )
                self.assertEqual(response.status_code, 422)
                detail = response.json()['detail']
                self.assertIn('9.9.9...v2', detail)
                self.assertIn(reason, detail)

    def test_compare_forwards_source_host_retry_after(self) -> None:
        request = httpx.Request('GET', 'https://api.github.test/compare/x')
        self._fail_compare(
            httpx.HTTPStatusError(
                'HTTP 403',
                request=request,
                response=httpx.Response(
                    403, request=request, headers={'Retry-After': '60'}
                ),
            )
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.get(
                '/organizations/myorg/projects/proj1/deployments/'
                'compare?base=v1&head=v2'
            )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers['retry-after'], '60')

    def test_compare_waits_for_primary_rate_limit_reset(self) -> None:
        """No Retry-After: the 503 waits until GitHub's quota resets."""
        reset = int(datetime.datetime.now(datetime.UTC).timestamp()) + 120
        request = httpx.Request('GET', 'https://api.github.test/compare/x')
        self._fail_compare(
            httpx.HTTPStatusError(
                'HTTP 403',
                request=request,
                response=httpx.Response(
                    403,
                    request=request,
                    headers={
                        'x-ratelimit-remaining': '0',
                        'x-ratelimit-reset': str(reset),
                    },
                ),
            )
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.get(
                '/organizations/myorg/projects/proj1/deployments/'
                'compare?base=v1&head=v2'
            )
        now = int(datetime.datetime.now(datetime.UTC).timestamp())
        self.assertEqual(response.status_code, 503)
        self.assertGreaterEqual(
            int(response.headers['retry-after']), reset - now
        )
        self.assertLessEqual(int(response.headers['retry-after']), 120)

    def test_compare_source_host_failure_is_503(self) -> None:
        """A host 5xx or a transport error is retryable: 503 + Retry-After."""
        failures: tuple[BaseException, ...] = (
            _http_status_error(502),
            httpx.ConnectError('connection refused'),
        )
        for exc in failures:
            with self.subTest(exc=type(exc).__name__):
                self._fail_compare(exc)
                with testclient.TestClient(self.test_app) as client:
                    response = client.get(
                        '/organizations/myorg/projects/proj1/deployments/'
                        'compare?base=v1&head=v2'
                    )
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.headers['retry-after'], '5')

    def test_trigger_deploy(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'deploy',
                    'environment': 'testing',
                    'committish': 'main',
                    'ref_label': 'main',
                },
            )
        self.assertEqual(response.status_code, 202)
        data = response.json()
        self.assertEqual(data['plugin_slug'], 'github-deployment')
        self.assertEqual(data['run']['run_id'], '42')
        self.assertEqual(data['run']['status'], 'queued')
        self.assertFalse(data['recorded'])

    def test_trigger_deploy_records_event_when_release_matches(self) -> None:
        self.mocks['append_deployment_event'].return_value = mock.Mock()
        # Mock _release_id_for so the deploy flow finds a Release node
        # to attach the in-progress DeploymentEvent to.
        self._start(
            mock.patch(
                f'{_MODULE}._release_id_for',
                return_value='matched-release-id',
            )
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'deploy',
                    'environment': 'staging',
                    'committish': 'abc1234',
                    'ref_label': 'v6.4.0',
                },
            )
        self.assertEqual(response.status_code, 202)
        self.assertTrue(response.json()['recorded'])
        self.mocks['append_deployment_event'].assert_called_once()
        call = self.mocks['append_deployment_event'].call_args
        self.assertEqual(call.kwargs['release_id'], 'matched-release-id')
        self.assertEqual(call.kwargs['env_slug'], 'staging')
        self.assertEqual(call.kwargs['status'], 'in_progress')
        self.assertEqual(call.kwargs['external_run_id'], '42')
        self.assertEqual(call.kwargs['external_run_url'], 'https://gh/runs/42')
        # Note no longer encodes the run URL — that lives in the
        # external_run_url field now.
        self.assertNotIn('https://gh/runs/42', call.kwargs['note'] or '')

    def test_trigger_deploy_uses_ref_label_as_ref_when_set(self) -> None:
        # When the user selects a tag, the frontend sends committish=SHA
        # and ref_label=tag_name.  trigger_deployment must receive the tag
        # name as ref_or_sha so GitHub Actions dispatches against the tag,
        # not an anonymous SHA.
        captured: dict[str, typing.Any] = {}

        class _Capturing(_FakeDeploymentPlugin):
            async def trigger_deployment(  # type: ignore[override]
                self, ctx, credentials, ref_or_sha, inputs=None
            ):
                captured['ref_or_sha'] = ref_or_sha
                return await super().trigger_deployment(
                    ctx, credentials, ref_or_sha, inputs
                )

        self.mocks['resolve_capability'].return_value = _make_resolved(
            _Capturing,
            options={'owner': 'octo', 'repo': 'demo'},
            env_payloads={},
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'deploy',
                    'environment': 'staging',
                    'committish': 'abc1234def5678',
                    'ref_label': 'v2.3.1',
                },
            )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(captured['ref_or_sha'], 'v2.3.1')

    def test_trigger_deploy_uses_committish_when_ref_label_absent(
        self,
    ) -> None:
        captured: dict[str, typing.Any] = {}

        class _Capturing(_FakeDeploymentPlugin):
            async def trigger_deployment(  # type: ignore[override]
                self, ctx, credentials, ref_or_sha, inputs=None
            ):
                captured['ref_or_sha'] = ref_or_sha
                return await super().trigger_deployment(
                    ctx, credentials, ref_or_sha, inputs
                )

        self.mocks['resolve_capability'].return_value = _make_resolved(
            _Capturing,
            options={'owner': 'octo', 'repo': 'demo'},
            env_payloads={},
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'deploy',
                    'environment': 'staging',
                    'committish': 'abc1234def5678',
                },
            )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(captured['ref_or_sha'], 'abc1234def5678')

    def test_trigger_redeploy(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'redeploy',
                    'environment': 'staging',
                    'committish': 'v1.2.3',
                },
            )
        self.assertEqual(response.status_code, 202)

    def test_trigger_invalid_action(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'promote',
                    'environment': 'staging',
                    'committish': 'v1',
                },
            )
        self.assertEqual(response.status_code, 422)

    def test_blank_tag_is_rejected_at_cut_and_promote(self) -> None:
        """A Release claims the tag, and a blank tag is no tag (#1402).

        Claimed, '' was written over an untagged Release, and the build
        was dispatched with an empty version.  Whitespace alone is the
        same.
        """
        base = '/organizations/myorg/projects/proj1/deployments'
        for tag in ('', '   ', '\t'):
            with (
                self.subTest(tag=tag),
                testclient.TestClient(self.test_app) as client,
            ):
                promote = client.post(
                    base,
                    json={
                        'action': 'promote',
                        'from_environment': 'testing',
                        'to_environment': 'production',
                        'from_committish': 'abc1234',
                        'tag': tag,
                    },
                )
                cut = client.post(
                    f'{base}/releases/cut',
                    json={'committish': 'abc1234', 'tag': tag},
                )
                self.assertEqual(promote.status_code, 422, promote.text)
                self.assertEqual(cut.status_code, 422, cut.text)

    def test_no_credentials_returns_503(self) -> None:
        self.mocks['decrypt_integration_credentials'].return_value = {}
        with testclient.TestClient(self.test_app) as client:
            response = client.get(
                '/organizations/myorg/projects/proj1/deployments/refs'
            )
        self.assertEqual(response.status_code, 503)

    def test_write_permission_required_for_post(self) -> None:
        non_admin = models.User(
            email='dev@example.com',
            display_name='Dev',
            is_active=True,
            is_admin=False,
            password_hash=password.hash_password('testpassword123'),
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.auth_context = permissions.AuthContext(
            user=non_admin,
            session_id='test-session',
            auth_method='jwt',
            permissions={'project:deployment:read'},
        )

        async def mock_get_current_user() -> permissions.AuthContext:
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'deploy',
                    'environment': 'testing',
                    'committish': 'main',
                },
            )
        self.assertEqual(response.status_code, 403)

    def test_draft_release_notes_happy_path(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments/'
                'draft-release-notes',
                json={
                    'base_sha': 'aaa',
                    'head_sha': 'bbb',
                    'last_tag': 'v1.0.0',
                },
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['bump'], 'minor')
        self.assertEqual(data['version'], 'v1.1.0')
        self.assertFalse(data['degraded'])
        # Compare came back empty in the fake plugin (no commits stubbed
        # for this path), so commits_considered is 0.
        self.assertEqual(data['commits_considered'], 0)
        # The Anthropic client was called with the system + prompt.
        self.mock_anthropic.complete_json.assert_called_once()
        call = self.mock_anthropic.complete_json.call_args
        prompt = call.args[0] if call.args else call.kwargs.get('prompt', '')
        self.assertIn('Project: proj', prompt)
        self.assertIn('aaa..bbb', prompt)
        self.assertTrue(call.kwargs['cache_system_prompt'])
        self.assertIn('Imbi tickets: a whole key', call.kwargs['system'])
        self.assertIsNone(data['degraded_reason'])

    def test_draft_release_notes_unknown_base_is_422(self) -> None:
        """A base tag the source host lacks is the caller's error."""
        self._fail_compare(_http_status_error(404))
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments/'
                'draft-release-notes',
                json={
                    'base_sha': '2.69.1',
                    'head_sha': 'bbb',
                    'last_tag': '2.69.1',
                },
            )
        self.assertEqual(response.status_code, 422)
        self.assertIn('2.69.1...bbb', response.json()['detail'])
        self.mock_anthropic.complete_json.assert_not_called()

    def test_draft_release_notes_source_host_failure_is_503(self) -> None:
        self._fail_compare(_http_status_error(502))
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments/'
                'draft-release-notes',
                json={
                    'base_sha': 'aaa',
                    'head_sha': 'bbb',
                    'last_tag': 'v1.0.0',
                },
            )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers['retry-after'], '5')
        self.mock_anthropic.complete_json.assert_not_called()

    def test_draft_release_notes_degraded_falls_back(self) -> None:
        self.mock_anthropic.complete_json = mock.AsyncMock(
            side_effect=lambda *args, **kwargs: CompletionResult(
                data=kwargs['fallback'],
                degraded=True,
                degraded_reason='truncated',
            )
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments/'
                'draft-release-notes',
                json={
                    'base_sha': 'aaa',
                    'head_sha': 'bbb',
                    'last_tag': 'v1.2.3',
                },
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['degraded'])
        self.assertEqual(data['degraded_reason'], 'truncated')
        # No commits in the stub → patch bump → v1.2.4
        self.assertEqual(data['bump'], 'patch')
        self.assertEqual(data['version'], 'v1.2.4')
        self.assertIn('AI unavailable', data['reasoning'])

    def test_draft_release_notes_rebumps_invalid_version(self) -> None:
        self.mock_anthropic.complete_json = mock.AsyncMock(
            return_value=CompletionResult(
                data=DraftReleaseNotes(
                    bump='major',
                    version='v9.0',  # not a valid semver
                    reasoning='breaking',
                    notes_markdown='## Breaking',
                ),
                degraded=False,
            )
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments/'
                'draft-release-notes',
                json={
                    'base_sha': 'aaa',
                    'head_sha': 'bbb',
                    'last_tag': 'v6.3.0',
                },
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        # last_tag bumped major: 6.3.0 → 7.0.0
        self.assertEqual(data['version'], 'v7.0.0')

    def test_draft_release_notes_rebumps_a_version_off_its_bump(
        self,
    ) -> None:
        """A valid version that is not the bump is re-derived from it."""
        self.mock_anthropic.complete_json = mock.AsyncMock(
            return_value=CompletionResult(
                data=DraftReleaseNotes(
                    bump='major',
                    version='v1.3.0',  # valid semver, but a minor bump
                    reasoning='abc1234 removes an endpoint',
                    notes_markdown='## Breaking',
                ),
                degraded=False,
            )
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments/'
                'draft-release-notes',
                json={
                    'base_sha': 'aaa',
                    'head_sha': 'bbb',
                    'last_tag': 'v1.2.3',
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['version'], 'v2.0.0')

    def test_draft_release_notes_labels_a_0x_breaking_bump_minor(
        self,
    ) -> None:
        """Below 1.0.0 a model's major bump is reported as minor."""
        self.mock_anthropic.complete_json = mock.AsyncMock(
            return_value=CompletionResult(
                data=DraftReleaseNotes(
                    bump='major',
                    version='v0.5.0',
                    reasoning='abc1234 removes an endpoint',
                    notes_markdown='## Breaking',
                ),
                degraded=False,
            )
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments/'
                'draft-release-notes',
                json={
                    'base_sha': 'aaa',
                    'head_sha': 'bbb',
                    'last_tag': 'v0.4.2',
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['bump'], 'minor')
        self.assertEqual(response.json()['version'], 'v0.5.0')

    def test_draft_release_notes_keeps_a_calver_version(self) -> None:
        """A version that fits the tag policy is not re-bumped to semver."""
        self.mocks['_resolve_tag_formats'].return_value = [
            TagFormat(
                label='Calendar versioning',
                pattern=r'^\d{4}([.-])\d{1,2}\1\d{1,2}(?:[.-]\w+)?$',
            )
        ]
        # Same-day rebuild: the calver suggestion depends on today's date,
        # so derive the tags from it rather than hardcoding one.
        stamp = datetime.datetime.now(datetime.UTC).date().strftime('%Y.%m.%d')
        self.mock_anthropic.complete_json = mock.AsyncMock(
            return_value=CompletionResult(
                data=DraftReleaseNotes(
                    bump='patch',
                    version=f'{stamp}-1',
                    reasoning='same-day rebuild',
                    notes_markdown='## Fixed',
                ),
                degraded=False,
            )
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments/'
                'draft-release-notes',
                json={
                    'base_sha': f'{stamp}-0',
                    'head_sha': 'bbb',
                    'last_tag': f'{stamp}-0',
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['version'], f'{stamp}-1')
        call = self.mock_anthropic.complete_json.call_args
        prompt = call.args[0] if call.args else call.kwargs.get('prompt', '')
        self.assertIn('Allowed tag formats: Calendar versioning', prompt)
        self.assertIn(f'Suggested next version: {stamp}-1', prompt)

    def test_draft_release_notes_rebumps_to_the_policy(self) -> None:
        """A semver answer under a calver-only policy becomes a date."""
        self.mocks['_resolve_tag_formats'].return_value = [
            TagFormat(
                label='Calendar versioning',
                pattern=r'^\d{4}([.-])\d{1,2}\1\d{1,2}(?:[.-]\w+)?$',
            )
        ]
        self.mock_anthropic.complete_json = mock.AsyncMock(
            return_value=CompletionResult(
                data=DraftReleaseNotes(
                    bump='minor',
                    version='v0.2.0',
                    reasoning='feature',
                    notes_markdown='## Added',
                ),
                degraded=False,
            )
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments/'
                'draft-release-notes',
                json={
                    'base_sha': '2026.09.10-0',
                    'head_sha': 'bbb',
                    'last_tag': '2026.09.10-0',
                },
            )
        self.assertEqual(response.status_code, 200)
        today = datetime.datetime.now(datetime.UTC).date()
        self.assertEqual(
            response.json()['version'], today.strftime('%Y.%m.%d-0')
        )

    def test_draft_release_notes_scheme_only_replaces_invalid_draft(
        self,
    ) -> None:
        """A scheme-only policy with no tag gets the period's first tag."""
        scheme = 'YY.0M.MICRO'
        self.mocks['_resolve_tag_formats'].return_value = [
            TagFormat(
                label='Calendar versioning',
                pattern=versioning.calver_scheme_pattern(scheme),
                scheme=scheme,
            )
        ]
        self.mock_anthropic.complete_json = mock.AsyncMock(
            return_value=CompletionResult(
                data=DraftReleaseNotes(
                    bump='patch',
                    version='26.04.2',
                    reasoning='same-period patch',
                    notes_markdown='## Fixed',
                ),
                degraded=False,
            )
        )
        now = datetime.datetime(2026, 10, 2, tzinfo=datetime.UTC)
        with (
            mock.patch.object(
                project_deployments.datetime,
                'datetime',
                wraps=datetime.datetime,
            ) as dt,
            testclient.TestClient(self.test_app) as client,
        ):
            dt.now.return_value = now
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments/'
                'draft-release-notes',
                json={
                    'base_sha': 'aaa',
                    'head_sha': 'bbb',
                    'last_tag': None,
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['version'], '26.10.0')

    def test_draft_release_notes_first_release_reads_synced_history(
        self,
    ) -> None:
        """No base: the range is the synced commits through ``head``."""
        query = mock.AsyncMock(
            side_effect=[
                [
                    {
                        'authored_at': datetime.datetime(
                            2026, 9, 17, 12, 0, tzinfo=datetime.UTC
                        )
                    }
                ],
                [
                    {
                        'sha': 'bbb2222bbb2222',
                        'short_sha': 'bbb2222',
                        'message': 'feat: first feature',
                        'author': 'gavin',
                    },
                    {
                        'sha': 'aaa1111aaa1111',
                        'short_sha': 'aaa1111',
                        'message': 'chore: init',
                        'author': None,
                    },
                ],
            ]
        )
        self.mock_anthropic.complete_json = mock.AsyncMock(
            side_effect=lambda *args, **kwargs: CompletionResult(
                data=kwargs['fallback'], degraded=True
            )
        )
        with (
            mock.patch(f'{_MODULE}.clickhouse.query', new=query),
            testclient.TestClient(self.test_app) as client,
        ):
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments/'
                'draft-release-notes',
                json={'base_sha': '', 'head_sha': 'bbb2222bbb2222'},
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['commits_considered'], 2)
        self.assertEqual(data['bump'], 'minor')
        self.assertEqual(data['version'], 'v0.1.0')
        self.assertIn('first feature', data['notes_markdown'])
        self.assertEqual(query.await_count, 2)
        # The prompt lists commits oldest to newest.
        call = self.mock_anthropic.complete_json.call_args
        prompt = call.args[0] if call.args else call.kwargs.get('prompt', '')
        self.assertLess(
            prompt.index('chore: init'), prompt.index('first feature')
        )

    def test_draft_release_notes_first_release_unknown_head(self) -> None:
        """A head not in the synced history drafts from no commits."""
        query = mock.AsyncMock(return_value=[])
        with (
            mock.patch(f'{_MODULE}.clickhouse.query', new=query),
            testclient.TestClient(self.test_app) as client,
        ):
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments/'
                'draft-release-notes',
                json={'base_sha': '', 'head_sha': 'nothere'},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['commits_considered'], 0)

    def test_draft_release_notes_names_the_imbi_tickets(self) -> None:
        """A key in a commit body is an Imbi ticket when it exists."""
        commits = [
            project_deployments.Commit(
                sha='bbb',
                short_sha='bbb',
                message='Fix the login (T-3)',
                body='Closes CSLEAD-12 and ABC-4.',
            )
        ]
        self.mock_db.pool = mock.MagicMock()
        only = mock.AsyncMock(return_value={'T-3', 'CSLEAD-12'})
        with (
            mock.patch(
                f'{_MODULE}._commits_through',
                new=mock.AsyncMock(return_value=commits),
            ),
            mock.patch(f'{_MODULE}.shipped.only_tickets', new=only),
            testclient.TestClient(self.test_app) as client,
        ):
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments/'
                'draft-release-notes',
                json={'base_sha': '', 'head_sha': 'bbb'},
            )
        self.assertEqual(response.status_code, 200)
        only.assert_awaited_once_with(
            self.mock_db.pool, 'org-1', ['ABC-4', 'CSLEAD-12', 'T-3']
        )
        call = self.mock_anthropic.complete_json.call_args
        prompt = call.args[0] if call.args else call.kwargs.get('prompt', '')
        self.assertIn('Imbi ticket keys: CSLEAD-12, T-3\n', prompt)

    def test_draft_release_notes_includes_sbom_changes(self) -> None:
        """The SBOMs of the last tag and the head commit are diffed."""
        release_id_for = mock.AsyncMock(side_effect=['rel-base', 'rel-head'])
        components = mock.AsyncMock(
            side_effect=[
                [{'purl_name': 'pkg:pypi/httpx', 'version': '0.27.0'}],
                [{'purl_name': 'pkg:pypi/httpx', 'version': '0.28.1'}],
            ]
        )
        with (
            mock.patch(f'{_MODULE}._release_id_for', new=release_id_for),
            mock.patch(
                f'{_MODULE}.component_facts.release_components',
                new=components,
            ),
            testclient.TestClient(self.test_app) as client,
        ):
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments/'
                'draft-release-notes',
                json={
                    'base_sha': 'aaa',
                    'head_sha': 'ABCDEF0123456789',
                    'last_tag': 'v1.0.0',
                },
            )
        self.assertEqual(response.status_code, 200)
        base_call, head_call = release_id_for.await_args_list
        self.assertEqual(base_call.kwargs['tag'], 'v1.0.0')
        self.assertEqual(head_call.kwargs['committish'], 'abcdef0')
        self.assertIsNone(head_call.kwargs['tag'])
        components.assert_has_awaits(
            [mock.call('rel-base'), mock.call('rel-head')]
        )
        call = self.mock_anthropic.complete_json.call_args
        prompt = call.args[0] if call.args else call.kwargs.get('prompt', '')
        self.assertIn('Dependency changes (from SBOMs):', prompt)
        self.assertIn('~ pkg:pypi/httpx 0.27.0 → 0.28.1', prompt)

    def test_draft_release_notes_survives_sbom_lookup_failure(self) -> None:
        """A failed SBOM lookup drafts without dependency changes."""
        release_id_for = mock.AsyncMock(side_effect=RuntimeError('boom'))
        with (
            mock.patch(f'{_MODULE}._release_id_for', new=release_id_for),
            testclient.TestClient(self.test_app) as client,
        ):
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments/'
                'draft-release-notes',
                json={
                    'base_sha': 'aaa',
                    'head_sha': 'bbb',
                    'last_tag': 'v1.0.0',
                },
            )
        self.assertEqual(response.status_code, 200)
        call = self.mock_anthropic.complete_json.call_args
        prompt = call.args[0] if call.args else call.kwargs.get('prompt', '')
        self.assertNotIn('Dependency changes', prompt)

    def test_draft_release_notes_omits_sbom_changes_without_head_sbom(
        self,
    ) -> None:
        """No SBOM for the head commit: the prompt says nothing."""
        release_id_for = mock.AsyncMock(side_effect=['rel-base', None])
        with (
            mock.patch(f'{_MODULE}._release_id_for', new=release_id_for),
            testclient.TestClient(self.test_app) as client,
        ):
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments/'
                'draft-release-notes',
                json={
                    'base_sha': 'aaa',
                    'head_sha': 'bbb',
                    'last_tag': 'v1.0.0',
                },
            )
        self.assertEqual(response.status_code, 200)
        call = self.mock_anthropic.complete_json.call_args
        prompt = call.args[0] if call.args else call.kwargs.get('prompt', '')
        self.assertNotIn('Dependency changes', prompt)

    def test_get_tag_formats_returns_the_resolved_policy(self) -> None:
        self.mocks['_resolve_tag_formats'].return_value = [
            SEMVER_TAG_FORMAT,
            TagFormat(label='Ticket', pattern=r'^REL-\d+$'),
        ]
        with testclient.TestClient(self.test_app) as client:
            response = client.get(
                '/organizations/myorg/projects/proj1/deployments/tag-formats'
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [f['label'] for f in response.json()],
            [SEMVER_TAG_FORMAT.label, 'Ticket'],
        )
        self.assertEqual(response.json()[1]['pattern'], r'^REL-\d+$')

    def test_promote_sha_ref_cuts_tag_only(self) -> None:
        # Promote target is a git SHA -- the handler cuts a tag AND
        # dispatches trigger_deployment so the run is tracked in the
        # deployment event.  The GitHub Release is *not* created: it
        # ratifies a successful rollout, so it waits for the
        # deployment_status webhook to drive ``releases/{tag}/publish``.
        created: dict[str, bool] = {'release': False}

        class _WatchRelease(_FakeDeploymentPlugin):
            async def create_release(  # type: ignore[override]
                self,
                ctx,
                credentials,
                tag,
                name,
                body_markdown,
                prerelease=False,
            ):
                created['release'] = True
                return await super().create_release(
                    ctx, credentials, tag, name, body_markdown, prerelease
                )

        self.mocks['resolve_capability'].return_value = _make_resolved(
            _WatchRelease
        )
        self.mocks['append_deployment_event'].return_value = mock.Mock()
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'promote',
                    'from_environment': 'testing',
                    'to_environment': 'staging',
                    'from_committish': '1a9c610',
                    'tag': '1a9c610abcdef',
                    'release_name': 'v6.4.0',
                    'release_notes_markdown': '## Highlights\n- foo',
                    'prerelease': False,
                },
            )
        self.assertEqual(response.status_code, 202)
        data = response.json()
        self.assertEqual(data['tag'], '1a9c610abcdef')
        self.assertIsNone(data['release_url'])
        self.assertFalse(created['release'])
        self.assertTrue(data['recorded'])
        self.assertIsNone(data['warning'])
        call = self.mocks['append_deployment_event'].call_args
        self.assertEqual(call.kwargs['env_slug'], 'staging')
        # Trigger was dispatched -- run id and url are present.
        self.assertEqual(call.kwargs['external_run_id'], '42')
        self.assertEqual(call.kwargs['external_run_url'], 'https://gh/runs/42')

    def test_promote_refused_by_release_period_cuts_no_tag(self) -> None:
        cut: dict[str, bool] = {'tag': False}

        class _WatchTag(_FakeDeploymentPlugin):
            async def create_tag(self, *args, **kwargs):  # type: ignore[override]
                cut['tag'] = True
                return await super().create_tag(*args, **kwargs)

        self.mocks['resolve_capability'].return_value = _make_resolved(
            _WatchTag
        )
        refusal = fastapi.HTTPException(
            status_code=409,
            detail={'error': 'release_period_blocked', 'message': 'held'},
        )
        with (
            mock.patch(
                'imbi.api.release_periods.assert_not_in_release_period',
                new=mock.AsyncMock(side_effect=refusal),
            ) as gate,
            testclient.TestClient(self.test_app) as client,
        ):
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'promote',
                    'from_environment': 'staging',
                    'to_environment': 'production',
                    'from_committish': '1a9c610',
                    'tag': '1a9c610abcdef',
                },
            )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json()['detail']['error'], 'release_period_blocked'
        )
        gate.assert_awaited_once()
        self.assertEqual(
            gate.await_args.args[2:], ('proj1', 'production', ['1a9c610'])
        )
        self.assertEqual(gate.await_args.kwargs, {'new_tag': '1a9c610abcdef'})
        self.assertFalse(cut['tag'])

    def test_a_stage_gate_refuses_each_path(self) -> None:
        # ADR 0039: nothing reaches the remote before the approval.
        base = '/organizations/myorg/projects/proj1/deployments'
        refusal = fastapi.HTTPException(
            status_code=409, detail={'error': 'stage_approval_required'}
        )
        for path, body, env, refs in (
            (
                '',
                {
                    'action': 'deploy',
                    'environment': 'testing',
                    'committish': '1a9c610',
                    'ref_label': 'main',
                },
                'testing',
                ['1a9c610', 'main'],
            ),
            (
                '',
                {
                    'action': 'promote',
                    'from_environment': 'staging',
                    'to_environment': 'production',
                    'from_committish': '1a9c610',
                    'tag': 'v6.5.0',
                },
                'production',
                ['1a9c610'],
            ),
            (
                '/releases/cut',
                {'committish': '1a9c610', 'tag': 'v6.5.0'},
                None,
                ['1a9c610'],
            ),
        ):
            with (
                self.subTest(path=path, env=env),
                mock.patch(
                    'imbi.api.stage_approvals.assert_approved',
                    new=mock.AsyncMock(side_effect=refusal),
                ) as gate,
                testclient.TestClient(self.test_app) as client,
            ):
                self.mocks['resolve_capability'].reset_mock()
                response = client.post(base + path, json=body)
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(
                    gate.await_args.args[1:], ('proj1', env, refs)
                )
                self.mocks['resolve_capability'].assert_not_called()

    def test_promote_semver_tag_dispatches_without_publishing(self) -> None:
        # Promote target is a semver tag -- the handler attempts create_tag
        # (idempotently; a real GitHub 422 "already exists" is silently
        # ignored) AND dispatches trigger_deployment.  No release URL comes
        # back because no GitHub Release is created at promote time.
        self.mocks['append_deployment_event'].return_value = mock.Mock()
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'promote',
                    'from_environment': 'staging',
                    'to_environment': 'production',
                    'from_committish': '1a9c610',
                    'tag': 'v6.4.0',
                },
            )
        self.assertEqual(response.status_code, 202)
        data = response.json()
        self.assertEqual(data['tag'], 'v6.4.0')
        self.assertIsNone(data['release_url'])
        self.assertIsNone(data['warning'])
        # The dispatched run surfaced on the event.
        call = self.mocks['append_deployment_event'].call_args
        self.assertEqual(call.kwargs['external_run_id'], '42')
        self.assertEqual(call.kwargs['external_run_url'], 'https://gh/runs/42')

    def test_promote_400_on_ref_violating_configured_format(self) -> None:
        # With a semver policy configured, a branch-shaped ref like
        # ``main`` matches no format and is not a SHA; the handler must
        # refuse rather than silently cut a tag.
        self.mocks['_resolve_tag_formats'].return_value = [SEMVER_TAG_FORMAT]
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'promote',
                    'from_environment': 'testing',
                    'to_environment': 'staging',
                    'from_committish': '1a9c610',
                    'tag': 'main',
                },
            )
        self.assertEqual(response.status_code, 400)
        detail = response.json()['detail']
        self.assertIn('does not match any configured tag format', detail)
        self.assertIn('Semver', detail)

    def test_promote_allows_ref_matching_custom_format(self) -> None:
        # A non-semver ref is accepted when it matches a configured
        # custom format (here a CalVer-style tag).
        self.mocks['append_deployment_event'].return_value = mock.Mock()
        self.mocks['_resolve_tag_formats'].return_value = [
            TagFormat(label='CalVer', pattern=r'\d{4}\.\d{2}\.\d+')
        ]
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'promote',
                    'from_environment': 'staging',
                    'to_environment': 'production',
                    'from_committish': '1a9c610',
                    'tag': '2026.06.1',
                },
            )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()['tag'], '2026.06.1')

    def test_promote_400_when_can_promote_false(self) -> None:
        self.mocks['_load_env_flags'].return_value = _EnvFlags(
            found=True, can_deploy=True, can_promote=False
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'promote',
                    'from_environment': 'testing',
                    'to_environment': 'staging',
                    'from_committish': '1a9c610',
                    'tag': 'v6.4.0',
                },
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn('can_promote=false', response.json()['detail'])

    def test_deploy_400_when_can_deploy_false(self) -> None:
        self.mocks['_load_env_flags'].return_value = _EnvFlags(
            found=True, can_deploy=False, can_promote=True
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'deploy',
                    'environment': 'production',
                    'committish': 'v1.2.3',
                },
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn('can_deploy=false', response.json()['detail'])

    def test_promote_404_when_env_not_found(self) -> None:
        self.mocks['_load_env_flags'].return_value = _EnvFlags(
            found=False, can_deploy=True, can_promote=False
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'promote',
                    'from_environment': 'testing',
                    'to_environment': 'ghost',
                    'from_committish': '1a9c610',
                    'tag': 'v6.4.0',
                },
            )
        self.assertEqual(response.status_code, 404)

    def test_deploy_env_payloads_flow_into_trigger_inputs(self) -> None:
        # ``env_payloads`` on the resolved plugin is merged into the
        # ``inputs`` passed to ``trigger_deployment`` (caller-supplied
        # ``body.inputs`` still wins on key collisions).
        captured: dict[str, typing.Any] = {}

        class _Capturing(_FakeDeploymentPlugin):
            async def trigger_deployment(  # type: ignore[override]
                self, ctx, credentials, ref_or_sha, inputs=None
            ):
                captured['inputs'] = inputs
                return await super().trigger_deployment(
                    ctx, credentials, ref_or_sha, inputs
                )

        self.mocks['resolve_capability'].return_value = _make_resolved(
            _Capturing,
            options={'owner': 'octo', 'repo': 'demo'},
            env_payloads={
                'testing': {'environment': 'testing', 'tier': 'low'},
            },
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'deploy',
                    'environment': 'testing',
                    'committish': 'main',
                    'inputs': {'tier': 'override'},
                },
            )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(captured['inputs']['environment'], 'testing')
        # Caller override beats env_payloads on shared keys.
        self.assertEqual(captured['inputs']['tier'], 'override')

    def test_promote_deployment_failure_becomes_warning(self) -> None:
        # If trigger_deployment raises, the promote returns early with
        # recorded=False and surfaces the failure as a warning rather
        # than 500ing.  No DeploymentEvent is recorded for a deployment
        # that never started.
        self.mocks['append_deployment_event'].return_value = mock.Mock()

        class _Boom(_FakeDeploymentPlugin):
            async def trigger_deployment(  # type: ignore[override]
                self, ctx, credentials, ref_or_sha, inputs=None
            ):
                raise RuntimeError('422 Unprocessable Entity')

        self.mocks['resolve_capability'].return_value = _make_resolved(
            _Boom, slug='boom', options={}
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'promote',
                    'from_environment': 'staging',
                    'to_environment': 'production',
                    'from_committish': '1a9c610',
                    'tag': 'v6.4.0',
                },
            )
        self.assertEqual(response.status_code, 202)
        data = response.json()
        self.assertIsNotNone(data['warning'])
        self.assertIn('trigger_deployment failed', data['warning'])
        # The raw exception text (here ``"422 Unprocessable Entity"``)
        # must NOT leak into client warnings; only the exception class
        # is included for actionability.
        self.assertIn('RuntimeError', data['warning'])
        self.assertNotIn('422', data['warning'])
        self.assertNotIn('Unprocessable', data['warning'])
        # No DeploymentEvent was recorded -- trigger never started.
        self.assertFalse(data['recorded'])

    def test_promote_falls_back_when_plugin_lacks_create_tag(self) -> None:
        class _NoTag(_FakeDeploymentPlugin):
            async def create_tag(  # type: ignore[override]
                self, ctx, credentials, sha, tag, message
            ):
                raise NotImplementedError

        self.mocks['resolve_capability'].return_value = _make_resolved(
            _NoTag, slug='no-tag', options={}
        )
        # Use a SHA tag so the ref-shape inference picks the
        # ``create_tag`` branch (semver refs would skip create_tag).
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'promote',
                    'from_environment': 'testing',
                    'to_environment': 'staging',
                    'from_committish': '1a9c610',
                    'tag': '1a9c610',
                },
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn(
            'does not support creating tags', response.json()['detail']
        )

    def _promotion_options(
        self, envs: list[tuple[dict[str, typing.Any], str | None]]
    ) -> list[dict[str, typing.Any]]:
        """GET promotion-options for *envs*: ``(env, serving tag)`` pairs.

        The graph answers the environments; the serving release of each
        comes from the ``Deployment`` node reader.  A tag ``vX.Y.Z``
        gets the committish ``cXYZ000`` so each one is distinct.
        """

        async def _execute(query, params, columns):
            del query, params, columns
            return [{'env': json.dumps(env)} for env, _tag in envs]

        serving = [
            common_deployments.ProjectDeployment(
                'proj1',
                env,
                {
                    'tag': tag,
                    'committish': 'c' + tag.replace('.', '').lstrip('v') + '0',
                },
                models.DeploymentEvent(status='success'),
            )
            for env, tag in envs
            if tag is not None
        ]
        self.mock_db.execute = mock.AsyncMock(side_effect=_execute)
        with (
            mock.patch.object(
                common_deployments,
                'latest_released_deployments_by_project',
                mock.AsyncMock(return_value=serving),
            ),
            testclient.TestClient(self.test_app) as client,
        ):
            response = client.get(
                '/organizations/myorg/projects/proj1/deployments/'
                'promotion-options'
            )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_promotion_options_returns_consecutive_pairs(self) -> None:
        data = self._promotion_options(
            [
                (
                    {'slug': 'testing', 'name': 'Testing', 'sort_order': 1},
                    'v6.4.0',
                ),
                (
                    {
                        'slug': 'staging',
                        'name': 'Staging',
                        'sort_order': 2,
                        'can_promote': True,
                    },
                    'v6.3.0',
                ),
                (
                    {
                        'slug': 'production',
                        'name': 'Production',
                        'sort_order': 3,
                        'can_promote': True,
                    },
                    'v6.2.0',
                ),
            ]
        )
        self.assertEqual(len(data), 2)
        self.assertEqual(data[0]['from_environment'], 'testing')
        self.assertEqual(data[0]['to_environment'], 'staging')
        self.assertEqual(data[0]['from_version'], 'v6.4.0')
        self.assertEqual(data[0]['to_version'], 'v6.3.0')
        # Fake plugin's compare() returns ahead=1.
        self.assertEqual(data[0]['commits_pending'], 1)
        self.assertEqual(data[1]['from_environment'], 'staging')
        self.assertEqual(data[1]['to_environment'], 'production')

    def test_promotion_options_stop_at_a_terminal_environment(self) -> None:
        # staging ends its pipeline (#285): no staging->production gap
        # is derived, even though both envs hold differing releases and
        # production has can_promote=true.
        data = self._promotion_options(
            [
                (
                    {'slug': 'testing', 'name': 'Testing', 'sort_order': 1},
                    'v6.4.0',
                ),
                (
                    {
                        'slug': 'staging',
                        'name': 'Staging',
                        'sort_order': 2,
                        'can_promote': True,
                        'terminal': True,
                    },
                    'v6.3.0',
                ),
                (
                    {
                        'slug': 'production',
                        'name': 'Production',
                        'sort_order': 3,
                        'can_promote': True,
                    },
                    'v6.2.0',
                ),
            ]
        )
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['from_environment'], 'testing')
        self.assertEqual(data[0]['to_environment'], 'staging')

    def test_promotion_options_skip_an_env_with_no_deployment(self) -> None:
        # Nothing serves in testing, so there is nothing to promote out
        # of it.
        data = self._promotion_options(
            [
                (
                    {'slug': 'testing', 'name': 'Testing', 'sort_order': 1},
                    None,
                ),
                (
                    {
                        'slug': 'staging',
                        'name': 'Staging',
                        'sort_order': 2,
                        'can_promote': True,
                    },
                    'v6.3.0',
                ),
            ]
        )
        self.assertEqual(data, [])

    def test_promotion_options_skips_no_promote_targets(self) -> None:
        # A gap whose to-env has can_promote=false (or, for nodes
        # persisted before the flag existed, no property at all) is a
        # dead end -- the promote endpoint 400s on it -- so it must not
        # be offered.  Of the three gaps here only dev->testing
        # survives: testing->staging is explicitly disabled and
        # staging->production lacks the property (treated as false).
        data = self._promotion_options(
            [
                ({'slug': 'dev', 'name': 'Dev', 'sort_order': 1}, 'v6.5.0'),
                (
                    {
                        'slug': 'testing',
                        'name': 'Testing',
                        'sort_order': 2,
                        'can_promote': True,
                    },
                    'v6.4.0',
                ),
                (
                    {
                        'slug': 'staging',
                        'name': 'Staging',
                        'sort_order': 3,
                        'can_promote': False,
                    },
                    'v6.3.0',
                ),
                (
                    {
                        'slug': 'production',
                        'name': 'Production',
                        'sort_order': 4,
                    },
                    'v6.2.0',
                ),
            ]
        )
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['from_environment'], 'dev')
        self.assertEqual(data[0]['to_environment'], 'testing')

    def test_get_run_status_returns_plugin_status(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            response = client.get(
                '/organizations/myorg/projects/proj1/deployments/runs/42'
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['run_id'], '42')
        self.assertEqual(data['status'], 'in_progress')

    def test_get_run_status_400_when_plugin_unsupported(self) -> None:
        class _NoStatus(_FakeDeploymentPlugin):
            async def get_deployment_status(  # type: ignore[override]
                self, ctx, credentials, run_id
            ):
                raise NotImplementedError

        self.mocks['resolve_capability'].return_value = _make_resolved(
            _NoStatus, slug='no-status', options={}
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.get(
                '/organizations/myorg/projects/proj1/deployments/runs/abc'
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn(
            'does not report deployment status', response.json()['detail']
        )

    def test_deploy_writes_operations_log_audit(self) -> None:
        self.mocks['append_deployment_event'].return_value = mock.Mock()
        # Mock _release_id_for so the deploy flow finds a Release node —
        # the audit row is only written when a deploy ties back to a
        # known Release (see L24).
        self._start(
            mock.patch(
                f'{_MODULE}._release_id_for',
                return_value='matched-release-id',
            )
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'deploy',
                    'environment': 'testing',
                    'committish': 'abc1234',
                    'ref_label': 'main',
                },
            )
        self.assertEqual(response.status_code, 202)
        row = self._published_audit_row()
        self.assertEqual(row['entry_type'], 'Deployed')
        self.assertEqual(row['environment_slug'], 'testing')
        self.assertEqual(row['link'], 'https://gh/runs/42')
        # ``ref_label='main'`` is not semver-shaped, so it's treated as
        # a non-tag and the audit row's ``version`` falls back to the
        # committish short SHA.
        self.assertEqual(row['version'], 'abc1234')
        self.assertEqual(row['plugin_slug'], 'github-deployment')

    def test_promote_writes_operations_log_audit(self) -> None:
        self.mocks['append_deployment_event'].return_value = mock.Mock()
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'promote',
                    'from_environment': 'testing',
                    'to_environment': 'staging',
                    'from_committish': '1a9c610',
                    'tag': 'v6.4.0',
                },
            )
        self.assertEqual(response.status_code, 202)
        row = self._published_audit_row()
        self.assertEqual(row['entry_type'], 'Deployed')
        self.assertEqual(row['environment_slug'], 'staging')
        self.assertEqual(row['version'], 'v6.4.0')
        self.assertEqual(row['plugin_slug'], 'github-deployment')

    def _deploy_without_a_release(
        self, ref_label: str, existing_tag: typing.Any = None
    ) -> typing.Any:
        self.mocks['append_deployment_event'].return_value = mock.Mock()
        self._start(
            mock.patch(f'{_MODULE}._release_id_for', return_value=None)
        )
        self._start(
            mock.patch(
                f'{_MODULE}._existing_tag_for_committish',
                side_effect=[existing_tag],
            )
        )
        self.upsert_release = self._start(
            mock.patch(
                f'{_MODULE}._upsert_release_node',
                return_value='new-release-id',
            )
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'deploy',
                    'environment': 'testing',
                    'committish': 'abc1234def5678',
                    'ref_label': ref_label,
                },
            )
        self.assertEqual(response.status_code, 202)
        return response

    def test_deploy_without_a_release_records_an_untagged_one(self) -> None:
        response = self._deploy_without_a_release('main')
        self.assertTrue(response.json()['recorded'])
        kwargs = self.upsert_release.await_args.kwargs
        self.assertIsNone(kwargs['tag'])
        self.assertEqual('abc1234', kwargs['committish'])
        self.assertEqual('admin@example.com', kwargs['created_by'])
        call = self.mocks['append_deployment_event'].call_args
        self.assertEqual('new-release-id', call.kwargs['release_id'])
        self.assertEqual('in_progress', call.kwargs['status'])
        self.assertEqual('42', call.kwargs['external_run_id'])
        row = self._published_audit_row()
        self.assertEqual('abc1234', row['version'])
        self.assertEqual('testing', row['environment_slug'])

    def test_deploy_of_an_unrecorded_tag_records_it(self) -> None:
        response = self._deploy_without_a_release('v6.4.0')
        self.assertTrue(response.json()['recorded'])
        self.assertEqual(
            'v6.4.0', self.upsert_release.await_args.kwargs['tag']
        )
        self.assertEqual('v6.4.0', self._published_audit_row()['version'])

    def test_raw_commit_deploy_reuses_the_tag_on_its_commit(self) -> None:
        response = self._deploy_without_a_release('main', '1.2.3')
        self.assertTrue(response.json()['recorded'])
        self.assertEqual('1.2.3', self.upsert_release.await_args.kwargs['tag'])

    def test_deploy_of_a_commit_with_several_tags_is_not_recorded(
        self,
    ) -> None:
        response = self._deploy_without_a_release(
            'main', ValueError('several tags')
        )
        self.assertFalse(response.json()['recorded'])
        self.upsert_release.assert_not_called()
        self.mocks['append_deployment_event'].assert_not_called()
        self.mocks['publish_rows'].assert_not_called()


class ResyncProjectDeploymentsTestCase(ProjectDeploymentsTestCase):
    """End-to-end coverage for the background resync flow.

    The endpoint enqueues onto the deployment-sync stream; the worker
    calls :func:`resync_for_project`, which these tests exercise
    directly (endpoint behavior is covered by
    :class:`ResyncEndpointTestCase`).
    """

    def _arm(
        self,
        recent: list[RemoteDeployment],
        *,
        environments: list[str] | None = None,
        release_exists: bool = False,
        edge_status: typing.Literal['append', 'dedupe', 'missing'] = 'append',
    ) -> None:
        self._FakeDeploymentPlugin_recent = recent  # for visibility
        # The endpoint instantiates a new plugin per call so we patch the
        # handler factory directly to inject the prepared rows.
        plugin = _FakeDeploymentPlugin()
        plugin._recent = recent  # type: ignore[attr-defined]
        self.mocks['handler'] = self._start(
            mock.patch(
                f'{_MODULE}._handler',
                return_value=plugin,
            )
        )
        self.mocks['load_envs'] = self._start(
            mock.patch(
                f'{_MODULE}._load_resync_environments',
                return_value=environments
                if environments is not None
                else [o.environment for o in recent],
            )
        )
        self.mocks['release_exists'] = self._start(
            mock.patch(
                f'{_MODULE}._release_id_for',
                # Existing returns a release_id; missing returns None
                return_value='existing-release-id' if release_exists else None,
            )
        )
        self.mocks['upsert_release_node'] = self._start(
            mock.patch(
                f'{_MODULE}._upsert_release_node',
                return_value='upserted-release-id',
            )
        )
        # No pre-existing tagged Release for the commit by default; a
        # reconcile test overrides this to exercise the SHA-ref path.
        self.mocks['existing_tag'] = self._start(
            mock.patch(
                f'{_MODULE}._existing_tag_for_committish',
                return_value=None,
            )
        )
        if edge_status == 'missing':
            self.mocks['append_deployment_event'].return_value = None
        else:
            outcome = 'noop' if edge_status == 'dedupe' else 'appended'
            edge = mock.Mock(
                deployments=[
                    mock.Mock(external_run_id=o.external_run_id)
                    for o in recent
                ]
            )
            self.mocks['append_deployment_event'].return_value = (
                edge,
                outcome,
            )

    def _observed(
        self,
        *,
        environment: str = 'infrastructure-testing',
        ref: str | None = 'main',
        sha: str = '2668cd0abcdef',
        status: str = 'success',
        external_run_id: str = '12345',
        creator: str | None = 'octocat',
        creator_subject: str | None = None,
        release_notes: str | None = None,
    ) -> RemoteDeployment:
        return RemoteDeployment(
            environment=environment,
            sha=sha,
            ref=ref,
            status=typing.cast('typing.Any', status),
            created_at=datetime.datetime(
                2026, 5, 13, 14, 0, tzinfo=datetime.UTC
            ),
            external_run_id=external_run_id,
            run_url='https://gh/runs/12345',
            deployment_url=(
                'https://api.github.com/repos/octo/demo/deployments/12345'
            ),
            description='Bump foo',
            release_notes=release_notes,
            creator=creator,
            creator_subject=creator_subject,
        )

    def _run_resync(
        self, limit: int = 1, *, reconcile: bool = False
    ) -> project_deployments.ResyncSummary:
        return asyncio.run(
            project_deployments.resync_for_project(
                self.mock_db,
                org_slug='myorg',
                project_id='proj1',
                auth=self.auth_context,
                limit=limit,
                reconcile=reconcile,
            )
        )

    def test_resync_persists_release_and_event_for_sha(self) -> None:
        observed = self._observed()
        self._arm([observed], release_exists=False)
        summary = self._run_resync()
        self.assertEqual(summary.projects, 1)
        self.assertEqual(summary.observed, 1)
        self.assertEqual(summary.releases_created, 1)
        self.assertEqual(summary.releases_updated, 0)
        self.assertEqual(summary.events_recorded, 1)
        self.assertEqual(summary.errors, [])
        # Sha-style ref produces (tag=None, committish=sha[:7]).
        upsert_call = self.mocks['upsert_release_node'].call_args
        self.assertIsNone(upsert_call.kwargs['tag'])
        self.assertEqual(upsert_call.kwargs['committish'], '2668cd0')
        append_call = self.mocks['append_deployment_event'].call_args
        self.assertEqual(
            append_call.kwargs['release_id'], 'upserted-release-id'
        )
        self.assertEqual(
            append_call.kwargs['env_slug'], 'infrastructure-testing'
        )
        self.assertEqual(append_call.kwargs['external_run_id'], '12345')
        self.assertEqual(append_call.kwargs['timestamp'], observed.created_at)

    def test_resync_uses_semver_ref_as_tag(self) -> None:
        self._arm(
            [self._observed(ref='v1.2.3', sha='deadbeefcafebabe')],
            release_exists=True,
        )
        summary = self._run_resync()
        self.assertEqual(summary.releases_created, 0)
        self.assertEqual(summary.releases_updated, 1)
        upsert_call = self.mocks['upsert_release_node'].call_args
        self.assertEqual(upsert_call.kwargs['tag'], 'v1.2.3')
        self.assertEqual(upsert_call.kwargs['committish'], 'deadbee')

    def test_resync_prefers_release_notes_over_description(self) -> None:
        # A deployment against a release tag carries the release body; it
        # becomes the Release node's notes while the short deploy
        # description still supplies the title.
        self._arm(
            [
                self._observed(
                    ref='v2.0.0',
                    sha='deadbeefcafebabe',
                    release_notes="## What's Changed\n- servicelib",
                )
            ],
            release_exists=False,
        )
        self._run_resync()
        upsert_call = self.mocks['upsert_release_node'].call_args
        self.assertEqual(
            upsert_call.kwargs['notes_markdown'],
            "## What's Changed\n- servicelib",
        )
        self.assertEqual(upsert_call.kwargs['title'], 'Bump foo')

    def test_resync_falls_back_to_description_without_release_notes(
        self,
    ) -> None:
        # No release body (branch/SHA deploy) keeps the prior behavior:
        # the short deploy description supplies the notes.
        self._arm([self._observed(release_notes=None)], release_exists=False)
        self._run_resync()
        upsert_call = self.mocks['upsert_release_node'].call_args
        self.assertEqual(upsert_call.kwargs['notes_markdown'], 'Bump foo')

    def test_resync_reconciles_sha_ref_onto_existing_tag(self) -> None:
        # A deployment whose ref was a raw SHA carries no semver tag. When
        # a tagged Release already exists for the commit (created by the
        # webhook), resync reconciles onto that tag -- rather than spawning
        # a duplicate untagged node -- and enriches its notes by tag.
        self._arm([self._observed(ref='main')], release_exists=True)
        self.mocks['existing_tag'].return_value = '3.23.4'
        notes = "## What's Changed\n- Fixed the breadcrumb"
        self.mocks['get_release_notes'] = self._start(
            mock.patch(f'{_MODULE}._get_release_notes', return_value=notes)
        )
        self._run_resync()
        upsert_call = self.mocks['upsert_release_node'].call_args
        # Reconciled onto the existing tag, and notes fetched by that tag.
        self.assertEqual(upsert_call.kwargs['tag'], '3.23.4')
        self.assertEqual(upsert_call.kwargs['committish'], '2668cd0')
        self.assertEqual(upsert_call.kwargs['notes_markdown'], notes)

    def test_resync_skips_an_ambiguous_retagged_commit(self) -> None:
        """A commit with two tags is skipped with a warning, not an error."""
        self._arm([self._observed(ref='main')], release_exists=True)
        self.mocks['existing_tag'].side_effect = ValueError('ambiguous')
        with self.assertLogs(project_deployments.LOGGER, 'WARNING') as logs:
            summary = self._run_resync()
        self.assertEqual(summary.errors, [])
        self.mocks['upsert_release_node'].assert_not_called()
        self.assertFalse(any('ERROR' in line for line in logs.output))

    def test_resync_400_when_plugin_opts_out(self) -> None:
        # Override the resolved plugin to advertise the no-sync flavor.
        self.mocks['resolve_capability'].return_value = _make_resolved(
            _FakeNoSyncDeploymentPlugin,
            slug='no-sync-deployment',
            name='No-Sync Deployment',
            sync=False,
            options={'owner': 'octo', 'repo': 'demo'},
        )
        with self.assertRaises(fastapi.HTTPException) as cm:
            self._run_resync()
        self.assertEqual(cm.exception.status_code, 400)
        self.assertIn('does not support', str(cm.exception.detail))

    def test_resync_no_environments_returns_zero(self) -> None:
        self._arm([], environments=[])
        summary = self._run_resync()
        self.assertEqual(summary.observed, 0)
        self.mocks['upsert_release_node'].assert_not_called()
        self.mocks['append_deployment_event'].assert_not_called()

    def test_resync_records_missing_edge_as_error(self) -> None:
        self._arm([self._observed()], edge_status='missing')
        summary = self._run_resync()
        self.assertEqual(len(summary.errors), 1)
        self.assertEqual(
            summary.errors[0].environment, 'infrastructure-testing'
        )
        self.assertEqual(summary.events_recorded, 0)

    def test_resync_does_not_write_operations_log_audit(self) -> None:
        """Resync must not poison ``argMax(performed_by, occurred_at)``.

        Backfilling historical remote deployments through the
        ``operations_log`` would attribute every event to whoever
        clicked "Resync", overriding the v1-migrated rows that already
        carry the real deployer.  The ``Deployment`` node alone
        carries the event during resync; in-product deploy / promote
        flows still write their own audit rows.
        """
        self._arm([self._observed()])
        self._run_resync()
        self.mocks['publish_rows'].assert_not_awaited()

    def test_resync_threads_creator_to_performed_by(self) -> None:
        """``observed.creator`` becomes ``DeploymentEvent.performed_by``."""
        self._arm([self._observed(creator='octocat')])
        self._run_resync()
        append_call = self.mocks['append_deployment_event'].call_args
        self.assertEqual(append_call.kwargs['performed_by'], 'octocat')

    def test_resync_resolves_creator_subject_to_imbi_user(self) -> None:
        """A resolvable ``creator_subject`` attributes the deploy to the
        matching Imbi user's email rather than the raw remote login."""
        self._arm([self._observed(creator='kevinv', creator_subject='42')])

        async def _resolver(subject: str) -> str | None:
            return 'kevin@example.com' if subject == '42' else None

        self._start(
            mock.patch(
                f'{_MODULE}.attribution.identity_integration_ids_for_project',
                new=mock.AsyncMock(return_value=['int-1']),
            )
        )
        self._start(
            mock.patch(
                f'{_MODULE}.attribution.make_user_resolver',
                return_value=_resolver,
            )
        )
        self._run_resync()
        append_call = self.mocks['append_deployment_event'].call_args
        self.assertEqual(
            append_call.kwargs['performed_by'], 'kevin@example.com'
        )

    def test_resync_unresolved_subject_keeps_login(self) -> None:
        """An unresolved subject falls back to the raw remote login."""
        self._arm([self._observed(creator='kevinv', creator_subject='99')])

        async def _resolver(_subject: str) -> str | None:
            return None

        self._start(
            mock.patch(
                f'{_MODULE}.attribution.identity_integration_ids_for_project',
                new=mock.AsyncMock(return_value=['int-1']),
            )
        )
        self._start(
            mock.patch(
                f'{_MODULE}.attribution.make_user_resolver',
                return_value=_resolver,
            )
        )
        self._run_resync()
        append_call = self.mocks['append_deployment_event'].call_args
        self.assertEqual(append_call.kwargs['performed_by'], 'kevinv')

    def test_resync_defaults_limit_to_one(self) -> None:
        """Absent ``limit`` keeps the cheap latest-per-env catch-up."""
        self._arm([self._observed()])
        self._run_resync()
        self.assertEqual(self.mocks['handler'].return_value._last_limit, 1)

    def test_resync_threads_limit_to_plugin(self) -> None:
        """``limit`` reaches ``list_recent_deployments`` for a deeper
        backfill that re-resolves historical attribution."""
        self._arm([self._observed()])
        self._run_resync(limit=50)
        self.assertEqual(self.mocks['handler'].return_value._last_limit, 50)

    def test_resync_falls_back_to_app_credentials_without_identity(
        self,
    ) -> None:
        """Identity-gated integration + no user connection must not 401.

        The backfill acts with the Integration's own GitHub App
        credentials (which the plugin turns into an installation token),
        so a headless sweep still records deployments.
        """
        self._arm([self._observed()], release_exists=False)

        def _identity_required(
            _db: object, _ctx: object, _resolved: object, _auth: object
        ) -> typing.NoReturn:
            raise fastapi.HTTPException(
                status_code=401,
                detail={
                    'error': 'identity_required',
                    'integration_id': 'int-1',
                    'start_url': '/me/identities/int-1/start',
                },
            )

        self.mocks['attach_identity'].side_effect = _identity_required
        self.mocks['decrypt_integration_credentials'].return_value = {
            'app_id': '971',
            'private_key': 'PEM',
        }
        summary = self._run_resync()
        self.assertEqual(summary.observed, 1)

    def test_resync_503_when_no_service_credentials(self) -> None:
        """No identity connection *and* no service secret is a genuine
        misconfiguration -- surface it rather than silently no-op."""
        self._arm([self._observed()])

        def _identity_required(
            _db: object, _ctx: object, _resolved: object, _auth: object
        ) -> typing.NoReturn:
            raise fastapi.HTTPException(
                status_code=401,
                detail={
                    'error': 'identity_required',
                    'integration_id': 'int-1',
                    'start_url': '/me/identities/int-1/start',
                },
            )

        self.mocks['attach_identity'].side_effect = _identity_required
        self.mocks['decrypt_integration_credentials'].return_value = {}
        with self.assertRaises(fastapi.HTTPException) as cm:
            self._run_resync()
        self.assertEqual(cm.exception.status_code, 503)


class ResyncActiveStateShadowTestCase(ResyncProjectDeploymentsTestCase):
    """The read-only active-state comparison a resync ends with.

    Every case drives ``resync_for_project`` with a plugin that reports
    currency, then reads the categories off ``summary.active_state`` --
    which is the aggregate of the per-environment log lines.  Nothing
    here may write, and nothing here may change the resync outcome.
    """

    def _arm_state(
        self,
        state: EnvironmentDeploymentState | Exception,
        *,
        derived_release_id: str | None = None,
        known_run_ids: tuple[str, ...] = (),
        release_exists: bool = True,
    ) -> None:
        self._arm(
            [self._observed()],
            release_exists=release_exists,
        )
        plugin = self.mocks['handler'].return_value
        if isinstance(state, Exception):
            plugin.get_environment_state = mock.AsyncMock(side_effect=state)
        else:
            plugin.get_environment_state = mock.AsyncMock(return_value=[state])
        env = 'infrastructure-testing'

        def _execute(query, *_args, **_kwargs):
            if "d.status = 'success'" in query:
                return (
                    [
                        {
                            'slug': json.dumps(env),
                            'ts': json.dumps('2026-05-13T14:00:00+00:00'),
                            'external_run_id': json.dumps('12345'),
                            'release_id': json.dumps(derived_release_id),
                        }
                    ]
                    if derived_release_id is not None
                    else []
                )
            if 'd.external_run_id IN' in query:
                return [
                    {'external_run_id': json.dumps(run_id)}
                    for run_id in known_run_ids
                ]
            return []

        self.mock_db.execute = mock.AsyncMock(side_effect=_execute)

    def _state(
        self,
        resolution: typing.Literal['found', 'none', 'unknown', 'error'],
        *,
        active: RemoteDeployment | None = None,
    ) -> EnvironmentDeploymentState:
        return EnvironmentDeploymentState(
            environment='infrastructure-testing',
            active=active,
            latest=active,
            active_resolution=resolution,
        )

    def test_shadow_reports_derived_disagrees_with_remote(self) -> None:
        # The newest local success names a different release than the
        # one the remote says is serving the environment.
        self._arm_state(
            self._state('found', active=self._observed()),
            derived_release_id='older-release-id',
            known_run_ids=('12345',),
        )
        summary = self._run_resync()
        self.assertEqual(
            summary.active_state, {'derived_disagrees_with_remote': 1}
        )

    def test_shadow_reports_remote_unknown(self) -> None:
        # A bounded scan that stopped before exhaustion carries no
        # opinion, so nothing is compared against it.
        self._arm_state(
            self._state('unknown'),
            derived_release_id='older-release-id',
        )
        summary = self._run_resync()
        self.assertEqual(summary.active_state, {'remote_unknown': 1})

    def test_shadow_reports_deployment_missing_locally(self) -> None:
        # The active deployment's run id has no local Deployment node:
        # missing data, which is what the active deployment falling
        # outside the recent window looks like.
        self._arm_state(
            self._state('found', active=self._observed()),
            derived_release_id='older-release-id',
        )
        summary = self._run_resync()
        self.assertEqual(
            summary.active_state, {'deployment_missing_locally': 1}
        )

    def test_shadow_reports_agreement(self) -> None:
        # The event-derived candidate and the remote name the same
        # release: the healthy case.
        self._arm_state(
            self._state('found', active=self._observed()),
            derived_release_id='existing-release-id',
            known_run_ids=('12345',),
        )
        summary = self._run_resync()
        self.assertEqual(summary.active_state, {'derived_matches_remote': 1})

    def test_shadow_failure_leaves_resync_successful(self) -> None:
        # Observation is diagnostic: a provider failure degrades to a
        # warning and the backfill's own result stands.
        self._arm_state(RuntimeError('GitHub returned 503'))
        with self.assertLogs(_MODULE, level='WARNING'):
            summary = self._run_resync()
        self.assertEqual(summary.observed, 1)
        self.assertEqual(summary.events_recorded, 1)
        self.assertEqual(summary.errors, [])
        self.assertIsNone(summary.active_state)

    def test_shadow_skipped_when_plugin_cannot_report(self) -> None:
        # ``get_environment_state`` is optional; the capability default
        # raises ``NotImplementedError`` and the resync carries on.
        self._arm([self._observed()], release_exists=True)
        summary = self._run_resync()
        self.assertEqual(summary.events_recorded, 1)
        self.assertIsNone(summary.active_state)


class ResyncActiveStateReconcileTestCase(ResyncActiveStateShadowTestCase):
    """What a reconciling resync adds to the comparison.

    Armed exactly like the observation cases; ``reconcile=True`` imports
    an active deployment that Imbi never recorded and reports a provider
    that could not answer.
    """

    def test_reconcile_reports_nothing_active(self) -> None:
        # The provider exhausted its result set with no active
        # deployment: counted, and not an error.
        self._arm_state(self._state('none'))
        summary = self._run_resync(reconcile=True)
        self.assertEqual(summary.active_state, {'remote_none': 1})
        self.assertEqual(summary.errors, [])

    def test_reconcile_scan_capped_is_not_an_error(self) -> None:
        # A scan that stopped at its cap knows nothing about what is
        # active, so it must never be read as "nothing active".
        self._arm_state(self._state('unknown'))
        summary = self._run_resync(reconcile=True)
        self.assertEqual(summary.active_state, {'remote_unknown': 1})
        self.assertEqual(summary.errors, [])

    def test_reconcile_records_a_provider_error(self) -> None:
        # A reconciliation that could not read the provider is not a
        # clean pass.
        self._arm_state(self._state('error'))
        summary = self._run_resync(reconcile=True)
        self.assertEqual(summary.active_state, {'remote_error': 1})
        self.assertEqual(len(summary.errors), 1)
        self.assertEqual(
            summary.errors[0].environment, 'infrastructure-testing'
        )

    def test_reconcile_reports_no_local_release(self) -> None:
        # The active deployment's version resolves to no Release, which
        # is missing data.
        self._arm_state(
            self._state('found', active=self._observed()),
            known_run_ids=('12345',),
            release_exists=False,
        )
        summary = self._run_resync(reconcile=True)
        self.assertEqual(summary.active_state, {'release_missing_locally': 1})

    def test_reconcile_imports_active_outside_the_window(self) -> None:
        # The active deployment is older than the recent-event window,
        # so nothing in the observation list describes it.  It gets
        # applied like any observation, so it becomes the newest success.
        active = self._observed(external_run_id='999', sha='0ldc0ffee123')
        self._arm_state(
            self._state('found', active=active),
            known_run_ids=('999',),
        )
        self._run_resync(reconcile=True)
        appended = [
            call.kwargs['external_run_id']
            for call in self.mocks['append_deployment_event'].await_args_list
        ]
        self.assertIn('999', appended)

    def test_observation_only_run_writes_nothing(self) -> None:
        # The default: the comparison still runs, but nothing is
        # imported.
        active = self._observed(external_run_id='999', sha='0ldc0ffee123')
        self._arm_state(
            self._state('found', active=active),
            known_run_ids=('999',),
        )
        self._run_resync()
        appended = [
            call.kwargs['external_run_id']
            for call in self.mocks['append_deployment_event'].await_args_list
        ]
        self.assertNotIn('999', appended)


class SavedReleaseNotesDraftTestCase(ProjectDeploymentsTestCase):
    """One draft serves everyone until an input of it changes."""

    def _draft(self, **body: typing.Any) -> dict[str, typing.Any]:
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments/'
                'draft-release-notes',
                json={
                    'base_sha': 'aaa',
                    'head_sha': 'bbb',
                    'last_tag': 'v1.0.0',
                    **body,
                },
            )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _next_draft(self, notes: str, version: str = 'v1.1.0') -> None:
        self.mock_anthropic.complete_json.return_value = CompletionResult(
            data=DraftReleaseNotes(
                bump='minor',
                version=version,
                reasoning='added feature foo',
                notes_markdown=notes,
            )
        )

    def test_draft_is_shared_until_regenerated(self) -> None:
        first = self._draft()
        self._next_draft('## Second')
        self.auth_context.user = self.test_user.model_copy(
            update={'email': 'other@example.com'}
        )
        self.assertEqual(self._draft(), first)
        self.mock_anthropic.complete_json.assert_awaited_once()

        regenerated = self._draft(regenerate=True)
        self.assertEqual(regenerated['notes_markdown'], '## Second')
        self.assertEqual(self._draft(), regenerated)
        self.assertEqual(self.mock_anthropic.complete_json.await_count, 2)
        self.assertEqual(self.valkey.ttls, {30 * 24 * 60 * 60})

    def test_draft_drafts_again_when_an_input_changes(
        self,
    ) -> None:
        self._draft()
        changes = mock.AsyncMock(return_value=['+ pkg:pypi/httpx 0.28.1'])
        self._draft(head_sha='ccc')
        with mock.patch(f'{_MODULE}._dependency_changes', new=changes):
            self._draft()
        self.mock_anthropic.default_model = 'claude-other'
        self._draft()
        self.assertEqual(self.mock_anthropic.complete_json.await_count, 4)

    def test_draft_does_not_save_a_degraded_draft(self) -> None:
        self.mock_anthropic.complete_json.side_effect = [
            CompletionResult(
                data=DraftReleaseNotes(
                    bump='patch',
                    version='v1.0.1',
                    reasoning='AI unavailable',
                    notes_markdown='### other',
                ),
                degraded=True,
                degraded_reason='unavailable',
            ),
            self.mock_anthropic.complete_json.return_value,
        ]
        self.assertTrue(self._draft()['degraded'])
        self.assertEqual(self.valkey.data, {})
        self.assertFalse(self._draft()['degraded'])

    def test_draft_outlives_the_day_for_semver_only(
        self,
    ) -> None:
        """The date changes a calendar version, and no semver one."""
        for last_tag, calls in (('v1.0.0', 1), ('2026.10.01', 2)):
            self.mock_anthropic.complete_json.reset_mock()
            for day in (12, 13):
                today = datetime.date(2026, 10, day)
                self.test_app.dependency_overrides[
                    _local_time._local_today
                ] = lambda today=today: today
                with self.subTest(last_tag=last_tag, day=day):
                    self._next_draft('## Notes', f'2026.10.{day}')
                    data = self._draft(last_tag=last_tag)
            self.assertEqual(
                self.mock_anthropic.complete_json.await_count, calls
            )
        self.assertEqual(data['version'], '2026.10.13')

    def test_draft_works_without_valkey(self) -> None:
        broken = mock.MagicMock(
            get=mock.AsyncMock(side_effect=ConnectionError),
            set=mock.AsyncMock(side_effect=ConnectionError),
        )
        for client in (broken, None):
            with self.subTest(client=client):
                self.test_app.dependency_overrides[
                    scoring._inject_optional_client
                ] = lambda client=client: client
                self.assertEqual(self._draft()['notes_markdown'], '## Foo')

    def test_draft_at_the_same_time_share_a_call(self) -> None:
        """Also when the result is degraded, so nobody waits in line."""
        data = self.mock_anthropic.complete_json.return_value.data

        async def both() -> list[httpx.Response]:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.test_app),
                base_url='http://test',
            ) as client:
                return await asyncio.gather(
                    *(
                        client.post(
                            '/organizations/myorg/projects/proj1/'
                            'deployments/draft-release-notes',
                            json={
                                'base_sha': 'aaa',
                                'head_sha': 'bbb',
                                'regenerate': regenerate,
                            },
                        )
                        for regenerate in (False, True, False)
                    )
                )

        for degraded in (True, False):

            async def slow(
                *_args: object, degraded: bool = degraded, **_kwargs: object
            ) -> CompletionResult[DraftReleaseNotes]:
                await asyncio.sleep(0.05)
                return CompletionResult(data=data, degraded=degraded)

            self.mock_anthropic.complete_json = mock.AsyncMock(
                side_effect=slow
            )
            with self.subTest(degraded=degraded):
                responses = asyncio.run(both())
                self.assertEqual(
                    [(r.status_code, r.json()['degraded']) for r in responses],
                    [(200, degraded)] * 3,
                )
                self.mock_anthropic.complete_json.assert_awaited_once()
                self.assertEqual(project_deployments._DRAFTS_IN_FLIGHT, {})


class ResyncEndpointTestCase(ProjectDeploymentsTestCase):
    """The resync endpoint validates, enqueues, and returns 202."""

    def setUp(self) -> None:
        super().setUp()
        self.test_app.dependency_overrides[scoring._inject_optional_client] = (
            lambda: mock.AsyncMock()
        )

    def _post(self, query: str = '') -> typing.Any:
        with testclient.TestClient(self.test_app) as client:
            return client.post(
                '/organizations/myorg/projects/proj1/deployments/resync'
                + query
            )

    def test_resync_enqueues(self) -> None:
        with (
            mock.patch.object(
                project_deployments.deployment_sync_queue,
                'enqueue_deployment_sync',
                mock.AsyncMock(return_value=True),
            ) as enqueue,
            mock.patch.object(
                project_deployments.deployment_sync_service,
                'set_status',
                mock.AsyncMock(),
            ) as set_status,
        ):
            response = self._post('?limit=50')
        self.assertEqual(response.status_code, 202, response.text)
        self.assertTrue(response.json()['enqueued'])
        self.assertEqual(enqueue.await_args.kwargs['limit'], 50)
        kwargs = set_status.await_args.kwargs
        self.assertEqual(kwargs['status'], 'queued')
        # The optimistic write is guarded by a pre-enqueue timestamp so
        # a worker that already finished the job cannot be clobbered.
        self.assertIsInstance(kwargs['only_if_before'], str)
        self.assertFalse(kwargs['retry'])

    def test_resync_debounced_skips_status(self) -> None:
        with (
            mock.patch.object(
                project_deployments.deployment_sync_queue,
                'enqueue_deployment_sync',
                mock.AsyncMock(return_value=False),
            ),
            mock.patch.object(
                project_deployments.deployment_sync_service,
                'set_status',
                mock.AsyncMock(),
            ) as set_status,
        ):
            response = self._post()
        self.assertEqual(response.status_code, 202, response.text)
        self.assertFalse(response.json()['enqueued'])
        set_status.assert_not_awaited()

    def test_resync_400_when_plugin_opts_out(self) -> None:
        self.mocks['resolve_capability'].return_value = _make_resolved(
            _FakeNoSyncDeploymentPlugin,
            slug='no-sync-deployment',
            name='No-Sync Deployment',
            sync=False,
            options={'owner': 'octo', 'repo': 'demo'},
        )
        response = self._post()
        self.assertEqual(response.status_code, 400)
        self.assertIn('does not support', response.json()['detail'])

    def test_resync_rejects_out_of_range_limit(self) -> None:
        """``limit`` is clamped to the 1..100 GitHub per-page window."""
        self.assertEqual(self._post('?limit=0').status_code, 422)
        self.assertEqual(self._post('?limit=101').status_code, 422)

    def test_resync_requires_write_permission(self) -> None:
        non_admin = models.User(
            email='dev@example.com',
            display_name='Dev',
            is_active=True,
            is_admin=False,
            password_hash=password.hash_password('testpassword123'),
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.auth_context = permissions.AuthContext(
            user=non_admin,
            session_id='test-session',
            auth_method='jwt',
            permissions={'project:deployment:read'},
        )

        async def _ctx() -> permissions.AuthContext:
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = _ctx
        response = self._post()
        self.assertEqual(response.status_code, 403)

    def test_get_sync_status(self) -> None:
        from imbi.api.deployment_sync import service as sync_service

        status = sync_service.DeploymentSyncStatus(
            status='success', observed=3, events_recorded=2
        )
        with mock.patch.object(
            sync_service, 'read_status', mock.AsyncMock(return_value=status)
        ):
            with testclient.TestClient(self.test_app) as client:
                response = client.get(
                    '/organizations/myorg/projects/proj1/deployments'
                    '/sync-status'
                )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['observed'], 3)
        self.assertEqual(data['events_recorded'], 2)

    def test_get_promote_status_of_a_tag(self) -> None:
        # UI-6: a watcher reads the record of its own tag.
        from imbi.api.release_promote import service as promote_service

        read = mock.AsyncMock(
            return_value=promote_service.PromoteStatus(
                status='success', tag='1.0.0'
            )
        )
        with mock.patch.object(promote_service, 'read_status', read):
            with testclient.TestClient(self.test_app) as client:
                response = client.get(
                    '/organizations/myorg/projects/proj1/deployments'
                    '/promote-status',
                    params={'tag': '1.0.0'},
                )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['status'], 'success')
        read.assert_awaited_once_with(mock.ANY, 'proj1', '1.0.0')


class ReleaseNotesSystemTestCase(unittest.TestCase):
    """The system prompt links Imbi ticket keys to Imbi."""

    def setUp(self) -> None:
        self.config = mock.Mock(ui_url='https://imbi.example.com')
        patcher = mock.patch(
            'imbi.api.settings.get_server_config', return_value=self.config
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_imbi_tickets_link_to_the_organization(self) -> None:
        system = project_deployments._release_notes_system('acme')
        self.assertIn(
            '[T-12](https://imbi.example.com/tickets/acme/T-12)', system
        )
        self.assertNotIn('@@', system)

    def test_without_a_ui_url_imbi_tickets_are_plain_text(self) -> None:
        self.config.ui_url = ''
        system = project_deployments._release_notes_system('acme')
        self.assertIn('Emit each as plain text like `T-12`', system)
        self.assertNotIn('/tickets/', system)
        self.assertNotIn('@@', system)

    def test_the_jira_rule_excludes_imbi_tickets(self) -> None:
        system = project_deployments._release_notes_system('acme')
        self.assertIn('every other whole [A-Z]+-\\d+ key', system)
        self.assertIn('never a\n  standalone T-\\d+', system)
        self.assertIn('such as ANT-42, is a Jira', system)
        self.assertIn('https://aweber.atlassian.net/browse/', system)


class ReleaseNotesPromptTestCase(unittest.TestCase):
    """Direct tests for ``_build_release_notes_prompt``."""

    def test_component_changes_lists_only_differences(self) -> None:
        from imbi.api.endpoints.project_deployments import _component_changes

        base = [
            {'purl_name': 'pkg:pypi/same', 'version': '1.0.0'},
            {'purl_name': 'pkg:pypi/bumped', 'version': '1.0.0'},
            {'purl_name': 'pkg:pypi/gone', 'version': '2.0.0'},
            {'purl_name': 'pkg:npm/react-is', 'version': '17.0.2'},
            {'purl_name': 'pkg:npm/react-is', 'version': '18.2.0'},
            {
                'purl_name': 'pkg:pypi/promoted',
                'version': '1.0.0',
                'groups': ['dev'],
            },
        ]
        head = [
            {'purl_name': 'pkg:pypi/same', 'version': '1.0.0'},
            {'purl_name': 'pkg:pypi/bumped', 'version': '2.0.0'},
            {
                'purl_name': 'pkg:pypi/new',
                'version': '0.1.0',
                'groups': ['dev'],
            },
            {
                'purl_name': 'pkg:npm/a-tool',
                'version': '3.0.0',
                'groups': ['dev'],
            },
            {'purl_name': 'pkg:npm/react-is', 'version': '18.2.0'},
            {'purl_name': 'pkg:pypi/promoted', 'version': '1.0.0'},
        ]
        self.assertEqual(
            _component_changes(base, head),
            [
                # Required changes first, so the prompt cap keeps them.
                '~ pkg:npm/react-is 17.0.2, 18.2.0 → 18.2.0',
                '~ pkg:pypi/bumped 1.0.0 → 2.0.0',
                '- pkg:pypi/gone 2.0.0',
                # Same version, moved from dev to required.
                '~ pkg:pypi/promoted 1.0.0 [dev] → 1.0.0',
                '+ pkg:npm/a-tool 3.0.0 [dev]',
                '+ pkg:pypi/new 0.1.0 [dev]',
            ],
        )

    def test_component_changes_groups_decide_required(self) -> None:
        # cdxgen --deep sets scope "required" on any imported package,
        # test-only imports included, so scope must not make it required.
        # An ungrouped "optional" package (an extra, or a non-CPython
        # marker) is still a runtime dependency, so it stays required.
        from imbi.api.endpoints.project_deployments import _component_changes

        base = [
            {
                'purl_name': 'pkg:pypi/pytest',
                'version': '8.0.0',
                'scope': 'required',
                'groups': ['dev'],
            },
            {
                'purl_name': 'pkg:pypi/requests',
                'version': '0.27.0',
                'scope': 'optional',
            },
        ]
        head = [
            {
                'purl_name': 'pkg:pypi/pytest',
                'version': '9.0.0',
                'scope': 'required',
                'groups': ['dev'],
            },
            {
                'purl_name': 'pkg:pypi/requests',
                'version': '0.28.0',
                'scope': 'optional',
            },
        ]
        self.assertEqual(
            _component_changes(base, head),
            [
                '~ pkg:pypi/requests 0.27.0 → 0.28.0',
                '~ pkg:pypi/pytest 8.0.0 [dev] → 9.0.0 [dev]',
            ],
        )

    def test_prompt_dependency_changes(self) -> None:
        from imbi.api.endpoints.project_deployments import (
            _PROMPT_DEPENDENCY_CAP,
            _build_release_notes_prompt,
        )

        def build(changes: list[str] | None) -> str:
            return _build_release_notes_prompt(
                'proj', 'v1.0.0', 'a', 'b', [], dependency_changes=changes
            )

        self.assertNotIn('Dependency changes', build(None))
        self.assertIn('Dependency changes (from SBOMs): none', build([]))
        many = [f'+ pkg:pypi/p{i} 1.0.0' for i in range(205)]
        prompt = build(many)
        self.assertIn(
            f'(+{205 - _PROMPT_DEPENDENCY_CAP} more omitted)', prompt
        )
        self.assertIn(many[_PROMPT_DEPENDENCY_CAP - 1], prompt)
        self.assertNotIn(many[_PROMPT_DEPENDENCY_CAP], prompt)

    def test_prompt_includes_commit_bodies(self) -> None:
        from imbi.api.endpoints.project_deployments import (
            _build_release_notes_prompt,
        )

        commits = [
            Commit(
                sha='a',
                short_sha='aaa',
                message='Add widgets (#8)',
                body='## Summary\nAdds the widget endpoint.',
            ),
            Commit(sha='b', short_sha='bbb', message='Subject only'),
        ]
        prompt = _build_release_notes_prompt(
            'proj', 'v1.0.0', 'a', 'b', commits
        )
        self.assertIn('Adds the widget endpoint.', prompt)
        self.assertIn('    ## Summary', prompt)
        self.assertIn('bbb Subject only', prompt)

    def test_prompt_truncates_long_bodies(self) -> None:
        from imbi.api.endpoints.project_deployments import (
            _PROMPT_BODY_CAP,
            _build_release_notes_prompt,
        )

        commits = [
            Commit(
                sha='a',
                short_sha='aaa',
                message='Big one',
                body='x' * (_PROMPT_BODY_CAP + 500),
            )
        ]
        prompt = _build_release_notes_prompt('proj', None, 'a', 'b', commits)
        self.assertIn('(truncated)', prompt)
        self.assertNotIn('x' * (_PROMPT_BODY_CAP + 1), prompt)

    def test_truncated_body_stays_within_cap(self) -> None:
        """The marker counts against the cap, not on top of it."""
        from imbi.api.endpoints.project_deployments import (
            _PROMPT_BODY_CAP,
            _truncate_commit_body,
        )

        for extra in (1, 500, 10_000):
            with self.subTest(extra=extra):
                truncated = _truncate_commit_body(
                    'x' * (_PROMPT_BODY_CAP + extra)
                )
                self.assertLessEqual(len(truncated), _PROMPT_BODY_CAP)
                self.assertTrue(truncated.endswith('(truncated)'))

    def test_body_at_cap_is_untouched(self) -> None:
        from imbi.api.endpoints.project_deployments import (
            _PROMPT_BODY_CAP,
            _truncate_commit_body,
        )

        body = 'x' * _PROMPT_BODY_CAP
        self.assertEqual(_truncate_commit_body(body), body)


class FallbackNotesTestCase(unittest.TestCase):
    """Direct tests for ``_classify_bump`` and ``_fallback_notes``."""

    def test_classify_bump_breaking(self) -> None:
        from imbi.api.endpoints.project_deployments import _classify_bump

        commits = [Commit(sha='a', short_sha='a', message='feat!: drop')]
        self.assertEqual(_classify_bump(commits), 'major')
        self.assertEqual(_classify_bump(commits, 'v1.4.2'), 'major')

    def test_classify_bump_breaking_below_one_is_minor(self) -> None:
        """The label matches the 0.x tag: breaking on 0.x is minor."""
        from imbi.api.endpoints.project_deployments import _classify_bump

        commits = [Commit(sha='a', short_sha='a', message='feat!: drop')]
        self.assertEqual(_classify_bump(commits, 'v0.4.2'), 'minor')
        self.assertEqual(_classify_bump(commits, '0.4.2'), 'minor')

    def test_version_matches_bump(self) -> None:
        from imbi.api.endpoints.project_deployments import (
            _version_matches_bump,
        )

        self.assertTrue(_version_matches_bump('v1.2.3', 'v2.0.0', 'major'))
        self.assertFalse(_version_matches_bump('v1.2.3', 'v1.3.0', 'major'))
        # The prefix is the tag policy's business, not the bump's.
        self.assertTrue(_version_matches_bump('v1.2.3', '1.3.0', 'minor'))
        self.assertFalse(_version_matches_bump('v1.2.3', '1.3.1', 'minor'))
        # A version only a custom policy accepts is not a semver bump.
        self.assertTrue(_version_matches_bump('v1.2.3', 'REL-42', 'minor'))
        # Nothing to check against: no tag, or a calendar version.
        self.assertTrue(_version_matches_bump(None, 'v0.1.0', 'major'))
        self.assertTrue(
            _version_matches_bump('2026.10.22', '2026.10.23', 'major')
        )

    def test_classify_bump_feature(self) -> None:
        from imbi.api.endpoints.project_deployments import _classify_bump

        commits = [Commit(sha='a', short_sha='a', message='feat: new thing')]
        self.assertEqual(_classify_bump(commits), 'minor')

    def test_classify_bump_patch_default(self) -> None:
        from imbi.api.endpoints.project_deployments import _classify_bump

        commits = [Commit(sha='a', short_sha='a', message='fix: thing')]
        self.assertEqual(_classify_bump(commits), 'patch')

    def test_fallback_notes_groups_by_prefix(self) -> None:
        from imbi.api.endpoints.project_deployments import _fallback_notes

        commits = [
            Commit(sha='a', short_sha='aaa', message='feat: one'),
            Commit(sha='b', short_sha='bbb', message='fix: two'),
            Commit(sha='c', short_sha='ccc', message='feat: three'),
        ]
        body = _fallback_notes(commits)
        self.assertIn('### feat', body)
        self.assertIn('### fix', body)
        self.assertIn('feat: one (aaa)', body)
        self.assertIn('fix: two (bbb)', body)

    def test_fallback_notes_empty(self) -> None:
        from imbi.api.endpoints.project_deployments import _fallback_notes

        self.assertIn('No commits', _fallback_notes([]))

    def test_fallback_notes_falls_back_to_other_for_long_prefix(self) -> None:
        from imbi.api.endpoints.project_deployments import _fallback_notes

        commits = [
            Commit(
                sha='a',
                short_sha='aaa',
                message='thisprefixiswaytoolong: hi',
            ),
        ]
        body = _fallback_notes(commits)
        self.assertIn('### other', body)


class SafeAuditUrlTestCase(unittest.TestCase):
    """Direct tests for ``safe_audit_url`` (L22)."""

    def test_returns_none_for_none(self) -> None:
        from imbi.api.endpoints._helpers import safe_audit_url

        self.assertIsNone(safe_audit_url(None))

    def test_allows_http_and_https(self) -> None:
        from imbi.api.endpoints._helpers import safe_audit_url

        for url in (
            'http://example.com/run/42',
            'https://github.com/o/r/actions/runs/1',
        ):
            self.assertEqual(safe_audit_url(url), url)

    def test_strips_javascript_scheme(self) -> None:
        from imbi.api.endpoints._helpers import safe_audit_url

        self.assertIsNone(safe_audit_url('javascript:alert(1)'))
        self.assertIsNone(safe_audit_url('JavaScript:alert(1)'))

    def test_strips_data_scheme(self) -> None:
        from imbi.api.endpoints._helpers import safe_audit_url

        self.assertIsNone(safe_audit_url('data:text/html,<script>x</script>'))

    def test_strips_file_scheme(self) -> None:
        from imbi.api.endpoints._helpers import safe_audit_url

        self.assertIsNone(safe_audit_url('file:///etc/passwd'))


class DeployedOperationLogTestCase(unittest.TestCase):
    """The audit row records both release identities."""

    @staticmethod
    def _build(**kwargs: typing.Any) -> dict[str, typing.Any]:
        from imbi.api.endpoints._helpers import deployed_operation_log

        entry = deployed_operation_log(
            project_id='p1',
            organization_id='org-1',
            project_slug='webform',
            environment_slug='production',
            recorded_by='dang@aweber.com',
            performed_by='dang@aweber.com',
            action='deploy',
            **kwargs,
        )
        return json.loads(entry.description)

    def test_commit_sha_recorded_alongside_a_tag(self) -> None:
        # The UI joins the rows of one release train by tag *or*
        # committish, so a tagged row must still carry the committish.
        description = self._build(version='1.29.0', commit_sha='c67213d')
        self.assertEqual('c67213d', description['commit_sha'])

    def test_commit_sha_defaults_to_none(self) -> None:
        description = self._build(version='1.29.0')
        self.assertIsNone(description['commit_sha'])


class RecordDeploymentAuditTestCase(unittest.IsolatedAsyncioTestCase):
    """A release-action row is complete when it is written (#488)."""

    async def _record(
        self,
        environment_slug: str,
        *,
        deployable: bool = False,
        action: str | None = None,
    ) -> list[dict[str, typing.Any]]:
        db = mock.AsyncMock()
        delivery = common_models.Delivery(
            deployable=deployable, releasable=not deployable
        )
        with (
            mock.patch(
                f'{_MODULE}.iggy.publish_rows', new_callable=mock.AsyncMock
            ) as publish,
            mock.patch(
                f'{_MODULE}._project_delivery',
                mock.AsyncMock(return_value=delivery),
            ),
            mock.patch(
                f'{_MODULE}.lookup_project_organization_id',
                mock.AsyncMock(return_value='org-1'),
            ) as lookup,
        ):
            await project_deployments._record_deployment_audit(
                db=db,
                project_id='p1',
                project_slug='webform',
                environment_slug=environment_slug,
                recorded_by='dang@aweber.com',
                action=action
                or ('release' if not environment_slug else 'deploy'),
                tag='1.2.3',
                committish='c67213d',
                plugin_slug='github',
                run_url=None,
            )
        if publish.await_args is None:
            lookup.assert_not_awaited()
            return []
        lookup.assert_awaited_once_with(db, 'p1')
        return publish.await_args.args[2]

    async def test_row_records_the_project_organization(self) -> None:
        [row] = await self._record('production')
        self.assertEqual('org-1', row['organization_id'])

    async def test_release_action_row_is_born_completed(self) -> None:
        [row] = await self._record('')
        self.assertIsNotNone(row['completed_at'])
        self.assertEqual(row['occurred_at'], row['completed_at'])

    async def test_library_release_action_is_released(self) -> None:
        [row] = await self._record('')
        self.assertEqual('Released', row['entry_type'])

    async def test_service_release_action_writes_no_row(self) -> None:
        self.assertEqual([], await self._record('', deployable=True))

    async def test_service_blocker_delete_is_audited(self) -> None:
        [row] = await self._record(
            '', deployable=True, action='blocker-deleted'
        )
        self.assertEqual('Released', row['entry_type'])

    async def test_rollout_row_stays_open(self) -> None:
        [row] = await self._record('production', deployable=True)
        self.assertIsNone(row['completed_at'])
        self.assertEqual('Deployed', row['entry_type'])

    async def test_delivery_lookup_failure_logs_action_and_tag(self) -> None:
        # #1216: the row is lost, so the log must say which one.
        with (
            mock.patch(
                f'{_MODULE}._project_delivery',
                mock.AsyncMock(side_effect=RuntimeError('db down')),
            ),
            mock.patch(
                f'{_MODULE}.iggy.publish_rows', new_callable=mock.AsyncMock
            ) as publish,
            self.assertLogs(project_deployments.LOGGER, 'ERROR') as logs,
        ):
            await project_deployments._record_deployment_audit(
                db=mock.AsyncMock(),
                project_id='p1',
                project_slug='webform',
                environment_slug='',
                recorded_by='dang@aweber.com',
                action='publish',
                tag='1.2.3',
                committish='c67213d',
                plugin_slug='github',
                run_url=None,
            )
        publish.assert_not_awaited()
        [message] = logs.output
        self.assertIn('p1', message)
        self.assertIn('publish', message)
        self.assertIn('1.2.3', message)


class DispatchDrivenPromoteTestCase(ProjectDeploymentsTestCase):
    """Promote dispatches the Release workflow when one is configured.

    The workflow owns the tag and the remote Release, so the endpoint
    creates neither -- it records the ``Release`` node, dispatches, and
    hands off to the watcher.
    """

    _BASE = '/organizations/myorg/projects/proj1/deployments'
    _PROMOTE: typing.ClassVar[dict[str, typing.Any]] = {
        'action': 'promote',
        'from_environment': 'testing',
        'to_environment': 'staging',
        'from_committish': 'e6a13a0d6cf93cd5af4eef2a0ca13035aea64192',
        'tag': '0.1.5',
        'release_name': 'Release 0.1.5',
        'release_notes_markdown': '## What changed',
    }

    def _enable_dispatch(
        self,
        *,
        workflow: str = 'release.yml',
        handler: type[DeploymentCapability] | None = None,
    ) -> None:
        """Opt this test into the dispatch path.

        Deliberately *not* in ``setUp``: this class inherits every test on
        ``ProjectDeploymentsTestCase``, and configuring a Release workflow
        for all of them would silently reroute the inherited promote tests
        onto the dispatch branch.
        """
        _DispatchingDeploymentPlugin.dispatches.clear()
        _DispatchingDeploymentPlugin.run_id = '4242'
        self.mocks['resolve_capability'].return_value = _make_resolved(
            handler or _DispatchingDeploymentPlugin,
            options={'owner': 'octo', 'repo': 'demo'},
            capability_options=(
                {'artifact_workflow': workflow} if workflow else {}
            ),
        )
        self.upsert = self._start(
            mock.patch(f'{_MODULE}._upsert_release_node', return_value='rel1')
        )
        self.deployable = self._start(
            mock.patch(f'{_MODULE}._project_is_deployable', return_value=True)
        )
        self.enqueue = self._start(
            mock.patch(
                f'{_MODULE}.release_promote_queue.enqueue_release_promote',
                return_value=True,
            )
        )
        self.set_status = self._start(
            mock.patch(
                f'{_MODULE}.release_promote_service.set_status',
                return_value=None,
            )
        )
        self.create_tag = self._start(
            mock.patch(f'{_MODULE}._promote_cut_tag', return_value=None)
        )

    def _promote(self, **overrides: typing.Any) -> httpx.Response:
        body = {**self._PROMOTE, **overrides}
        with testclient.TestClient(self.test_app) as client:
            return client.post(self._BASE, json=body)

    def test_dispatches_instead_of_cutting_the_tag(self) -> None:
        self._enable_dispatch()
        response = self._promote()
        self.assertEqual(response.status_code, 202)
        data = response.json()
        self.assertEqual('building', data['phase'])
        self.assertEqual('4242', data['artifact_run_id'])
        self.assertEqual('0.1.5', data['tag'])
        self.assertTrue(data['watched'])
        self.assertIsNone(data['warning'])
        self.assertEqual(1, len(_DispatchingDeploymentPlugin.dispatches))
        # The endpoint must not cut the tag itself any more.
        self.create_tag.assert_not_called()

    def test_a_lost_claim_refuses_without_a_dispatch(self) -> None:
        # SYN-8: another request claimed the tag after the read-only
        # check.  This one must not dispatch, and must not delete the
        # release node that the other request uses.
        self._enable_dispatch()
        self.mocks['claim_build'].return_value = False
        response = self._promote()
        self.assertEqual(409, response.status_code)
        self.assertEqual([], _DispatchingDeploymentPlugin.dispatches)
        self.assertEqual([], self._deletes())

    def test_a_failed_dispatch_releases_the_claim(self) -> None:
        self._enable_dispatch(handler=self._failing_dispatch())
        with self.assertRaises(RuntimeError):
            self._promote()
        statuses = [
            call.kwargs['status'] for call in self.set_status.await_args_list
        ]
        self.assertEqual(['failed'], statuses)

    def test_always_sends_the_commit_input(self) -> None:
        """release-tag.yaml tags the tip of main when ``commit`` is empty.

        Omitting it would silently release a different tree than the one
        being promoted, and the run would still go green -- so this is a
        correctness guard, not a nicety.
        """
        self._enable_dispatch()
        self._promote()
        inputs = _DispatchingDeploymentPlugin.dispatches[0]['inputs']
        self.assertEqual('e6a13a0', inputs['commit'])
        self.assertTrue(inputs['commit'])

    def test_dispatch_input_mapping(self) -> None:
        self._enable_dispatch()
        self._promote()
        dispatch = _DispatchingDeploymentPlugin.dispatches[0]
        # Dispatched from the default branch: workflow_dispatch resolves
        # the workflow file on the ref, and the tag does not exist yet.
        self.assertEqual('main', dispatch['ref'])
        self.assertEqual('0.1.5', dispatch['version'])
        inputs = dispatch['inputs']
        self.assertEqual('Release 0.1.5', inputs['description'])
        self.assertEqual('## What changed', inputs['release_notes'])
        self.assertEqual('staging', inputs['environment'])
        # The D6 seam: Imbi owns Deployment creation now.
        self.assertEqual('false', inputs['create_deployment'])

    def test_deployment_inputs_omitted_for_a_releasable_project(self) -> None:
        """A releasable project's workflow declares neither input.

        Publishing *is* the release for a library, so its variant of
        release.yml drops ``environment`` and ``create_deployment``
        entirely -- and workflow_dispatch 422s the whole call when it is
        handed an input the workflow does not declare, so sending them
        anyway fails the release outright.
        """
        self._enable_dispatch()
        self.deployable.return_value = False
        self._promote()
        inputs = _DispatchingDeploymentPlugin.dispatches[0]['inputs']
        self.assertNotIn('create_deployment', inputs)
        self.assertNotIn('environment', inputs)
        # The universal inputs are unaffected.
        self.assertEqual('Release 0.1.5', inputs['description'])
        self.assertEqual('e6a13a0', inputs['commit'])

    def test_description_falls_back_to_the_tag(self) -> None:
        """``description`` is required by release.yml, so never send empty."""
        self._enable_dispatch()
        self._promote(release_name=None)
        inputs = _DispatchingDeploymentPlugin.dispatches[0]['inputs']
        self.assertEqual('0.1.5', inputs['description'])

    def test_records_the_release_node_before_dispatching(self) -> None:
        """A failed build needs a node to block."""
        self._enable_dispatch()
        self._promote()
        self.upsert.assert_awaited_once()
        kwargs = self.upsert.await_args.kwargs
        self.assertEqual('0.1.5', kwargs['tag'])
        self.assertEqual('e6a13a0', kwargs['committish'])
        # No release URL yet -- the build has not created one.
        self.assertIsNone(kwargs['release_url'])

    def test_enqueues_a_watch_job_carrying_the_promoter(self) -> None:
        self._enable_dispatch()
        with mock.patch(
            'imbi.api.release_periods.resolve_sha',
            new=mock.AsyncMock(return_value='e6a13a0' + 'a' * 33),
        ):
            self._promote()
        self.enqueue.assert_awaited_once()
        job = self.enqueue.await_args.args[1]
        self.assertEqual('0.1.5', job.tag)
        self.assertEqual('e6a13a0', job.committish)
        # The full sha the dispatch gate re-checks (#1119).
        self.assertEqual('e6a13a0' + 'a' * 33, job.approved_sha)
        self.assertEqual('staging', job.to_environment)
        self.assertEqual('testing', job.from_environment)
        self.assertEqual('4242', job.run_id)
        self.assertEqual('rel1', job.release_id)
        self.assertTrue(job.deploy)
        self.assertEqual('admin@example.com', job.requested_by)
        # SYN-2: the identity a reclaimed job finds its deployment by.
        self.assertTrue(job.requested_at)

    def test_the_run_status_is_written_before_the_enqueue(self) -> None:
        """The watcher can finish before the endpoint writes again.

        A 'building' write after the enqueue would hide its result.
        """
        self._enable_dispatch()
        seen: list[list[str]] = []

        async def enqueue(*_args: object) -> bool:
            seen.append(
                [c.kwargs['status'] for c in self.set_status.await_args_list]
            )
            return True

        self.enqueue.side_effect = enqueue
        self._promote()
        self.assertEqual([['building']], seen)
        self.assertEqual(1, self.set_status.await_count)

    def test_the_building_write_is_owner_scoped(self) -> None:
        """A newer promote can take over a stale claim of the tag.

        The 'building' write after the dispatch must not replace it.
        """
        self._enable_dispatch()
        self._promote()
        building = self.set_status.await_args_list[0].kwargs
        self.assertEqual('building', building['status'])
        self.assertTrue(building['owner'])

    def test_a_failed_approved_sha_lookup_still_dispatches(self) -> None:
        """A ClickHouse error leaves the dispatch gate the short sha."""
        self._enable_dispatch()
        with mock.patch(
            'imbi.api.release_periods.resolve_sha',
            new=mock.AsyncMock(side_effect=RuntimeError('clickhouse down')),
        ):
            self._promote()
        self.assertEqual('', self.enqueue.await_args.args[1].approved_sha)

    def test_releasable_only_project_queues_a_build_only_job(self) -> None:
        self._enable_dispatch()
        self.deployable.return_value = False
        self._promote()
        self.assertFalse(self.enqueue.await_args.args[1].deploy)

    def test_unqueueable_watch_warns_and_is_not_watched(self) -> None:
        self._enable_dispatch()
        self.enqueue.return_value = False
        data = self._promote().json()
        self.assertFalse(data['watched'])
        self.assertIn('could not queue a watcher', data['warning'])
        # Valkey can have stored the job: keep a result of its watcher.
        failed = self.set_status.await_args.kwargs
        self.assertEqual('failed', failed['status'])
        self.assertEqual('building', failed['while_status'])
        self.assertTrue(failed['owner'])

    def test_missing_run_id_warns_and_skips_the_watch(self) -> None:
        self._enable_dispatch()
        _DispatchingDeploymentPlugin.run_id = None
        data = self._promote().json()
        self.assertFalse(data['watched'])
        self.assertIn('did not report a run id', data['warning'])
        self.enqueue.assert_not_awaited()

    def test_blocked_release_is_refused_before_dispatching(self) -> None:
        self._enable_dispatch()
        self.mock_db.execute = mock.AsyncMock(
            return_value=[
                {
                    'release': json.dumps(
                        {'tag': '0.1.5', 'committish': 'e6a13a0'}
                    ),
                    'blocker': json.dumps(
                        {
                            'id': 'blk1',
                            'type': 'build-failure',
                            'description': 'Bad build',
                            'status': 'open',
                        }
                    ),
                }
            ]
        )
        response = self._promote()
        self.assertEqual(response.status_code, 409)
        self.assertEqual([], _DispatchingDeploymentPlugin.dispatches)

    def test_legacy_path_when_no_release_workflow_configured(self) -> None:
        """A blank Release workflow keeps cutting the tag inline."""
        self._enable_dispatch(workflow='')
        response = self._promote()
        self.assertEqual(response.status_code, 202)
        self.assertIsNone(response.json()['phase'])
        self.assertEqual([], _DispatchingDeploymentPlugin.dispatches)
        self.create_tag.assert_awaited_once()

    # -- Preflighting the configured workflow ------------------------------

    def _deletes(self) -> list[dict[str, typing.Any]]:
        """Params of every ``Release`` node deletion that ran."""
        return [
            call.args[1]
            for call in self.mock_db.execute.await_args_list
            if 'DETACH DELETE r' in call.args[0]
        ]

    def test_missing_workflow_is_refused_before_anything_is_written(
        self,
    ) -> None:
        """The whole point: a typo'd option costs nothing but a 400.

        Dispatching it would 404 from inside the plugin and arrive as a
        bare 500, with a ``Release`` node already written for a tag the
        remote will never carry.
        """
        self._enable_dispatch(
            handler=_listing_plugin(
                '.github/workflows/ci.yaml', '.github/workflows/docs.yaml'
            )
        )
        response = self._promote()
        self.assertEqual(response.status_code, 400)
        detail = response.json()['detail']
        self.assertIn("'release.yml'", detail)
        self.assertIn('does not exist', detail)
        # Names what *is* there, so the operator can spot the typo.
        self.assertIn('ci.yaml', detail)
        self.assertEqual([], _DispatchingDeploymentPlugin.dispatches)
        self.upsert.assert_not_awaited()
        self.assertEqual([], self._deletes())

    def test_workflow_matched_by_file_name(self) -> None:
        self._enable_dispatch(
            handler=_listing_plugin('.github/workflows/release.yml')
        )
        self.assertEqual(202, self._promote().status_code)
        self.assertEqual(1, len(_DispatchingDeploymentPlugin.dispatches))

    def test_workflow_matched_by_repo_relative_path(self) -> None:
        self._enable_dispatch(
            workflow='.github/workflows/release.yml',
            handler=_listing_plugin('.github/workflows/release.yml'),
        )
        self.assertEqual(202, self._promote().status_code)
        self.assertEqual(1, len(_DispatchingDeploymentPlugin.dispatches))

    def test_workflow_matched_by_remote_id(self) -> None:
        """A numeric id is what the workflow dropdown stores."""
        self._enable_dispatch(
            workflow='1234567',
            handler=_listing_plugin(
                '.github/workflows/release.yml', ids=('1234567',)
            ),
        )
        self.assertEqual(202, self._promote().status_code)
        self.assertEqual(1, len(_DispatchingDeploymentPlugin.dispatches))

    def test_unlistable_workflows_do_not_block_the_dispatch(self) -> None:
        """The preflight explains a misconfiguration; it does not gate.

        A listing call that errors says nothing about whether the workflow
        exists, so refusing on it would turn one flaky read into a release
        that cannot be cut.
        """
        self._enable_dispatch(handler=_listing_plugin(raises=True))
        self.assertEqual(202, self._promote().status_code)
        self.assertEqual(1, len(_DispatchingDeploymentPlugin.dispatches))

    def test_repo_with_no_workflows_at_all_is_refused(self) -> None:
        """An empty list is an answer, unlike a failed listing call."""
        self._enable_dispatch(handler=_listing_plugin())
        response = self._promote()
        self.assertEqual(response.status_code, 400)
        self.assertIn('Workflows found: none', response.json()['detail'])
        self.upsert.assert_not_awaited()

    # -- Abandoning the node a failed dispatch orphaned --------------------

    def _failing_dispatch(
        self, exc: BaseException | None = None
    ) -> type[DeploymentCapability]:
        failure = exc or RuntimeError('workflow_dispatch 422')

        class _FailingPlugin(_DispatchingDeploymentPlugin):
            async def create_deployment_artifact(  # type: ignore[override]
                self, ctx, credentials, ref, version, inputs=None
            ):
                raise failure

        return _FailingPlugin

    @staticmethod
    def _remote_error(status: int) -> httpx.HTTPStatusError:
        """The error a plugin's ``raise_for_status`` raises for *status*."""
        request = httpx.Request(
            'POST', 'https://api.gh/actions/workflows/release.yml/dispatches'
        )
        return httpx.HTTPStatusError(
            f'HTTP {status}',
            request=request,
            response=httpx.Response(
                status, request=request, json={'message': 'nope'}
            ),
        )

    def test_failed_dispatch_removes_the_release_it_created(self) -> None:
        """No tag was cut, so no release should be left claiming one."""
        self._enable_dispatch(handler=self._failing_dispatch())
        with self.assertRaises(RuntimeError):
            self._promote()
        deletes = self._deletes()
        self.assertEqual(1, len(deletes))
        self.assertEqual('rel1', deletes[0]['release_id'])
        # Only while this promote owns the node.
        self.assertTrue(deletes[0]['owner'])

    def _untags(self) -> list[dict[str, typing.Any]]:
        """Params of every tag-removal that ran."""
        return [
            call.args[1]
            for call in self.mock_db.execute.await_args_list
            if 'SET r.tag = NULL' in call.args[0]
        ]

    def test_failed_dispatch_untags_an_adopted_release(self) -> None:
        """An adopted node is older than the promote, so it survives.

        ``_adopt_untagged_release`` tags the node the resync built from
        the commit's testing deployments; deleting that on a failed
        dispatch would take the testing history with it.  Only the tag
        this call put on comes back off.
        """
        self._enable_dispatch(handler=self._failing_dispatch())
        self._start(
            mock.patch(
                f'{_MODULE}._adopt_untagged_release',
                return_value='rel-testing',
            )
        )
        seen: list[int] = []
        self.set_status.side_effect = lambda *_a, **_k: seen.append(
            len(self._untags())
        )
        with self.assertRaises(RuntimeError):
            self._promote()
        self.assertEqual([], self._deletes())
        untags = self._untags()
        self.assertEqual(1, len(untags))
        self.assertEqual('rel-testing', untags[0]['release_id'])
        # The claim ends while the node still carries the tag, and only
        # for the Releases this promote owns.
        self.assertEqual([0], seen)
        ended = self.set_status.await_args.kwargs
        self.assertEqual('failed', ended['status'])
        self.assertEqual(untags[0]['owner'], ended['owner'])

    def test_failed_dispatch_keeps_a_release_it_did_not_create(self) -> None:
        """Re-promoting a tag must not delete the earlier promote's node.

        ``_upsert_release_node`` keys on ``(project, committish, tag)``, so
        a retry lands on the release the first attempt created -- which may
        have shipped, or be blocked, and is not this call's to discard.
        """
        self._enable_dispatch(handler=self._failing_dispatch())
        self._start(
            mock.patch(f'{_MODULE}._release_id_for', return_value='rel1')
        )
        with self.assertRaises(RuntimeError):
            self._promote()
        self.assertEqual([], self._deletes())

    # -- Explaining a refused dispatch -------------------------------------

    def test_remote_404_is_a_400_not_a_500(self) -> None:
        """Reachable when the preflight's own listing call failed open."""
        self._enable_dispatch(
            handler=self._failing_dispatch(self._remote_error(404))
        )
        response = self._promote()
        self.assertEqual(response.status_code, 400)
        detail = response.json()['detail']
        self.assertIn("no Release workflow named 'release.yml'", detail)
        self.assertEqual(1, len(self._deletes()))

    def test_remote_422_names_what_the_remote_rejects(self) -> None:
        """The three ways a real workflow still refuses to be dispatched."""
        self._enable_dispatch(
            handler=self._failing_dispatch(self._remote_error(422))
        )
        response = self._promote()
        self.assertEqual(response.status_code, 400)
        detail = response.json()['detail']
        self.assertIn('workflow_dispatch trigger', detail)
        self.assertIn("'main'", detail)
        self.assertIn('does not declare an input', detail)

    def test_remote_403_is_reported_as_a_refusal(self) -> None:
        self._enable_dispatch(
            handler=self._failing_dispatch(self._remote_error(403))
        )
        response = self._promote()
        self.assertEqual(response.status_code, 403)
        self.assertIn('disabled workflow', response.json()['detail'])

    def test_remote_5xx_is_a_502(self) -> None:
        self._enable_dispatch(
            handler=self._failing_dispatch(self._remote_error(500))
        )
        response = self._promote()
        self.assertEqual(response.status_code, 502)
        self.assertIn('HTTP 500', response.json()['detail'])
        self.assertIn('was not started', response.json()['detail'])

    def test_the_remotes_own_message_is_not_echoed_to_the_client(
        self,
    ) -> None:
        """Plugin text can carry internals; it belongs in the log."""
        self._enable_dispatch(
            handler=self._failing_dispatch(self._remote_error(422))
        )
        self.assertNotIn('nope', self._promote().json()['detail'])

    def test_a_plugin_timeout_keeps_its_own_status(self) -> None:
        """``call_with_timeout`` already answered 503; don't relabel it."""
        self._enable_dispatch(
            handler=self._failing_dispatch(
                fastapi.HTTPException(
                    status_code=503, detail='Plugin timed out'
                )
            )
        )
        with self.assertLogs(
            'imbi.api.endpoints.project_deployments', level='WARNING'
        ) as logs:
            response = self._promote()
        self.assertEqual(response.status_code, 503)
        self.assertEqual('Plugin timed out', response.json()['detail'])
        # An expected answer: a warning, not an error for Sentry.
        self.assertFalse(
            [r for r in logs.records if r.levelno >= logging.ERROR]
        )
        # Still abandoned: no build was accepted.
        self.assertEqual(1, len(self._deletes()))

    def test_an_unrecognized_failure_still_raises(self) -> None:
        """No guessing: an error we can't explain keeps its traceback."""
        self._enable_dispatch(handler=self._failing_dispatch())
        with self.assertRaises(RuntimeError):
            self._promote()

    def test_a_plugin_that_cannot_dispatch_abandons_the_node_too(self) -> None:
        """The 400 path leaves no more behind than the 500 path does."""

        class _NoDispatchPlugin(_DispatchingDeploymentPlugin):
            async def create_deployment_artifact(  # type: ignore[override]
                self, ctx, credentials, ref, version, inputs=None
            ):
                raise NotImplementedError

        self._enable_dispatch(handler=_NoDispatchPlugin)
        response = self._promote()
        self.assertEqual(response.status_code, 400)
        self.assertIn(
            'cannot dispatch a release workflow', response.json()['detail']
        )
        deletes = self._deletes()
        self.assertEqual(1, len(deletes))
        self.assertEqual('rel1', deletes[0]['release_id'])


class CiGateTestCase(ProjectDeploymentsTestCase):
    """ENG-102: promote / release off a red commit warns and confirms.

    The gate is deliberately narrow -- only ``'fail'`` stops anything.
    ``'unknown'`` is the status a project with no CI, a token without the
    check-runs scope, or a commit whose checks never ran all report, and
    treating that as a failure would refuse most promotes.
    """

    _BASE = '/organizations/myorg/projects/proj1/deployments'
    _PROMOTE: typing.ClassVar[dict[str, typing.Any]] = {
        'action': 'promote',
        'from_environment': 'testing',
        'to_environment': 'staging',
        'from_committish': '1a9c610',
        'tag': 'v6.4.0',
    }
    _CUT: typing.ClassVar[dict[str, typing.Any]] = {
        'committish': '1a9c610',
        'tag': 'v6.5.0',
    }
    _DEPLOY: typing.ClassVar[dict[str, typing.Any]] = {
        'action': 'deploy',
        'environment': 'testing',
        'committish': '1a9c610',
    }

    def _use(
        self, status: str = 'fail', *, raises: bool = False
    ) -> type[DeploymentCapability]:
        handler = _ci_plugin(status, raises=raises)
        self.mocks['resolve_capability'].return_value = _make_resolved(
            handler, options={'owner': 'octo', 'repo': 'demo'}
        )
        return handler

    def _promote(self, **overrides: typing.Any) -> httpx.Response:
        self.mocks['append_deployment_event'].return_value = mock.Mock()
        with testclient.TestClient(self.test_app) as client:
            return client.post(self._BASE, json={**self._PROMOTE, **overrides})

    def _deploy(self, **overrides: typing.Any) -> httpx.Response:
        self.mocks['append_deployment_event'].return_value = mock.Mock()
        with testclient.TestClient(self.test_app) as client:
            return client.post(self._BASE, json={**self._DEPLOY, **overrides})

    def _cut(self, **overrides: typing.Any) -> httpx.Response:
        with testclient.TestClient(self.test_app) as client:
            return client.post(
                f'{self._BASE}/releases/cut', json={**self._CUT, **overrides}
            )

    def _ci_stamps(self) -> list[dict[str, typing.Any]]:
        """Params of every ``ci_status_at_promote`` write that ran."""
        return [
            call.args[1]
            for call in self.mock_db.execute.await_args_list
            if 'ci_status_at_promote' in call.args[0]
        ]

    def _ci_override_writes(self) -> list[dict[str, typing.Any]]:
        """Params of every override-actor write that ran.

        A separate statement from the status write on purpose, so that a
        later green promote of the same tag cannot blank an override --
        which makes "did the actor get written at all?" the thing to
        assert, not what value the status write carried for it.
        """
        return [
            call.args[1]
            for call in self.mock_db.execute.await_args_list
            if 'ci_override_by' in call.args[0]
            and 'ci_status_at_promote' not in call.args[0]
        ]

    def _audit_description(self) -> dict[str, typing.Any]:
        row = self._published_audit_row()
        return typing.cast(
            'dict[str, typing.Any]', json.loads(row['description'])
        )

    # -- The gate ---------------------------------------------------------

    def test_promote_409_when_ci_failed(self) -> None:
        self._use('fail')
        response = self._promote()
        self.assertEqual(response.status_code, 409)
        detail = response.json()['detail']
        self.assertIn('CI failed for commit 1a9c610', detail)
        self.assertIn('acknowledge_ci_failure=true', detail)

    def test_promote_gate_runs_before_any_side_effect(self) -> None:
        """A refused promote must leave nothing behind to clean up.

        This is what makes the 409 safe to retry with the acknowledgement
        set: no tag was cut, no Release node written, and no deployment
        event recorded, so the resubmit is a first attempt, not a repair.
        """
        self._use('fail')
        cut_tag = self._start(
            mock.patch(f'{_MODULE}._promote_cut_tag', return_value=None)
        )
        upsert = self._start(
            mock.patch(f'{_MODULE}._upsert_release_node', return_value='rel1')
        )
        self.assertEqual(409, self._promote().status_code)
        cut_tag.assert_not_called()
        upsert.assert_not_called()
        self.mocks['append_deployment_event'].assert_not_called()

    def test_promote_proceeds_when_ci_unknown(self) -> None:
        """The design note's load-bearing case: unknown is not failure."""
        self._use('unknown')
        self.assertEqual(202, self._promote().status_code)

    def test_promote_proceeds_when_ci_warns(self) -> None:
        # ``warn`` is a cancelled or stale run, not a failing one.
        self._use('warn')
        self.assertEqual(202, self._promote().status_code)

    def test_promote_proceeds_when_ci_passes(self) -> None:
        self._use('pass')
        self.assertEqual(202, self._promote().status_code)

    def test_promote_proceeds_when_the_ci_lookup_raises(self) -> None:
        """A plugin that cannot answer must not read as a failing build."""
        self._use('fail', raises=True)
        self.assertEqual(202, self._promote().status_code)

    def test_promote_allowed_when_acknowledged(self) -> None:
        self._use('fail')
        response = self._promote(acknowledge_ci_failure=True)
        self.assertEqual(response.status_code, 202)
        self.assertEqual('v6.4.0', response.json()['tag'])

    # -- The record -------------------------------------------------------

    def test_acknowledged_promote_stamps_the_release_node(self) -> None:
        self._use('fail')
        self.assertEqual(
            202, self._promote(acknowledge_ci_failure=True).status_code
        )
        stamps = self._ci_stamps()
        self.assertEqual(1, len(stamps))
        self.assertEqual('fail', stamps[0]['ci_status'])
        overrides = self._ci_override_writes()
        self.assertEqual(1, len(overrides))
        self.assertEqual('admin@example.com', overrides[0]['overridden_by'])
        self.assertTrue(overrides[0]['overridden_at'])

    def test_green_promote_records_the_status_without_an_actor(self) -> None:
        """A clean promote is still recorded, but is not an override.

        Keeping the status either way is what lets a reader tell "shipped
        green" from "shipped with CI never having run"; writing no actor
        at all is what keeps it from looking like a decision someone made
        -- and, on a re-promote of a tag that was acknowledged while red,
        what keeps the real decision from being blanked.
        """
        self._use('pass')
        self.assertEqual(202, self._promote().status_code)
        stamps = self._ci_stamps()
        self.assertEqual(1, len(stamps))
        self.assertEqual('pass', stamps[0]['ci_status'])
        self.assertNotIn('overridden_by', stamps[0])
        self.assertNotIn('overridden_at', stamps[0])
        self.assertEqual([], self._ci_override_writes())

    def test_green_repromote_keeps_an_earlier_override(self) -> None:
        """Re-promoting a tag after CI goes green preserves the record.

        ``_upsert_release_node`` keys on ``(project, committish, tag)``,
        so the second promote writes to the same ``Release`` node.  A CI
        re-run that turns the commit green makes this the expected
        sequence, and blanking the actor on it would erase an
        acknowledgement that really happened.
        """
        self._use('fail')
        self.assertEqual(
            202, self._promote(acknowledge_ci_failure=True).status_code
        )
        self._use('pass')
        self.assertEqual(202, self._promote().status_code)

        stamps = self._ci_stamps()
        self.assertEqual(['fail', 'pass'], [s['ci_status'] for s in stamps])
        # The green pass touched the status only -- the sole override
        # write is still the acknowledged one.
        overrides = self._ci_override_writes()
        self.assertEqual(1, len(overrides))
        self.assertEqual('admin@example.com', overrides[0]['overridden_by'])

    def test_acknowledged_promote_records_the_override_in_the_ops_log(
        self,
    ) -> None:
        self._use('fail')
        self.assertEqual(
            202, self._promote(acknowledge_ci_failure=True).status_code
        )
        description = self._audit_description()
        self.assertTrue(description['ci_override'])
        self.assertEqual('fail', description['ci_status'])

    def test_clean_promote_records_no_override_in_the_ops_log(self) -> None:
        self._use('pass')
        self.assertEqual(202, self._promote().status_code)
        description = self._audit_description()
        self.assertFalse(description['ci_override'])
        self.assertEqual('pass', description['ci_status'])

    # -- deploy / redeploy ------------------------------------------------

    def test_deploy_409_when_ci_failed(self) -> None:
        self._use('fail')
        response = self._deploy()
        self.assertEqual(response.status_code, 409)
        detail = response.json()['detail']
        self.assertIn('CI failed for commit 1a9c610', detail)
        self.assertIn('before you deploy it', detail)
        self.assertIn('acknowledge_ci_failure=true', detail)

    def test_deploy_gate_runs_before_the_plugin_is_called(self) -> None:
        """A refused deploy must never reach the remote."""
        handler = self._use('fail')
        triggered: list[str] = []

        async def _record(self, ctx, credentials, ref_or_sha, inputs=None):
            triggered.append(ref_or_sha)
            raise AssertionError('the gate let a red commit through')

        self._start(mock.patch.object(handler, 'trigger_deployment', _record))
        self.assertEqual(409, self._deploy().status_code)
        self.assertEqual([], triggered)

    def test_deploy_allowed_when_acknowledged(self) -> None:
        self._use('fail')
        self.assertEqual(
            202, self._deploy(acknowledge_ci_failure=True).status_code
        )

    def test_deploy_proceeds_when_ci_unknown(self) -> None:
        self._use('unknown')
        self.assertEqual(202, self._deploy().status_code)

    def test_deploy_proceeds_when_ci_warns(self) -> None:
        self._use('warn')
        self.assertEqual(202, self._deploy().status_code)

    def test_deploy_proceeds_when_ci_passes(self) -> None:
        self._use('pass')
        self.assertEqual(202, self._deploy().status_code)

    def test_deploy_proceeds_when_the_ci_lookup_raises(self) -> None:
        self._use('fail', raises=True)
        self.assertEqual(202, self._deploy().status_code)

    def test_acknowledged_deploy_records_the_override_in_the_ops_log(
        self,
    ) -> None:
        """The deploy audit row carries the CI decision, like promote's."""
        self._use('fail')
        self._start(
            mock.patch(f'{_MODULE}._release_id_for', return_value='rel1')
        )
        self.assertEqual(
            202, self._deploy(acknowledge_ci_failure=True).status_code
        )
        description = self._audit_description()
        self.assertTrue(description['ci_override'])
        self.assertEqual('fail', description['ci_status'])

    def test_clean_deploy_records_no_override_in_the_ops_log(self) -> None:
        self._use('pass')
        self._start(
            mock.patch(f'{_MODULE}._release_id_for', return_value='rel1')
        )
        self.assertEqual(202, self._deploy().status_code)
        description = self._audit_description()
        self.assertFalse(description['ci_override'])
        self.assertEqual('pass', description['ci_status'])

    def test_redeploy_is_gated_too(self) -> None:
        """A rollback is a redeploy, and is gated on the ref it ships.

        Deliberate: the gate asks about the ref, not about the operator's
        reason for shipping it, so rolling back onto a red ref during an
        incident costs one acknowledgement rather than being silent.
        """
        self._use('fail')
        response = self._deploy(action='redeploy')
        self.assertEqual(409, response.status_code)
        self.assertIn('before you redeploy it', response.json()['detail'])
        self.assertEqual(
            202,
            self._deploy(
                action='redeploy', acknowledge_ci_failure=True
            ).status_code,
        )

    # -- releases/cut -----------------------------------------------------

    def test_cut_release_409_when_ci_failed(self) -> None:
        self._use('fail')
        response = self._cut()
        self.assertEqual(response.status_code, 409)
        detail = response.json()['detail']
        self.assertIn('CI failed for commit 1a9c610', detail)
        # The action name comes from the caller, so the copy fits the flow.
        self.assertIn('before you release it', detail)

    def test_cut_release_allowed_when_acknowledged(self) -> None:
        self._use('fail')
        response = self._cut(acknowledge_ci_failure=True)
        self.assertEqual(response.status_code, 201)
        self.assertEqual('v6.5.0', response.json()['tag'])
        stamps = self._ci_stamps()
        self.assertEqual(1, len(stamps))
        self.assertEqual('fail', stamps[0]['ci_status'])
        overrides = self._ci_override_writes()
        self.assertEqual(1, len(overrides))
        self.assertEqual('admin@example.com', overrides[0]['overridden_by'])

    def test_cut_release_proceeds_when_ci_unknown(self) -> None:
        self._use('unknown')
        self.assertEqual(201, self._cut().status_code)

    def test_cut_release_announces_the_release(self) -> None:
        """The ``release_recorded`` workflow trigger sees the cut."""
        self._use('unknown')
        with mock.patch(
            f'{_MODULE}._announce_release', mock.AsyncMock()
        ) as announce:
            self.assertEqual(201, self._cut().status_code)
        announce.assert_awaited_once()
        kwargs = announce.await_args.kwargs
        self.assertEqual(
            (kwargs['org_slug'], kwargs['project_id'], kwargs['tag']),
            ('myorg', 'proj1', 'v6.5.0'),
        )
        self.assertEqual('1a9c610', kwargs['committish'])
        self.assertEqual('admin@example.com', kwargs['performed_by'])

    # -- The pre-flight read ----------------------------------------------

    def test_check_status_endpoint_reports_the_plugin_status(self) -> None:
        self._use('fail')
        with testclient.TestClient(self.test_app) as client:
            response = client.get(
                f'{self._BASE}/check-status?committish=1a9c610'
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {'committish': '1a9c610', 'ci_status': 'fail'}, response.json()
        )

    def test_check_status_endpoint_degrades_to_unknown(self) -> None:
        """The banner must render even when check-runs cannot be read."""
        self._use('fail', raises=True)
        with testclient.TestClient(self.test_app) as client:
            response = client.get(
                f'{self._BASE}/check-status?committish=1a9c610'
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual('unknown', response.json()['ci_status'])


class ReleaseCutAnnounceTestCase(ProjectDeploymentsTestCase):
    """A cut announces its release only when it made the tag."""

    def _cut_with(
        self,
        *,
        create_tag: mock.AsyncMock | None = None,
        create_release: mock.AsyncMock | None = None,
        status_code: int = 201,
    ) -> mock.AsyncMock:
        """Cut v6.5.0 and return the ``_announce_release`` mock."""
        handler = _ci_plugin('unknown')
        self.mocks['resolve_capability'].return_value = _make_resolved(
            handler, options={'owner': 'octo', 'repo': 'demo'}
        )
        if create_tag is not None:
            self._start(mock.patch.object(handler, 'create_tag', create_tag))
        if create_release is not None:
            self._start(
                mock.patch.object(handler, 'create_release', create_release)
            )
        with (
            mock.patch(
                f'{_MODULE}._announce_release', mock.AsyncMock()
            ) as announce,
            testclient.TestClient(
                self.test_app, raise_server_exceptions=False
            ) as client,
        ):
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments/releases/cut',
                json={'committish': '1a9c610', 'tag': 'v6.5.0'},
            )
        self.assertEqual(status_code, response.status_code)
        return announce

    def test_announces_before_the_bookkeeping_that_can_fail(self) -> None:
        # A retry finds the tag and cannot announce it, so a failure
        # after the cut must not lose the announcement.
        self._start(
            mock.patch(
                f'{_MODULE}._set_release_ci_override',
                mock.AsyncMock(side_effect=RuntimeError('db down')),
            )
        )
        announce = self._cut_with(status_code=500)
        announce.assert_awaited_once()

    def test_no_tag_and_no_release_announces_nothing(self) -> None:
        announce = self._cut_with(
            create_tag=mock.AsyncMock(side_effect=RuntimeError('down')),
            create_release=mock.AsyncMock(side_effect=RuntimeError('down')),
        )
        announce.assert_not_awaited()

    def test_a_release_without_its_tag_announces_nothing(self) -> None:
        # The remote release makes its tag at the default branch head,
        # not at the requested commit.
        announce = self._cut_with(
            create_tag=mock.AsyncMock(side_effect=RuntimeError('down')),
        )
        announce.assert_not_awaited()

    def test_a_tag_without_a_release_announces(self) -> None:
        announce = self._cut_with(
            create_release=mock.AsyncMock(side_effect=RuntimeError('down')),
        )
        announce.assert_awaited_once()

    def _tag_at(self, sha: str) -> None:
        """Make the tag exist already, at ``sha``."""
        self.resolve_committish = mock.AsyncMock(
            return_value=Commit(sha=sha, short_sha=sha[:7], message='hi')
        )
        self.create_tag = mock.AsyncMock(
            side_effect=httpx.HTTPStatusError(
                'already exists',
                request=httpx.Request('POST', 'https://api.gh/git/refs'),
                response=httpx.Response(
                    422, json={'message': 'Reference already exists'}
                ),
            )
        )
        self._start(
            mock.patch.object(
                _FakeDeploymentPlugin,
                'resolve_committish',
                self.resolve_committish,
            )
        )

    def test_a_tag_that_already_existed_announces_nothing(self) -> None:
        # A retry of a cut that Imbi made: the tag names the commit.
        self._tag_at('1a9c6101' + '0' * 32)
        announce = self._cut_with(create_tag=self.create_tag)
        announce.assert_not_awaited()

    def test_a_tag_at_another_commit_is_refused(self) -> None:
        # #1626: no Release for a commit that the tag does not name.
        self._tag_at('b' * 40)
        with mock.patch(f'{_MODULE}._upsert_release_node') as upsert:
            announce = self._cut_with(
                create_tag=self.create_tag, status_code=409
            )
        upsert.assert_not_called()
        announce.assert_not_awaited()


class DispatchCiGateTestCase(CiGateTestCase):
    """The CI gate also covers the dispatch-driven promote path.

    This is the path where a red commit matters most: the Release workflow
    itself cuts the tag, so without the gate Imbi would hand a failing
    commit to a build whose whole job is to make it a release.
    """

    def _use(
        self, status: str = 'fail', *, raises: bool = False
    ) -> type[DeploymentCapability]:
        """Resolve to a dispatching plugin with a Release workflow set."""
        _DispatchingDeploymentPlugin.dispatches.clear()
        _DispatchingDeploymentPlugin.run_id = '4242'
        handler = _ci_plugin(
            status, raises=raises, base=_DispatchingDeploymentPlugin
        )
        self.mocks['resolve_capability'].return_value = _make_resolved(
            handler,
            options={'owner': 'octo', 'repo': 'demo'},
            capability_options={'artifact_workflow': 'release.yml'},
        )
        self._start(
            mock.patch(f'{_MODULE}._project_is_deployable', return_value=True)
        )
        self._start(
            mock.patch(
                f'{_MODULE}.release_promote_queue.enqueue_release_promote',
                return_value=True,
            )
        )
        self._start(
            mock.patch(
                f'{_MODULE}.release_promote_service.set_status',
                return_value=None,
            )
        )
        return handler

    def test_cut_release_announces_the_release(self) -> None:
        """A cut that starts a release workflow announces nothing: the
        release is announced when the build finishes."""
        self._use('unknown')
        with mock.patch(
            f'{_MODULE}._announce_release', mock.AsyncMock()
        ) as announce:
            self.assertEqual(201, self._cut().status_code)
        announce.assert_not_awaited()

    def test_dispatch_refused_when_ci_failed(self) -> None:
        self._use('fail')
        self.assertEqual(409, self._promote().status_code)
        # Nothing was dispatched, so no build can tag the red commit.
        self.assertEqual([], _DispatchingDeploymentPlugin.dispatches)

    def test_dispatch_allowed_when_acknowledged(self) -> None:
        self._use('fail')
        response = self._promote(acknowledge_ci_failure=True)
        self.assertEqual(response.status_code, 202)
        self.assertEqual('building', response.json()['phase'])
        self.assertEqual(1, len(_DispatchingDeploymentPlugin.dispatches))
        # Stamped before the dispatch, because on this path the ops-log row
        # is only written after a *green* build -- an override whose build
        # then failed would otherwise leave no trace of the decision.
        stamps = self._ci_stamps()
        self.assertEqual(1, len(stamps))
        self.assertEqual('fail', stamps[0]['ci_status'])
        overrides = self._ci_override_writes()
        self.assertEqual(1, len(overrides))
        self.assertEqual('admin@example.com', overrides[0]['overridden_by'])

    # The two inherited ops-log assertions do not hold on this path, and
    # why they don't is the whole reason the Release node is stamped: the
    # audit row is not written until the build lands, so it cannot be the
    # only record of a decision made now.  ``_release_ci_override`` is what
    # carries it across that gap (see ReleaseCiOverrideTestCase).

    def test_acknowledged_promote_records_the_override_in_the_ops_log(
        self,
    ) -> None:
        self._use('fail')
        self.assertEqual(
            202, self._promote(acknowledge_ci_failure=True).status_code
        )
        self.mocks['publish_rows'].assert_not_called()

    def test_clean_promote_records_no_override_in_the_ops_log(self) -> None:
        self._use('pass')
        self.assertEqual(202, self._promote().status_code)
        self.mocks['publish_rows'].assert_not_called()


class TagRecheckTestCase(ProjectDeploymentsTestCase):
    """#1331: a deploy or promote that dispatches a ref name during a
    release period resolves the ref again and refuses a moved one."""

    _APPROVED = 'a' * 40

    def _arrange(self, resolved_to: Commit | Exception) -> None:
        """Not ``setUp``: the inherited tests must keep their plugin."""
        self.resolved_to = resolved_to
        self.dispatched: list[str] = []
        test = self

        class _Plugin(_FakeDeploymentPlugin):
            async def resolve_committish(  # type: ignore[override]
                self, ctx, credentials, committish
            ):
                if isinstance(test.resolved_to, Exception):
                    raise test.resolved_to
                return test.resolved_to

            async def trigger_deployment(  # type: ignore[override]
                self, ctx, credentials, ref_or_sha, inputs=None
            ):
                test.dispatched.append(ref_or_sha)
                return await super().trigger_deployment(
                    ctx, credentials, ref_or_sha, inputs
                )

        self.mocks['resolve_capability'].return_value = _make_resolved(_Plugin)
        self.mocks['append_deployment_event'].return_value = mock.Mock()
        self._start(
            mock.patch(
                'imbi.api.release_periods.assert_not_in_release_period',
                new=mock.AsyncMock(return_value=self._APPROVED),
            )
        )

    _BODIES: typing.ClassVar[dict[str, dict[str, str]]] = {
        'deploy': {
            'action': 'deploy',
            'environment': 'production',
            'committish': 'aaaaaaa',
            'ref_label': 'v1.2.3',
        },
        'promote': {
            'action': 'promote',
            'from_environment': 'staging',
            'to_environment': 'production',
            'from_committish': 'aaaaaaa',
            'tag': 'v1.2.3',
        },
    }

    def _post(self, action: str) -> typing.Any:
        with testclient.TestClient(
            self.test_app, raise_server_exceptions=False
        ) as client:
            return client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json=self._BODIES[action],
            )

    def test_an_unmoved_tag_deploys(self) -> None:
        self._arrange(
            Commit(sha=self._APPROVED.upper(), short_sha='a', message='m')
        )
        for action in ('deploy', 'promote'):
            with self.subTest(action=action):
                self.dispatched.clear()
                self.assertEqual(202, self._post(action).status_code)
                self.assertEqual(['v1.2.3'], self.dispatched)

    def test_a_moved_tag_is_refused(self) -> None:
        self._arrange(Commit(sha='b' * 40, short_sha='b', message='m'))
        for action in ('deploy', 'promote'):
            with self.subTest(action=action):
                response = self._post(action)
                self.assertEqual(409, response.status_code)
                self.assertIn('moved', response.json()['detail'])
                self.assertEqual([], self.dispatched)

    def test_a_failed_resolve_is_refused(self) -> None:
        self._arrange(httpx.ConnectError('x'))
        for action in ('deploy', 'promote'):
            with self.subTest(action=action):
                self.assertGreaterEqual(self._post(action).status_code, 500)
                self.assertEqual([], self.dispatched)


class ReleaseInFlightGuardTestCase(ProjectDeploymentsTestCase):
    """A second cut of a tag already building is refused with a 409.

    An in-flight release is derived state, not a stored node: the tag it
    is cutting does not exist in the graph until the build lands, so
    nothing else on this endpoint knows it is coming.  The UI gates on
    the same ``promote-status`` reading, but a courtesy is not a guard --
    a second tab or a scripted caller reaches here regardless.
    """

    _BASE = '/organizations/myorg/projects/proj1/deployments'
    _CUT: typing.ClassVar[dict[str, typing.Any]] = {
        'committish': '1a9c610',
        'tag': 'v6.5.0',
    }
    _PROMOTE: typing.ClassVar[dict[str, typing.Any]] = {
        'action': 'promote',
        'from_environment': 'testing',
        'to_environment': 'staging',
        'from_committish': '1a9c610',
        'tag': 'v6.5.0',
    }

    def _in_flight(
        self,
        status: str,
        tag: str | None,
        updated_at: datetime.datetime | None = None,
    ) -> None:
        self._start(
            mock.patch(
                f'{_MODULE}.release_promote_service.read_status',
                return_value=release_promote_service.PromoteStatus(
                    status=typing.cast(typing.Any, status),
                    tag=tag,
                    updated_at=updated_at,
                ),
            )
        )

    def _cut(self, **overrides: typing.Any) -> httpx.Response:
        with testclient.TestClient(self.test_app) as client:
            return client.post(
                f'{self._BASE}/releases/cut', json={**self._CUT, **overrides}
            )

    def _promote(self, **overrides: typing.Any) -> httpx.Response:
        self.mocks['append_deployment_event'].return_value = mock.Mock()
        with testclient.TestClient(self.test_app) as client:
            return client.post(self._BASE, json={**self._PROMOTE, **overrides})

    def test_cut_409_while_the_same_tag_is_building(self) -> None:
        self._in_flight('building', 'v6.5.0')
        response = self._cut()
        self.assertEqual(409, response.status_code)
        detail = response.json()['detail']
        self.assertIn('v6.5.0 is already building', detail)

    def test_cut_409_while_the_same_tag_is_deploying(self) -> None:
        self._in_flight('deploying', 'v6.5.0')
        self.assertEqual(409, self._cut().status_code)

    def test_a_recent_status_still_gates(self) -> None:
        self._in_flight(
            'building', 'v6.5.0', datetime.datetime.now(datetime.UTC)
        )
        self.assertEqual(409, self._cut().status_code)

    def test_a_status_older_than_any_watch_does_not_gate(self) -> None:
        """SYN-1: a lost watch job must not refuse the tag for all time."""
        self._in_flight(
            'building',
            'v6.5.0',
            datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=2),
        )
        self.assertEqual(201, self._cut().status_code)

    def test_a_different_tag_is_allowed_through(self) -> None:
        """Not a mistake to refuse: an operator's judgement call.

        The promote status carries no queue, so a second *different* tag
        while one is in flight is a decision, not a duplicate click.
        """
        self._in_flight('building', 'v6.4.0')
        self.assertEqual(201, self._cut().status_code)

    def test_a_settled_promote_does_not_gate(self) -> None:
        self._in_flight('success', 'v6.5.0')
        self.assertEqual(201, self._cut().status_code)

    def test_an_untagged_in_flight_promote_does_not_gate(self) -> None:
        """The status exists before the tag is written to it.

        Gating on a blank tag would refuse every cut for the seconds
        between the dispatch and the worker's first write.
        """
        self._in_flight('building', None)
        self.assertEqual(201, self._cut().status_code)

    def test_promote_409_while_the_same_tag_is_building(self) -> None:
        self._in_flight('building', 'v6.5.0')
        response = self._promote()
        self.assertEqual(409, response.status_code)
        self.assertIn('promote it again', response.json()['detail'])


class ReleaseCiOverrideTestCase(unittest.IsolatedAsyncioTestCase):
    """Reading the promote-time CI decision back off the Release node.

    The dispatch path's audit row is written minutes later by the watcher,
    which must report what was decided at promote time rather than
    re-asking the plugin -- a re-run could have turned the commit green in
    between, and the row would then claim nothing was overridden.
    """

    async def test_reads_the_stamped_status_and_override(self) -> None:
        db = mock.AsyncMock()
        db.execute = mock.AsyncMock(
            return_value=[
                {'ci_status': 'fail', 'overridden_by': 'daves@aweber.com'}
            ]
        )
        status, overridden = await project_deployments._release_ci_override(
            db, project_id='p1', release_id='r1'
        )
        self.assertEqual('fail', status)
        self.assertTrue(overridden)

    async def test_blank_actor_is_not_an_override(self) -> None:
        db = mock.AsyncMock()
        db.execute = mock.AsyncMock(
            return_value=[{'ci_status': 'pass', 'overridden_by': ''}]
        )
        status, overridden = await project_deployments._release_ci_override(
            db, project_id='p1', release_id='r1'
        )
        self.assertEqual('pass', status)
        self.assertFalse(overridden)

    async def test_release_written_before_this_feature_reads_unknown(
        self,
    ) -> None:
        db = mock.AsyncMock()
        db.execute = mock.AsyncMock(
            return_value=[{'ci_status': None, 'overridden_by': None}]
        )
        self.assertEqual(
            ('unknown', False),
            await project_deployments._release_ci_override(
                db, project_id='p1', release_id='r1'
            ),
        )

    async def test_missing_release_reads_unknown(self) -> None:
        db = mock.AsyncMock()
        db.execute = mock.AsyncMock(return_value=[])
        self.assertEqual(
            ('unknown', False),
            await project_deployments._release_ci_override(
                db, project_id='p1', release_id='r1'
            ),
        )

    async def test_a_failed_read_does_not_sink_the_audit_row(self) -> None:
        """The audit row matters more than the CI annotation on it."""
        db = mock.AsyncMock()
        db.execute = mock.AsyncMock(side_effect=RuntimeError('AGE is down'))
        self.assertEqual(
            ('unknown', False),
            await project_deployments._release_ci_override(
                db, project_id='p1', release_id='r1'
            ),
        )


class BuildFailureBlockScopeTestCase(unittest.IsolatedAsyncioTestCase):
    """A failed build blocks the version, not the commit."""

    async def test_fail_promote_build_files_a_build_failure_blocker(
        self,
    ) -> None:
        db = mock.AsyncMock()
        created: dict[str, typing.Any] = {}

        async def _execute(
            query: str, params: typing.Any, columns: typing.Any
        ) -> list[dict[str, typing.Any]]:
            del columns
            if 'CREATE (r)-[:BLOCKED_BY]' in query:
                created.update(params)
                return [
                    {
                        'blocker': json.dumps(
                            {'id': 'b1', 'description': params['description']}
                        )
                    }
                ]
            return []

        db.execute = mock.AsyncMock(side_effect=_execute)
        await project_deployments.fail_promote_build(
            db,
            org_slug='octo',
            project_id='p1',
            tag='0.1.5',
            reason='Release build reported failure',
            requested_by='daves@aweber.com',
        )
        self.assertEqual('build-failure', created['type'])
        # Scoped to the version: the fix is a bumped tag off the same
        # tree, which a commit-wide blocker would refuse.
        self.assertEqual('tag', created['scope'])
        self.assertEqual('0.1.5', created['tag'])
        self.assertEqual('daves@aweber.com', created['created_by'])
        self.assertIn('failure', created['description'])

    async def test_missing_release_node_is_survivable(self) -> None:
        db = mock.AsyncMock()
        db.execute = mock.AsyncMock(return_value=[])
        # Deleted mid-build: warn, don't raise into the watcher.
        await project_deployments.fail_promote_build(
            db, org_slug='octo', project_id='p1', tag='0.1.5', reason='boom'
        )


class ResolveDriftBlockerTestCase(unittest.IsolatedAsyncioTestCase):
    """A CI drift note never blocks a release; it clears an old block."""

    def setUp(self) -> None:
        self.db = mock.AsyncMock(spec=graph.Graph)
        self.list_blockers = self._patch('_list_blockers')
        self.resolve = self._patch('_resolve_open_blockers')
        self.create = self._patch('_create_blocker')

    def _patch(self, name: str) -> mock.AsyncMock:
        patcher = mock.patch.object(
            project_deployments, name, new_callable=mock.AsyncMock
        )
        self.addCleanup(patcher.stop)
        return patcher.start()

    async def _resolve(self) -> None:
        await project_deployments.resolve_drift_blocker(
            self.db,
            org_slug='octo',
            project_id='p1',
            tag='4.1.0',
            requested_by='drift-sync',
        )

    async def test_never_files_a_blocker(self) -> None:
        self.list_blockers.return_value = []
        await self._resolve()
        self.create.assert_not_awaited()
        self.resolve.assert_not_awaited()

    async def test_resolves_a_blocker_an_earlier_note_filed(self) -> None:
        self.list_blockers.return_value = [
            mock.Mock(id='b1'),
            mock.Mock(id='b2'),
        ]
        await self._resolve()
        self.create.assert_not_awaited()
        lookup = self.list_blockers.await_args.kwargs
        self.assertEqual('open', lookup['status'])
        # Only the note's own blocker: a person's ``drift`` blocker has
        # no external reference and stays open.
        self.assertEqual(
            project_deployments.DRIFT_BLOCKER_REF, lookup['external_ref']
        )
        self.assertEqual(
            ['b1', 'b2'],
            [
                call.kwargs['blocker_id']
                for call in self.resolve.await_args_list
            ],
        )
        for call in self.resolve.await_args_list:
            self.assertEqual('4.1.0', call.kwargs['tag'])
            self.assertEqual('drift-sync', call.kwargs['resolved_by'])
            self.assertEqual(
                'CI drift notes no longer block releases',
                call.kwargs['note'],
            )


class ReleaseIdentityTestCase(unittest.IsolatedAsyncioTestCase):
    """A tagged release is looked up by tag, not by commit.

    The release workflow bumps the version and tags the bump commit, so
    the SHA every later correlation carries is not the one Imbi promoted.
    Keying the lookup on the commit is what made those correlations miss
    and create duplicate ``Release`` nodes.
    """

    async def test_release_id_for_matches_on_the_tag(self) -> None:
        db = mock.AsyncMock()
        db.execute = mock.AsyncMock(return_value=[{'rid': 'rel-1'}])
        found = await project_deployments._release_id_for(
            db, project_id='p1', committish='27f2f81', tag='2.45.3'
        )
        self.assertEqual('rel-1', found)
        query, params, _ = db.execute.await_args.args
        self.assertIn('r.tag = {tag}', query)
        self.assertEqual('2.45.3', params['tag'])

    async def test_upsert_merges_the_tagged_node(self) -> None:
        """One statement, keyed on the tag -- not check-then-create."""
        db = support.lock_on_execute(mock.AsyncMock())
        db.execute = mock.AsyncMock(return_value=[{'rid': 'rel-1'}])
        with mock.patch(
            f'{_MODULE}.graph.parse_agtype', side_effect=lambda x: x
        ):
            rid = await project_deployments._upsert_release_node(
                db,
                project_id='p1',
                tag='2.45.3',
                committish='27F2F81ABCDEF',
                title='2.45.3',
                notes_markdown='notes',
                release_url=None,
                created_by='a@b.c',
            )
        self.assertEqual('rel-1', rid)
        # Same lock as ``releases.create_release``, so the two writers
        # serialize against each other.
        self.assertEqual(
            releases.release_lock_key('p1'), db.locked.await_args.args[0]
        )
        db.execute.assert_awaited_once()
        query, params, _ = db.execute.await_args.args
        self.assertIn(
            'MERGE (p)-[:HAS_RELEASE]->(r:Release {{tag: {tag}}})', query
        )
        # The committish is an attribute now: written on create, never
        # rewritten over an existing node.
        self.assertIn('r.committish = COALESCE(r.committish', query)
        self.assertEqual('27f2f81', params['committish'])

    async def test_upsert_falls_back_to_the_committish_when_untagged(
        self,
    ) -> None:
        db = support.lock_on_execute(mock.AsyncMock())
        db.execute = mock.AsyncMock(return_value=[{'rid': 'rel-2'}])
        with mock.patch(
            f'{_MODULE}.graph.parse_agtype', side_effect=lambda x: x
        ):
            await project_deployments._upsert_release_node(
                db,
                project_id='p1',
                tag=None,
                committish='deadbee',
                title='deadbee',
                notes_markdown='',
                release_url=None,
                created_by='a@b.c',
            )
        query = db.execute.await_args.args[0]
        self.assertIn('r:Release {{committish: {committish}}}', query)
        self.assertNotIn('r.tag', query)

    async def _upsert_schedules(self, rid: str | None) -> mock.MagicMock:
        db = support.lock_on_execute(mock.AsyncMock())
        db.execute = mock.AsyncMock(return_value=[{'rid': rid}])
        with (
            mock.patch(
                f'{_MODULE}.graph.parse_agtype', side_effect=lambda x: x
            ),
            mock.patch(f'{_MODULE}.nanoid.generate', return_value='new-id'),
            mock.patch(
                f'{_MODULE}.release_dispatch.schedule_release_created'
            ) as schedule,
        ):
            await project_deployments._upsert_release_node(
                db,
                project_id='p1',
                tag='2.45.3',
                committish='27f2f81',
                title='2.45.3',
                notes_markdown='',
                release_url=None,
                created_by='a@b.c',
            )
        return schedule

    async def test_upsert_dispatches_a_created_release(self) -> None:
        schedule = await self._upsert_schedules('new-id')
        release = schedule.call_args.args[2]
        self.assertEqual(('new-id', '2.45.3'), (release.id, release.tag))

    async def test_upsert_does_not_dispatch_an_existing_release(
        self,
    ) -> None:
        schedule = await self._upsert_schedules('rel-1')
        schedule.assert_not_called()


#: The full sha that the promoted short sha ``3c1ea7b`` resolves to.
_APPROVED_SHA = '3c1ea7b' + 'f' * 33
#: The version-bump commit that the build tagged.
_TAGGED_SHA = '27f2f81abcdef'


class PromotedCommittishHealingTestCase(unittest.IsolatedAsyncioTestCase):
    """The Release adopts the commit its tag actually points at.

    ``release-tag.yaml`` bumps the version and tags the bump commit, so
    the tag routinely resolves to a different SHA than the one promoted.
    Imbi used to log that and keep the stale value, which guaranteed the
    deployment webhook -- which carries the post-bump SHA -- would miss.
    """

    def setUp(self) -> None:
        self.tagged = mock.Mock(sha=_TAGGED_SHA)
        # The real release-period gate runs; no period is active unless
        # a test sets ``self.periods``.
        self.periods: list[mock.Mock] = []
        self.approved: list[mock.Mock] = []
        # The tag names the bump commit; the short sha the approved one.
        self.resolve_sha = mock.AsyncMock(
            side_effect=lambda _project, ref: {
                '2.45.3': _TAGGED_SHA,
                '3c1ea7b': _APPROVED_SHA,
            }.get(ref, ref)
        )
        for target, replacement in (
            ('_resolve_and_context', mock.AsyncMock()),
            (
                '_handler',
                mock.Mock(
                    return_value=mock.Mock(
                        resolve_committish=mock.AsyncMock(
                            return_value=self.tagged
                        )
                    )
                ),
            ),
            ('_resolve_credentials', mock.Mock(return_value={})),
            ('_get_release', mock.AsyncMock(return_value=None)),
            ('persist_link_writeback', mock.AsyncMock()),
            ('_sync_promoted_tag', mock.AsyncMock()),
            ('_record_deployment_audit', mock.AsyncMock()),
            (
                '_release_ci_override',
                mock.AsyncMock(return_value=(None, False)),
            ),
            (
                'append_deployment_event',
                mock.AsyncMock(return_value=(mock.Mock(), 'appended')),
            ),
            (
                'release_periods.load',
                mock.AsyncMock(
                    return_value=mock.Mock(
                        org_id='o1', active=lambda _env: self.periods
                    )
                ),
            ),
            (
                'release_periods.approvals',
                mock.AsyncMock(return_value=self.approved),
            ),
            ('release_periods.resolve_sha', self.resolve_sha),
            (
                'stage_approvals.assert_approved',
                mock.AsyncMock(return_value=None),
            ),
        ):
            patcher = mock.patch(f'{_MODULE}.{target}', replacement)
            self.addCleanup(patcher.stop)
            patcher.start()
        project_deployments._resolve_and_context.return_value = (
            mock.Mock(plugin_slug='github'),
            mock.Mock(environment_config=None),
            {},
        )

    def _start_period(self) -> None:
        period = mock.Mock(slug='freeze', end_date=datetime.date(2026, 12, 31))
        period.name = 'Freeze'
        self.periods.append(period)

    async def _complete(self, db: mock.AsyncMock) -> None:
        await project_deployments.complete_promote_build(
            db,
            org_slug='octo',
            project_id='p1',
            release_id='rel1',
            tag='2.45.3',
            committish='3c1ea7b',
            to_environment='',
            deploy=False,
        )

    async def test_drift_rewrites_the_committish(self) -> None:
        db = mock.AsyncMock()
        db.execute = mock.AsyncMock(return_value=[])
        await self._complete(db)
        writes = [
            call.args[1]
            for call in db.execute.await_args_list
            if 'r.committish = {committish}' in call.args[0]
        ]
        self.assertEqual(1, len(writes))
        self.assertEqual('27f2f81', writes[0]['committish'])
        self.assertEqual('rel1', writes[0]['release_id'])

    async def test_build_only_release_announces_the_tagged_commit(
        self,
    ) -> None:
        """The ``release_recorded`` workflow trigger sees the release,
        at the commit that the tag points at."""
        db = mock.AsyncMock()
        db.execute = mock.AsyncMock(return_value=[])
        with mock.patch(
            f'{_MODULE}._announce_release', mock.AsyncMock()
        ) as announce:
            await self._complete(db)
        announce.assert_awaited_once()
        kwargs = announce.await_args.kwargs
        self.assertEqual(
            (kwargs['org_slug'], kwargs['project_id'], kwargs['tag']),
            ('octo', 'p1', '2.45.3'),
        )
        self.assertEqual('27f2f81', kwargs['committish'])

    async def test_build_only_release_gates_the_tagged_commit(
        self,
    ) -> None:
        db = mock.AsyncMock()
        db.execute = mock.AsyncMock(return_value=[])
        refused = fastapi.HTTPException(status_code=409)
        with (
            mock.patch(
                f'{_MODULE}.stage_approvals.assert_approved',
                mock.AsyncMock(side_effect=refused),
            ) as gate,
            mock.patch(
                f'{_MODULE}._announce_release', mock.AsyncMock()
            ) as announce,
            self.assertRaises(fastapi.HTTPException),
        ):
            await self._complete(db)
        announce.assert_not_awaited()
        self.assertEqual(gate.await_args.args[2:], (None, [self.tagged.sha]))
        self.assertEqual(gate.await_args.kwargs['new_tag'], '2.45.3')

    async def test_an_agreeing_tag_writes_nothing(self) -> None:
        self.tagged.sha = '3c1ea7bfedcba'
        db = mock.AsyncMock()
        db.execute = mock.AsyncMock(return_value=[])
        await self._complete(db)
        self.assertFalse(
            [
                call
                for call in db.execute.await_args_list
                if 'r.committish = {committish}' in call.args[0]
            ]
        )

    @staticmethod
    def _db_recording(committish: str) -> mock.AsyncMock:
        """A graph whose ``Release`` node already holds *committish*."""

        async def execute(query: str, *_: typing.Any) -> list[typing.Any]:
            if 'RETURN r.committish AS committish' in query:
                # A scalar agtype column arrives as JSON text, quotes and
                # all, exactly as the real graph hands it back.
                return [{'committish': json.dumps(committish)}]
            return []

        db = mock.AsyncMock()
        db.execute = mock.AsyncMock(side_effect=execute)
        return db

    def _committish_writes(self, db: mock.AsyncMock) -> list[typing.Any]:
        return [
            call.args[1]
            for call in db.execute.await_args_list
            if 'r.committish = {committish}' in call.args[0]
        ]

    async def test_heals_the_node_a_failed_first_promote_left(self) -> None:
        """The tag agrees with this promote but not with the node.

        First promote of the tag built from one commit and failed before
        tagging; after an unblock the tag was re-promoted from another
        commit, which the build then tagged.  The re-promote inherits the
        first promote's node -- the upsert never overwrites a committish
        -- so the stale commit is on the node while the promote's own
        committish already matches the tag.  Comparing to the promote
        saw no drift and left the node pointing at a commit that never
        shipped.
        """
        self.tagged.sha = '3c1ea7bfedcba'
        db = self._db_recording('28ae5f2')
        await self._complete(db)
        writes = self._committish_writes(db)
        self.assertEqual(1, len(writes))
        self.assertEqual('3c1ea7b', writes[0]['committish'])
        self.assertEqual('rel1', writes[0]['release_id'])

    async def test_a_node_already_healed_writes_nothing(self) -> None:
        """A reclaimed job re-runs completion; the node already agrees."""
        db = self._db_recording('27f2f81')
        await self._complete(db)
        self.assertFalse(self._committish_writes(db))

    async def test_an_already_healed_node_ships_the_tagged_commit(
        self,
    ) -> None:
        """The node agrees with the tag; this promote does not.

        A re-promote of a tag whose node was already healed -- by a
        reclaimed job or by the commit-sync reconcile -- finds nothing
        to rewrite, but the promote's own committish still names the
        commit it was asked to ship.  The deployment audit has to carry
        the commit the tag deployed, not that one.
        """
        db = self._db_recording('27f2f81')
        audit = mock.AsyncMock()
        handler = project_deployments._handler.return_value
        handler.trigger_deployment = mock.AsyncMock(
            return_value=DeploymentRun(run_id='run-1', status='queued')
        )
        with (
            mock.patch(f'{_MODULE}._record_deployment_audit', audit),
            mock.patch(
                f'{_MODULE}._release_ci_override',
                mock.AsyncMock(return_value=(None, False)),
            ),
            mock.patch(
                f'{_MODULE}.append_deployment_event',
                mock.AsyncMock(return_value=(mock.Mock(), 'appended')),
            ),
        ):
            await project_deployments.complete_promote_build(
                db,
                org_slug='octo',
                project_id='p1',
                release_id='rel1',
                tag='2.45.3',
                committish='3c1ea7b',
                to_environment='production',
            )
        self.assertFalse(self._committish_writes(db))
        audit.assert_awaited_once()
        self.assertEqual('27f2f81', audit.await_args.kwargs['committish'])

    async def _promote_to_production(self, approved_sha: str = '') -> None:
        """Finish a promote of 3c1ea7b whose build tagged 27f2f81."""
        self.trigger = mock.AsyncMock(
            return_value=DeploymentRun(run_id='run-1', status='queued')
        )
        handler = project_deployments._handler.return_value
        handler.trigger_deployment = self.trigger
        await project_deployments.complete_promote_build(
            self._db_recording('27f2f81'),
            org_slug='octo',
            project_id='p1',
            release_id='rel1',
            tag='2.45.3',
            committish='3c1ea7b',
            approved_sha=approved_sha,
            to_environment='production',
        )

    def _assert_shipped_the_tag(self) -> None:
        """The tag deploys, not the commit the gate approved."""
        self.trigger.assert_awaited_once()
        self.assertEqual(
            '2.45.3', self.trigger.await_args.kwargs['ref_or_sha']
        )

    def _approve(
        self, sha: str = _APPROVED_SHA, tag: str | None = None
    ) -> None:
        self._start_period()
        self.approved.append(
            mock.Mock(environment='production', committish=sha, tag=tag)
        )
        self._compare()

    def _compare(self, ahead: int = 1, behind: int = 0) -> mock.AsyncMock:
        """The SCM compare of the approved commit to the tagged one."""
        compare = mock.AsyncMock(
            return_value=CompareResult(
                base_sha=_APPROVED_SHA,
                head_sha=_TAGGED_SHA,
                ahead=ahead,
                behind=behind,
            )
        )
        project_deployments._handler.return_value.compare = compare
        return compare

    async def test_a_period_started_after_the_request_refuses(self) -> None:
        """#1119: the gate runs again at dispatch, not only at request."""
        self._start_period()
        with self.assertRaises(fastapi.HTTPException) as refused:
            await self._promote_to_production(_APPROVED_SHA)
        self.assertEqual(409, refused.exception.status_code)
        self.trigger.assert_not_awaited()

    async def test_an_approved_release_ships_its_tag(self) -> None:
        """#1292: the approval names the commit and the Release tag."""
        self._approve(tag='2.45.3')
        await self._promote_to_production(_APPROVED_SHA)
        self._assert_shipped_the_tag()
        # The approved full sha is gated, not the bump commit 27f2f81.
        self.resolve_sha.assert_awaited_once_with('p1', _APPROVED_SHA)
        project_deployments._handler.return_value.compare.assert_awaited_once_with(
            mock.ANY, {}, base=_APPROVED_SHA, head=_TAGGED_SHA
        )

    async def _assert_refused(self) -> None:
        with self.assertRaises(fastapi.HTTPException) as refused:
            await self._promote_to_production(_APPROVED_SHA)
        self.assertEqual(409, refused.exception.status_code)
        self.trigger.assert_not_awaited()
        self.assertIn(
            mock.call('p1', _TAGGED_SHA),
            self.resolve_sha.await_args_list,
        )

    async def test_an_approval_of_the_commit_only_is_refused(self) -> None:
        """#1134: an approval without a tag does not cover the bump."""
        self._approve()
        await self._assert_refused()

    async def test_an_approval_of_another_release_is_refused(self) -> None:
        self._approve(tag='2.45.4')
        await self._assert_refused()

    async def test_a_tag_with_more_than_one_new_commit_is_refused(
        self,
    ) -> None:
        """A tag approval does not ship unapproved commits under the tag."""
        for ahead, behind in ((2, 0), (0, 1), (1, 1), (0, 0)):
            with self.subTest(ahead=ahead, behind=behind):
                self.approved.clear()
                self.resolve_sha.reset_mock()
                self._approve(tag='2.45.3')
                self._compare(ahead=ahead, behind=behind)
                await self._assert_refused()

    async def test_a_failed_compare_is_refused(self) -> None:
        self._approve(tag='2.45.3')
        handler = project_deployments._handler.return_value
        handler.compare = mock.AsyncMock(side_effect=httpx.ConnectError('x'))
        await self._assert_refused()

    async def test_a_failed_compare_still_ships_an_approved_tagged_commit(
        self,
    ) -> None:
        """A failed compare falls back to the exact-commit approval."""
        self._approve(tag='2.45.3')
        self.approved.append(
            mock.Mock(
                environment='production', committish=_TAGGED_SHA, tag=None
            )
        )
        handler = project_deployments._handler.return_value
        handler.compare = mock.AsyncMock(side_effect=httpx.ConnectError('x'))
        await self._promote_to_production(_APPROVED_SHA)
        self._assert_shipped_the_tag()

    async def test_a_revoke_during_the_compare_is_refused(self) -> None:
        """The gate reads approvals again after the compare."""
        self._approve(tag='2.45.3')
        compare = self._compare()
        result = compare.return_value

        async def revoke(*_args: object, **_kwargs: object) -> CompareResult:
            self.approved.clear()
            return result

        compare.side_effect = revoke
        await self._assert_refused()

    async def test_an_approved_tagged_commit_ships(self) -> None:
        """An approval of the tagged sha is enough."""
        self._approve(_TAGGED_SHA)
        await self._promote_to_production(_APPROVED_SHA)
        self._assert_shipped_the_tag()

    async def test_a_job_without_approved_sha_gates_the_short_sha(
        self,
    ) -> None:
        """A job queued before ``approved_sha`` existed still ships."""
        self._approve(tag='2.45.3')
        await self._promote_to_production()
        self._assert_shipped_the_tag()
        self.resolve_sha.assert_awaited_once_with('p1', '3c1ea7b')

    async def test_an_unresolved_tag_is_refused_during_a_period(
        self,
    ) -> None:
        """Approved, but the tag names no known commit: fail closed."""
        self._approve()
        handler = project_deployments._handler.return_value
        handler.resolve_committish.return_value = None
        with self.assertRaises(fastapi.HTTPException) as refused:
            await self._promote_to_production(_APPROVED_SHA)
        self.assertEqual(409, refused.exception.status_code)
        self.trigger.assert_not_awaited()

    async def test_a_tag_moved_after_the_gate_is_not_deployed(
        self,
    ) -> None:
        """#1321: the dispatch sends the tag, so it must still name the
        commit that the gate checked."""
        self._approve(tag='2.45.3')
        handler = project_deployments._handler.return_value
        handler.resolve_committish.side_effect = [
            self.tagged,
            mock.Mock(sha='badc0ffee'),
        ]
        with self.assertRaisesRegex(fastapi.HTTPException, 'moved'):
            await self._promote_to_production(_APPROVED_SHA)
        self.trigger.assert_not_awaited()

    async def test_a_failed_tag_recheck_is_not_deployed(self) -> None:
        """#1321: a failed resolve before the dispatch fails closed."""
        handler = project_deployments._handler.return_value
        handler.resolve_committish.side_effect = [
            self.tagged,
            httpx.ConnectError('x'),
        ]
        with self.assertRaises(httpx.ConnectError):
            await self._promote_to_production(_APPROVED_SHA)
        self.trigger.assert_not_awaited()

    async def test_an_unresolved_tag_ships_outside_a_period(self) -> None:
        handler = project_deployments._handler.return_value
        handler.resolve_committish.return_value = None
        await self._promote_to_production(_APPROVED_SHA)
        self._assert_shipped_the_tag()


class UnattachedDeploymentTestCase(unittest.IsolatedAsyncioTestCase):
    """Recording a deployment whose release is not known yet."""

    @staticmethod
    def _body(**overrides: typing.Any) -> typing.Any:
        fields: dict[str, typing.Any] = {
            'status': 'in_progress',
            'external_run_id': 'run-7',
            'tag': '1.2.3',
            'committish': 'abc1234',
        }
        fields.update(overrides)
        return project_deployments.UnattachedDeploymentBody(**fields)

    async def _record(
        self,
        release_id: str | None,
        result: typing.Any,
        *,
        committish: str | None = 'abc1234',
        principal: str = 'gateway',
    ) -> typing.Any:
        db = mock.AsyncMock()
        with (
            mock.patch(
                f'{_MODULE}._release_id_for',
                mock.AsyncMock(return_value=release_id),
            ) as lookup,
            mock.patch(
                'imbi.common.deployments.upsert_deployment',
                mock.AsyncMock(return_value=result),
            ) as upsert,
        ):
            response = await project_deployments.record_unattached_deployment(
                'octo',
                'p1',
                'production',
                self._body(committish=committish),
                db,
                None,
                mock.Mock(principal_name=principal),
            )
        self.upsert = upsert
        self.lookup = lookup
        return response

    async def test_records_without_a_release(self) -> None:
        response = await self._record(
            None, common_deployments.UpsertResult('dep-1', 'created')
        )
        self.assertEqual('dep-1', response.deployment_id)
        self.assertIsNone(response.release_id)
        kwargs = self.upsert.await_args.kwargs
        self.assertIsNone(kwargs['release_id'])
        # The hints the caller could not resolve ride along so the
        # sweeper can attach the Release later.
        self.assertEqual('1.2.3', kwargs['release_tag'])
        self.assertEqual('abc1234', kwargs['release_committish'])
        self.assertEqual('gateway', kwargs['source'])
        # The deployment_recorded workflow trigger sees the report.
        self.assertTrue(kwargs['announce'])

    async def test_deployment_sync_report_is_not_announced(self) -> None:
        await self._record(
            None,
            common_deployments.UpsertResult('dep-1', 'created'),
            principal='deployment-sync',
        )
        self.assertFalse(self.upsert.await_args.kwargs['announce'])

    async def test_attaches_a_release_that_does_resolve(self) -> None:
        response = await self._record(
            'rel-9', common_deployments.UpsertResult('dep-1', 'created')
        )
        self.assertEqual('rel-9', response.release_id)
        self.assertEqual('rel-9', self.upsert.await_args.kwargs['release_id'])

    async def test_full_sha_is_normalized_before_lookup(self) -> None:
        """Releases store the short form; a full SHA would never match."""
        await self._record(
            None,
            common_deployments.UpsertResult('dep-1', 'created'),
            committish='abc1234def5678',
        )
        self.assertEqual(
            'abc1234', self.lookup.await_args.kwargs['committish']
        )
        self.assertEqual(
            'abc1234', self.upsert.await_args.kwargs['release_committish']
        )

    async def test_unknown_environment_is_a_404(self) -> None:
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await self._record(None, None)
        self.assertEqual(404, ctx.exception.status_code)


class UnattachedDeploymentRouteTestCase(ProjectDeploymentsTestCase):
    """The route contract the gateway depends on, exercised by URL.

    The gateway builds this URL by hand, so the path, the 201, the
    ``extra='forbid'`` body, and the write permission are all part of
    the contract rather than implementation detail.
    """

    _URL = (
        '/organizations/myorg/projects/proj1/deployments'
        '/environments/production/deployments'
    )

    def setUp(self) -> None:
        super().setUp()
        self.test_app.dependency_overrides[scoring._inject_optional_client] = (
            lambda: None
        )

    def _post(self, body: dict[str, typing.Any]) -> typing.Any:
        with (
            mock.patch(
                f'{_MODULE}._release_id_for',
                mock.AsyncMock(return_value=None),
            ),
            mock.patch(
                'imbi.common.deployments.upsert_deployment',
                mock.AsyncMock(
                    return_value=common_deployments.UpsertResult(
                        'dep-1', 'created'
                    )
                ),
            ),
        ):
            with testclient.TestClient(self.test_app) as client:
                return client.post(self._URL, json=body)

    def test_records_with_a_201(self) -> None:
        response = self._post({'status': 'in_progress'})
        self.assertEqual(response.status_code, 201, response.text)
        data = response.json()
        self.assertEqual('dep-1', data['deployment_id'])
        self.assertIsNone(data['release_id'])

    def test_unknown_key_is_a_422(self) -> None:
        response = self._post({'status': 'in_progress', 'surprise': 'x'})
        self.assertEqual(response.status_code, 422, response.text)

    def test_requires_write_permission(self) -> None:
        non_admin = models.User(
            email='dev@example.com',
            display_name='Dev',
            is_active=True,
            is_admin=False,
            password_hash=password.hash_password('testpassword123'),
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.auth_context = permissions.AuthContext(
            user=non_admin,
            session_id='test-session',
            auth_method='jwt',
            permissions={'project:deployment:read'},
        )

        async def _ctx() -> permissions.AuthContext:
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = _ctx
        response = self._post({'status': 'in_progress'})
        self.assertEqual(response.status_code, 403, response.text)


class DeploymentFieldsRouteTestCase(ProjectDeploymentsTestCase):
    """An agent records facts on a deployment through its blueprints."""

    _URL = (
        '/organizations/myorg/projects/proj1/deployments'
        '/environments/production/deployments/dep-1'
    )

    def setUp(self) -> None:
        super().setUp()
        from imbi.common import models as common_models

        self.blueprint = common_models.Blueprint.model_validate(
            {
                'name': 'Monitoring',
                'type': 'Deployment',
                'json_schema': {
                    'type': 'object',
                    'properties': {
                        'monitoring': {
                            'type': 'object',
                            'additionalProperties': {
                                'type': 'object',
                                'properties': {
                                    'error_count': {'type': 'integer'},
                                },
                                'additionalProperties': False,
                            },
                        },
                        'verdict': {
                            'type': 'string',
                            'enum': ['healthy', 'rollback'],
                            'default': 'healthy',
                        },
                    },
                },
            }
        )
        self.stored: dict[str, typing.Any] = {
            'monitoring': {'t1': {'error_count': 1}},
        }
        self.matches = [self.blueprint]
        self.written: list[dict[str, typing.Any]] = []
        self.context: list[typing.Any] = []

        async def update_fields(
            db: typing.Any, deployment_id: str, update: typing.Any
        ) -> dict[str, typing.Any]:
            fields = update(dict(self.stored))
            self.written.append(fields)
            return fields

        async def get_fields(
            db: typing.Any, **kwargs: typing.Any
        ) -> typing.Any:
            if kwargs['deployment_id'] != 'dep-1':
                return None
            return common_deployments.DeploymentFields(
                'success', dict(self.stored), ['apis']
            )

        async def matching(
            db: typing.Any, type_name: str, context: typing.Any
        ) -> typing.Any:
            self.context.append((type_name, context))
            return self.matches

        for target, new in (
            ('imbi.common.deployments.get_fields', get_fields),
            ('imbi.common.deployments.update_fields', update_fields),
            ('imbi.common.blueprints.matching_blueprints', matching),
        ):
            patcher = mock.patch(target, new)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_get_applies_defaults(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            self.context.clear()
            response = client.get(self._URL)
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(
            {'monitoring': {'t1': {'error_count': 1}}, 'verdict': 'healthy'},
            data['fields'],
        )
        self.assertEqual('success', data['status'])
        self.assertIn('monitoring', data['schemas'][0]['properties'])
        self.assertEqual(
            [
                (
                    'Deployment',
                    {'project_type': ['apis'], 'environment': 'production'},
                )
            ],
            self.context,
        )

    def test_get_unknown_deployment_is_404(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            response = client.get(self._URL.replace('dep-1', 'dep-2'))
        self.assertEqual(response.status_code, 404, response.text)

    def test_patch_merges_a_new_snapshot(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            response = client.patch(
                self._URL, json={'monitoring': {'t2': {'error_count': 7}}}
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            [
                {
                    'monitoring': {
                        't1': {'error_count': 1},
                        't2': {'error_count': 7},
                    }
                }
            ],
            self.written,
        )

    def test_patch_never_stores_a_default(self) -> None:
        props = self.blueprint.json_schema.properties or {}
        props['monitoring'].default = {'t0': {'error_count': 0}}
        self.stored = {}
        with testclient.TestClient(self.test_app) as client:
            response = client.patch(
                self._URL, json={'monitoring': {'t2': {'error_count': 7}}}
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            [{'monitoring': {'t2': {'error_count': 7}}}], self.written
        )

    def test_patch_null_removes_a_key(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            response = client.patch(
                self._URL, json={'monitoring': {'t1': None}, 'verdict': None}
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([{'monitoring': {}}], self.written)
        # verdict is removed, so it shows its default.
        self.assertEqual(
            {'monitoring': {}, 'verdict': 'healthy'},
            response.json()['fields'],
        )

    def test_patch_bad_nested_value_is_422(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            response = client.patch(
                self._URL, json={'monitoring': {'t2': {'cpu': 'high'}}}
            )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            'custom_fields_invalid', response.json()['detail']['error']
        )
        self.assertEqual([], self.written)

    def test_patch_undeclared_property_is_422(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            response = client.patch(self._URL, json={'surprise': 1})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual([], self.written)

    def test_patch_without_a_blueprint_is_422(self) -> None:
        self.matches = []
        with testclient.TestClient(self.test_app) as client:
            response = client.patch(self._URL, json={'verdict': 'healthy'})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual([], self.written)


class PromoteReclaimGuardTestCase(unittest.IsolatedAsyncioTestCase):
    """A reclaimed promote job must not dispatch a second deployment.

    The Valkey-stream job re-runs ``complete_promote_build`` from the
    top when a worker dies mid-watch. Without a guard that means a
    second GitHub Deployment, with the first orphaned in the stuck
    backlog -- the hazard ``release_promote.queue`` names.
    """

    def setUp(self) -> None:
        self.trigger = mock.AsyncMock(
            return_value=DeploymentRun(run_id='new-run', status='queued')
        )
        for target, replacement in (
            ('_resolve_and_context', mock.AsyncMock()),
            (
                '_handler',
                mock.Mock(
                    return_value=mock.Mock(
                        resolve_committish=mock.AsyncMock(return_value=None),
                        trigger_deployment=self.trigger,
                    )
                ),
            ),
            ('_resolve_credentials', mock.Mock(return_value={})),
            ('_get_release', mock.AsyncMock(return_value=None)),
            ('persist_link_writeback', mock.AsyncMock()),
            ('_sync_promoted_tag', mock.AsyncMock()),
            ('_set_release_artifact_run', mock.AsyncMock()),
            ('_record_deployment_audit', mock.AsyncMock()),
            (
                '_release_ci_override',
                mock.AsyncMock(return_value=(None, False)),
            ),
            (
                'append_deployment_event',
                mock.AsyncMock(return_value=(mock.Mock(), 'appended')),
            ),
            (
                'stage_approvals.assert_approved',
                mock.AsyncMock(return_value=None),
            ),
            ('release_periods.assert_not_in_release_period', mock.AsyncMock()),
            (
                'release_periods.load',
                mock.AsyncMock(
                    return_value=mock.Mock(active=mock.Mock(return_value=[]))
                ),
            ),
        ):
            patcher = mock.patch(f'{_MODULE}.{target}', replacement)
            self.addCleanup(patcher.stop)
            patcher.start()
        project_deployments._resolve_and_context.return_value = (
            mock.Mock(plugin_slug='github'),
            mock.Mock(environment_config=None),
            {},
        )

    @staticmethod
    def _db(in_flight: list[dict[str, typing.Any]]) -> mock.AsyncMock:
        async def _execute(
            query: str, params: typing.Any = None, columns: typing.Any = None
        ) -> list[dict[str, typing.Any]]:
            del params, columns
            if 'HAS_DEPLOYMENT' in query:
                return in_flight
            return []

        db = mock.AsyncMock()
        db.execute = mock.AsyncMock(side_effect=_execute)
        return db

    async def _complete(self, db: mock.AsyncMock) -> typing.Any:
        return await project_deployments.complete_promote_build(
            db,
            org_slug='octo',
            project_id='p1',
            release_id='rel1',
            tag='2.45.3',
            committish='3c1ea7b',
            to_environment='production',
            run_id='build-1',
        )

    async def test_reuses_the_deployment_a_prior_delivery_started(
        self,
    ) -> None:
        db = self._db(
            [
                {
                    'run_id': 'run-99',
                    'run_url': 'https://gh/deployments/99',
                    'status': 'in_progress',
                }
            ]
        )
        with mock.patch(
            f'{_MODULE}.graph.parse_agtype', side_effect=lambda x: x
        ):
            run = await self._complete(db)
        self.trigger.assert_not_awaited()
        assert run is not None
        self.assertEqual('run-99', run.run_id)
        self.assertEqual('in_progress', run.status)
        # Nothing new to record: the earlier delivery already did.
        project_deployments.append_deployment_event.assert_not_awaited()

    async def test_dispatches_when_nothing_is_in_flight(self) -> None:
        db = self._db([])
        with mock.patch(
            f'{_MODULE}.graph.parse_agtype', side_effect=lambda x: x
        ):
            run = await self._complete(db)
        self.trigger.assert_awaited_once()
        assert run is not None
        self.assertEqual('new-run', run.run_id)
        project_deployments.append_deployment_event.assert_awaited_once()

    async def test_a_failed_organization_lookup_stops_before_dispatch(
        self,
    ) -> None:
        """The audit row needs the organization. A lookup that fails
        after the dispatch would leave a running deploy with no row."""
        db = self._db([])
        with (
            mock.patch(
                f'{_MODULE}.graph.parse_agtype', side_effect=lambda x: x
            ),
            mock.patch(
                f'{_MODULE}.lookup_project_organization_id',
                mock.AsyncMock(side_effect=RuntimeError('graph down')),
            ),
            self.assertRaises(RuntimeError),
        ):
            await self._complete(db)
        self.trigger.assert_not_awaited()

    async def test_a_failed_event_write_still_attributes_the_deploy(
        self,
    ) -> None:
        """A graph failure after dispatch must not abandon the promote.

        The deployment runs regardless, so raising here left only the
        webhook's anonymous event behind: no audit row and no watcher
        close, the two writes that carry ``requested_by``.
        """
        project_deployments.append_deployment_event.side_effect = (
            psycopg.errors.UndefinedTable(
                'relation "imbi.r(\x12" does not exist'
            )
        )
        db = self._db([])
        with (
            mock.patch(
                f'{_MODULE}.graph.parse_agtype', side_effect=lambda x: x
            ),
            self.assertLogs(project_deployments.LOGGER, level='ERROR'),
        ):
            run = await project_deployments.complete_promote_build(
                db,
                org_slug='octo',
                project_id='p1',
                release_id='rel1',
                tag='2.45.3',
                committish='3c1ea7b',
                to_environment='production',
                requested_by='someone@example.com',
                run_id='build-1',
            )
        assert run is not None
        self.assertEqual('new-run', run.run_id)
        audit = project_deployments._record_deployment_audit
        audit.assert_awaited_once()
        self.assertEqual(
            'someone@example.com', audit.await_args.kwargs['recorded_by']
        )


class PromotedTagSyncTestCase(unittest.IsolatedAsyncioTestCase):
    """The tag a release build created is fed to ClickHouse.

    An API-created tag fires no ``push`` event, so nothing else records
    it.  The completion path syncs that one tag and only falls back to the
    queued full backfill when the bounded call cannot run.
    """

    def setUp(self) -> None:
        for target, replacement in (
            ('_resolve_and_context', mock.AsyncMock()),
            (
                '_handler',
                mock.Mock(
                    return_value=mock.Mock(
                        resolve_committish=mock.AsyncMock(return_value=None)
                    )
                ),
            ),
            ('_resolve_credentials', mock.Mock(return_value={})),
            ('_get_release', mock.AsyncMock(return_value=None)),
            ('persist_link_writeback', mock.AsyncMock()),
        ):
            patcher = mock.patch(f'{_MODULE}.{target}', replacement)
            self.addCleanup(patcher.stop)
            patcher.start()
        project_deployments._resolve_and_context.return_value = (
            mock.Mock(plugin_slug='github'),
            mock.Mock(environment_config=None),
            {},
        )
        self.sync_tag = self._patch(
            'commit_sync_service.run_tag_sync', return_value=1
        )
        self.enqueue = self._patch(
            'commit_sync_queue.enqueue_commit_sync', return_value=True
        )
        self._patch('stage_approvals.assert_approved', return_value=None)

    def _patch(self, target: str, **kwargs: typing.Any) -> mock.AsyncMock:
        patcher = mock.patch(f'{_MODULE}.{target}', mock.AsyncMock(**kwargs))
        self.addCleanup(patcher.stop)
        return patcher.start()

    async def _complete(self) -> None:
        await project_deployments.complete_promote_build(
            mock.AsyncMock(),
            org_slug='octo',
            project_id='p1',
            release_id='rel1',
            tag='0.1.5',
            committish='e6a13a0',
            to_environment='',
            deploy=False,
        )

    async def test_records_the_one_tag_without_a_backfill(self) -> None:
        await self._complete()
        self.sync_tag.assert_awaited_once_with(mock.ANY, 'octo', 'p1', '0.1.5')
        self.enqueue.assert_not_awaited()

    async def test_falls_back_when_the_plugin_lacks_the_bounded_sync(
        self,
    ) -> None:
        self.sync_tag.side_effect = NotImplementedError
        await self._complete()
        self.enqueue.assert_awaited_once()
        self.assertEqual('0.1.5', self.sync_tag.await_args.args[3])

    async def test_falls_back_when_the_bounded_sync_fails(self) -> None:
        self.sync_tag.side_effect = RuntimeError('clickhouse is down')
        await self._complete()
        self.enqueue.assert_awaited_once()

    async def test_a_tag_that_does_not_resolve_is_not_a_fallback(
        self,
    ) -> None:
        """Zero rows means the tag is absent remotely; a backfill can't
        find it either, so re-walking every tag buys nothing."""
        self.sync_tag.return_value = 0
        await self._complete()
        self.enqueue.assert_not_awaited()


class ProjectIsDeployableTestCase(unittest.IsolatedAsyncioTestCase):
    """``deployable`` is per project *type*, and a project can have several.

    The project's own ``delivery_mode`` overrides the type flags.
    """

    @staticmethod
    def _db(
        flags: typing.Any,
        *,
        releasable: typing.Any = None,
        mode: str | None = None,
    ) -> mock.AsyncMock:
        db = mock.AsyncMock()
        db.execute = mock.AsyncMock(
            return_value=[
                {
                    'mode': json.dumps(mode),
                    'flags': json.dumps(flags),
                    'releasable': json.dumps(
                        releasable if releasable is not None else []
                    ),
                }
            ]
        )
        return db

    async def _ask(self, flags: typing.Any) -> bool:
        return await project_deployments._project_is_deployable(
            self._db(flags), 'p1'
        )

    async def test_true_when_any_type_is_deployable(self) -> None:
        self.assertTrue(await self._ask([False, True]))

    async def test_false_when_no_type_is_deployable(self) -> None:
        self.assertFalse(await self._ask([False, False]))

    async def test_false_when_the_project_has_no_type(self) -> None:
        self.assertFalse(await self._ask([]))

    async def test_false_when_the_project_is_missing(self) -> None:
        db = mock.AsyncMock()
        db.execute = mock.AsyncMock(return_value=[])
        self.assertFalse(
            await project_deployments._project_is_deployable(db, 'nope')
        )
        self.assertEqual(
            await project_deployments._project_delivery(db, 'nope'),
            (False, False),
        )

    async def test_releasable_type_resolves_to_releasable(self) -> None:
        self.assertEqual(
            await project_deployments._project_delivery(
                self._db([False], releasable=[True]), 'p1'
            ),
            (False, True),
        )

    async def test_deployable_mode_overrides_releasable_types(self) -> None:
        self.assertTrue(
            await project_deployments._project_is_deployable(
                self._db([False], releasable=[True], mode='deployable'),
                'p1',
            )
        )

    async def test_releasable_mode_overrides_deployable_types(self) -> None:
        self.assertEqual(
            await project_deployments._project_delivery(
                self._db([True], mode='releasable'), 'p1'
            ),
            (False, True),
        )

    async def test_disabled_mode_resolves_to_neither(self) -> None:
        self.assertEqual(
            await project_deployments._project_delivery(
                self._db([True], releasable=[True], mode='disabled'), 'p1'
            ),
            (False, False),
        )


class DeliveryDisabledTestCase(ProjectDeploymentsTestCase):
    """A project whose ``delivery_mode`` is ``disabled`` cannot ship.

    Every Imbi-initiated release / deployment entry point answers 409
    before touching the deployment plugin.
    """

    _BASE = '/organizations/myorg/projects/proj1/deployments'

    def _disable(self) -> None:
        # Not in ``setUp``: this class inherits every test on the base,
        # and those must keep seeing a project that can ship.
        self.mock_db.execute = mock.AsyncMock(
            return_value=[{'mode': json.dumps('disabled')}]
        )

    def _assert_refused(self, response: httpx.Response) -> None:
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('disabled', response.json()['detail'])
        self.mocks['resolve_capability'].assert_not_called()

    def test_deploy_is_refused(self) -> None:
        self._disable()
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                self._BASE,
                json={
                    'action': 'deploy',
                    'environment': 'staging',
                    'committish': 'abc1234',
                },
            )
        self._assert_refused(response)

    def test_promote_is_refused(self) -> None:
        self._disable()
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                self._BASE,
                json={
                    'action': 'promote',
                    'from_environment': 'testing',
                    'to_environment': 'staging',
                    'from_committish': 'abc1234',
                    'tag': '1.0.0',
                },
            )
        self._assert_refused(response)

    def test_cut_release_is_refused(self) -> None:
        self._disable()
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                f'{self._BASE}/releases/cut',
                json={'committish': 'abc1234', 'tag': '1.0.0'},
            )
        self._assert_refused(response)

    def test_resync_is_refused(self) -> None:
        self._disable()
        with testclient.TestClient(self.test_app) as client:
            response = client.post(f'{self._BASE}/resync')
        self._assert_refused(response)

    def test_draft_release_notes_is_refused(self) -> None:
        self._disable()
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                f'{self._BASE}/draft-release-notes',
                json={'base_sha': 'abc1234', 'head_sha': 'def5678'},
            )
        self._assert_refused(response)


def _relocating_resolved() -> ResolvedCapability:
    return _make_resolved(
        _RelocatingDeploymentPlugin, options={'owner': 'octo', 'repo': 'demo'}
    )


class LinkWritebackPersistTestCase(ProjectDeploymentsTestCase):
    """The endpoint persists the stored link when a plugin reports a
    canonical-URL change on ``ctx.link_writeback``.
    """

    def setUp(self) -> None:
        super().setUp()
        self.mocks['resolve_capability'].return_value = _relocating_resolved()
        # update_project_link is async; patch auto-uses AsyncMock.
        self.update_link = self._start(
            mock.patch(_UPDATE_LINK, return_value=True)
        )

    def test_list_commits_persists_link_writeback(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            response = client.get(
                '/organizations/myorg/projects/proj1/deployments/'
                'refs/main/commits'
            )
        self.assertEqual(response.status_code, 200)
        self.update_link.assert_awaited_once()
        args = self.update_link.await_args.args
        # (db, project_id, link_key, new_url)
        self.assertEqual(args[2], 'github-repository')
        self.assertEqual(args[3], 'https://github.com/octo/renamed')

    def test_trigger_deploy_persists_link_writeback(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                '/organizations/myorg/projects/proj1/deployments',
                json={
                    'action': 'deploy',
                    'environment': 'testing',
                    'committish': 'main',
                    'ref_label': 'main',
                },
            )
        self.assertEqual(response.status_code, 202)
        self.update_link.assert_awaited_once()
        self.assertEqual(
            self.update_link.await_args.args[3],
            'https://github.com/octo/renamed',
        )


class PersistLinkWritebackTestCase(unittest.IsolatedAsyncioTestCase):
    """Unit coverage for ``persist_link_writeback``."""

    def _ctx(self, wb: LinkWriteback | None) -> mock.MagicMock:
        ctx = mock.MagicMock()
        ctx.project_id = 'proj1'
        ctx.link_writeback = wb
        return ctx

    async def test_noop_when_no_writeback(self) -> None:
        db = mock.AsyncMock()
        with mock.patch(_UPDATE_LINK) as update_link:
            await persist_link_writeback(db, self._ctx(None))
        update_link.assert_not_called()

    async def test_writes_when_writeback_present(self) -> None:
        db = mock.AsyncMock()
        wb = LinkWriteback(
            link_key='github-repository',
            new_url='https://github.com/octo/renamed',
            old_owner_repo='octo/demo',
            new_owner_repo='octo/renamed',
        )
        with mock.patch(_UPDATE_LINK, return_value=True) as update_link:
            await persist_link_writeback(db, self._ctx(wb))
        update_link.assert_awaited_once_with(
            db, 'proj1', 'github-repository', 'https://github.com/octo/renamed'
        )

    async def test_swallows_write_failure(self) -> None:
        db = mock.AsyncMock()
        wb = LinkWriteback(
            link_key='github-repository',
            new_url='https://github.com/octo/renamed',
        )
        with mock.patch(
            _UPDATE_LINK,
            side_effect=RuntimeError('graph down'),
        ):
            # Must not raise — persistence is best-effort.
            await persist_link_writeback(db, self._ctx(wb))


class ReadProjectLinksTestCase(unittest.IsolatedAsyncioTestCase):
    """Strict vs. lenient reads of a project's links."""

    def setUp(self) -> None:
        patcher = mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db = mock.AsyncMock()
        self.db.execute.return_value = [{'links': 'not json'}]

    async def test_read_raises_for_unreadable_links(self) -> None:
        with self.assertRaises(ValueError):
            await _helpers.read_project_links(self.db, 'proj1')

    async def test_lookup_returns_empty_for_unreadable_links(self) -> None:
        self.assertEqual(
            {}, await _helpers.lookup_project_links(self.db, 'proj1')
        )


class UpdateProjectLinkTestCase(unittest.IsolatedAsyncioTestCase):
    """Unit coverage for ``_helpers.update_project_link``."""

    def setUp(self) -> None:
        patcher = mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db = mock.AsyncMock()

    async def _update(self) -> bool:
        return await _helpers.update_project_link(
            self.db, 'proj1', 'github-repository', 'https://github.com/o/new'
        )

    async def test_writes_new_value_if_links_are_unchanged(self) -> None:
        stored = json.dumps({'other': 'https://x'})
        self.db.execute.side_effect = [[{'links': stored}], [{'id': 'proj1'}]]
        self.assertTrue(await self._update())
        write, params = self.db.execute.await_args.args[:2]
        self.assertIn('WHERE p.links = {stored}', write)
        self.assertEqual(params['project_id'], 'proj1')
        self.assertEqual(params['stored'], stored)
        self.assertEqual(
            json.loads(params['links']),
            {
                'other': 'https://x',
                'github-repository': 'https://github.com/o/new',
            },
        )

    async def test_writes_first_link(self) -> None:
        self.db.execute.side_effect = [[{'links': None}], [{'id': 'proj1'}]]
        self.assertTrue(await self._update())
        write = self.db.execute.await_args.args[0]
        self.assertIn('WHERE p.links IS NULL', write)

    async def test_writes_when_link_holds_expected_value(self) -> None:
        stored = json.dumps({'github-repository': 'https://github.com/o/a'})
        self.db.execute.side_effect = [[{'links': stored}], [{'id': 'proj1'}]]
        self.assertTrue(
            await _helpers.update_project_link(
                self.db,
                'proj1',
                'github-repository',
                'https://github.com/o/new',
                expected='https://github.com/o/a',
            )
        )

    async def test_raises_when_link_differs_from_expected(self) -> None:
        stored = json.dumps({'github-repository': 'https://github.com/o/b'})
        self.db.execute.side_effect = [[{'links': stored}]]
        with self.assertRaises(_helpers.ProjectLinksChangedError):
            await _helpers.update_project_link(
                self.db,
                'proj1',
                'github-repository',
                'https://github.com/o/new',
                expected='https://github.com/o/a',
            )
        self.db.execute.assert_awaited_once()

    async def test_raises_when_links_change_before_write(self) -> None:
        stored = json.dumps({'other': 'https://x'})
        self.db.execute.side_effect = [[{'links': stored}], []]
        with self.assertRaises(_helpers.ProjectLinksChangedError):
            await self._update()

    async def test_raises_without_writing_when_read_fails(self) -> None:
        self.db.execute.side_effect = RuntimeError('graph down')
        with self.assertRaises(RuntimeError):
            await self._update()
        self.db.execute.assert_awaited_once()

    async def test_raises_without_writing_unreadable_links(self) -> None:
        self.db.execute.side_effect = [[{'links': 'not json'}]]
        with self.assertRaises(ValueError):
            await self._update()
        self.db.execute.assert_awaited_once()

    async def test_noop_when_unchanged(self) -> None:
        stored = json.dumps({'github-repository': 'https://github.com/o/new'})
        self.db.execute.side_effect = [[{'links': stored}]]
        self.assertFalse(await self._update())
        self.db.execute.assert_awaited_once()

    async def test_noop_when_project_is_missing(self) -> None:
        self.db.execute.side_effect = [[]]
        self.assertFalse(await self._update())
        self.db.execute.assert_awaited_once()


class ReleaseHistoryCiFallbackTestCase(ProjectDeploymentsTestCase):
    """#211: CI status for a project with nothing to deploy into.

    The history's ``ci_status`` is hydrated from the synced ``commits``
    table, which the deployment sync fills by walking ``DEPLOYED_TO``
    edges.  A releasable-only project (a CLI, a library) has no
    environments and therefore no edges, so every release read
    ``'unknown'`` while a green build sat in GitHub.
    """

    _BASE = '/organizations/myorg/projects/proj1/deployments'
    _WHEN = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)

    def setUp(self) -> None:
        super().setUp()
        self._deployable = False
        self._props: dict[str, typing.Any] = {}
        self._releases: list[dict[str, typing.Any]] = []
        self.mock_db.execute = mock.AsyncMock(side_effect=self._execute)

    def _execute(
        self, query: str, params: typing.Any, columns: typing.Any
    ) -> list[dict[str, typing.Any]]:
        del params, columns
        if 'pt.deployable' in query:
            return [{'flags': json.dumps([self._deployable])}]
        if 'properties(p)' in query:
            return [{'props': json.dumps(self._props)}]
        if 'RETURN r{{.*}} AS release' in query:
            return [{'release': json.dumps(node)} for node in self._releases]
        return []

    def _tags(self, *shas: str) -> None:
        """One ClickHouse tag row per sha, and no commit facts for any."""
        m = mock.AsyncMock(
            side_effect=[
                [
                    {
                        'name': f'v1.{i}.0',
                        'sha': sha,
                        'tagged_at': self._WHEN,
                        'tagger_name': 'Rel Bot',
                        'url': '',
                        'recorded_at': self._WHEN,
                    }
                    for i, sha in enumerate(shas)
                ],
                [],
            ]
        )
        patcher = mock.patch(f'{_MODULE}.clickhouse.query', new=m)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _use_plugin(self, status: str) -> None:
        self.mocks['resolve_capability'].return_value = _make_resolved(
            _ci_plugin(status), options={'owner': 'octo', 'repo': 'demo'}
        )

    def _history(self) -> list[dict[str, typing.Any]]:
        with testclient.TestClient(self.test_app) as client:
            response = client.get(f'{self._BASE}/release-history')
        self.assertEqual(200, response.status_code, response.text)
        return typing.cast('list[dict[str, typing.Any]]', response.json())

    def test_reads_the_projects_ci_attributes_first(self) -> None:
        """Attributes win over check-runs, deliberately.

        The check-runs path answers ``'unknown'`` for a repo on the legacy
        combined-status API and after the 403 memoization -- both of which
        would reintroduce the exact symptom this fixes.
        """
        self._props = {
            'ci_build_result': 'success',
            'ci_build_sha': 'aaa1111',
        }
        self._use_plugin('fail')
        self._tags('aaa1111aaa1111')
        self.assertEqual('pass', self._history()[0]['ci_status'])

    def test_attributes_naming_another_commit_are_ignored(self) -> None:
        """A green latest build says nothing about an older tag."""
        self._props = {
            'ci_build_result': 'success',
            'ci_build_sha': 'bbb2222',
        }
        self._use_plugin('unknown')
        self._tags('aaa1111aaa1111')
        self.assertEqual('not_applicable', self._history()[0]['ci_status'])

    def test_attributes_without_a_commit_are_ignored(self) -> None:
        """Nothing ties an unattributed result to a particular release."""
        self._props = {'ci_build_result': 'success'}
        self._use_plugin('unknown')
        self._tags('aaa1111aaa1111')
        self.assertEqual('not_applicable', self._history()[0]['ci_status'])

    def test_an_unrecognized_result_word_is_not_guessed_at(self) -> None:
        self._props = {'ci_build_result': 'purple', 'ci_build_sha': 'aaa1111'}
        self._use_plugin('unknown')
        self._tags('aaa1111aaa1111')
        self.assertEqual('not_applicable', self._history()[0]['ci_status'])

    def test_a_short_commit_attribute_is_too_ambiguous_to_match(self) -> None:
        """``'a'`` would prefix-match most shas; skip it instead."""
        self._props = {'ci_build_result': 'success', 'ci_build_sha': 'a'}
        self._use_plugin('unknown')
        self._tags('aaa1111aaa1111')
        self.assertEqual('not_applicable', self._history()[0]['ci_status'])

    def test_a_non_hex_commit_attribute_is_ignored(self) -> None:
        """A value that is not a sha at all cannot name a commit."""
        self._props = {
            'ci_build_result': 'success',
            'ci_build_sha': 'not-a-sha-at-all',
        }
        self._use_plugin('unknown')
        self._tags('aaa1111aaa1111')
        self.assertEqual('not_applicable', self._history()[0]['ci_status'])

    def test_falls_through_to_live_check_runs(self) -> None:
        self._use_plugin('pass')
        self._tags('aaa1111aaa1111')
        self.assertEqual('pass', self._history()[0]['ci_status'])

    def test_a_failing_build_is_reported_as_failing(self) -> None:
        self._use_plugin('fail')
        self._tags('aaa1111aaa1111')
        self.assertEqual('fail', self._history()[0]['ci_status'])

    def test_says_not_applicable_rather_than_unknown(self) -> None:
        """The whole point of #211.

        ``'unknown'`` claims a question was asked and came back empty.
        For this project nothing had been asked at all, and the column
        read the same as a genuinely red-flagged build.
        """
        self._use_plugin('unknown')
        self._tags('aaa1111aaa1111')
        self.assertEqual('not_applicable', self._history()[0]['ci_status'])

    def test_a_plugin_that_cannot_answer_does_not_fail_the_page(self) -> None:
        self.mocks['resolve_capability'].side_effect = fastapi.HTTPException(
            status_code=404, detail='no deployment plugin'
        )
        self._tags('aaa1111aaa1111')
        self.assertEqual('not_applicable', self._history()[0]['ci_status'])

    def test_a_deployable_project_keeps_its_unknown(self) -> None:
        """A deployable project's ``unknown`` really is unknown.

        The sync asked and got nothing, so a live check-runs call per
        release on every page load would buy nothing but latency.
        """
        self._deployable = True
        self._use_plugin('pass')
        self._tags('aaa1111aaa1111')
        self.assertEqual('unknown', self._history()[0]['ci_status'])

    def test_a_deployable_projects_unsynced_release_gets_the_fallback(
        self,
    ) -> None:
        """An unsynced release has no commit row for the sync to fill.

        Its ``'unknown'`` is not the sync's answer -- nothing was asked --
        so the fallback is its only source, even on a deployable project
        whose synced releases keep what the sync recorded.
        """
        self._deployable = True
        self._releases = [
            {
                'tag': 'v2.0.0',
                'committish': 'bbb2222bbb2222',
                'created_by': 'deploybee',
                'created_at': '2026-01-02T00:00:00+00:00',
            }
        ]
        self._use_plugin('fail')
        self._tags('aaa1111aaa1111')
        statuses = {e['tag']: e['ci_status'] for e in self._history()}
        self.assertEqual({'v2.0.0': 'fail', 'v1.0.0': 'unknown'}, statuses)

    def test_the_live_fallback_is_bounded(self) -> None:
        """One request per release, on a page load -- so it is capped.

        Releases past the cap keep the honest label rather than making
        the page wait on a request per row.
        """
        seen: list[str] = []

        class _RecordingCiPlugin(_FakeDeploymentPlugin):
            async def get_check_status(  # type: ignore[override]
                self, ctx, credentials, committish
            ):
                seen.append(committish)
                return 'pass'

        self.mocks['resolve_capability'].return_value = _make_resolved(
            _RecordingCiPlugin, options={'owner': 'octo', 'repo': 'demo'}
        )
        shas = [f'{i:02d}aaaaaaaaaaa' for i in range(15)]
        self._tags(*shas)
        statuses = [e['ci_status'] for e in self._history()]
        self.assertEqual(['pass'] * 10 + ['not_applicable'] * 5, statuses)
        # The cap keeps the ten highest-semver releases (v1.14.0 down to
        # v1.5.0), not just any ten.
        self.assertCountEqual(shas[5:], seen)


class ReleasesTabEndpointsTestCase(ProjectDeploymentsTestCase):
    """recent-commits / release-drift / release-history / releases/cut."""

    _BASE = '/organizations/myorg/projects/proj1/deployments'

    def _patch_query(self, results: list[typing.Any]) -> mock.AsyncMock:
        """Patch ``clickhouse.query``; ``results`` is one entry per call."""
        m = mock.AsyncMock(side_effect=results)
        patcher = mock.patch(f'{_MODULE}.clickhouse.query', new=m)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The drift / tag enrichment reads through the same shared
        # ``imbi.common.clickhouse`` module object, so left alone it
        # would consume entries from ``results``.  Stub both lookups to
        # "nothing recorded"; a test about the enrichment re-patches.
        for target, value in (
            ('imbi.api.drift.verdicts_by_sha', {}),
            (f'{_MODULE}._tags_by_sha', {}),
        ):
            enrich_patcher = mock.patch(
                target, new=mock.AsyncMock(return_value=value)
            )
            enrich_patcher.start()
            self.addCleanup(enrich_patcher.stop)
        return m

    @staticmethod
    def _commit_row(
        sha: str,
        *,
        message: str = 'fix: a thing',
        author: str = 'Alice',
        ci_status: str = 'pass',
    ) -> dict[str, typing.Any]:
        return {
            'sha': sha,
            'short_sha': sha[:7],
            'message': message,
            'author': author,
            'authored_at': datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
            'ci_status': ci_status,
            'url': f'https://gh/commit/{sha}',
        }

    def test_recent_commits_maps_rows(self) -> None:
        query = self._patch_query(
            [
                [
                    self._commit_row('abc1234def'),
                    self._commit_row('999', author=''),
                ]
            ]
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.get(f'{self._BASE}/recent-commits')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data[0]['short_sha'], 'abc1234')
        self.assertEqual(data[0]['ci_status'], 'pass')
        # Empty author coerces to null.
        self.assertIsNone(data[1]['author'])
        # Default limit clamps to 25.
        self.assertEqual(query.await_args.args[1]['limit'], 25)

    def test_recent_commits_stamps_drift_verdicts(self) -> None:
        self._patch_query(
            [[self._commit_row('abc1234def'), self._commit_row('999fff')]]
        )
        verdicts = mock.AsyncMock(return_value={'abc1234def': False})
        with mock.patch('imbi.api.drift.verdicts_by_sha', new=verdicts):
            with testclient.TestClient(self.test_app) as client:
                response = client.get(f'{self._BASE}/recent-commits')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertFalse(data[0]['drift_detected'])
        # No recorded verdict stays null -- the UI fails closed on it.
        self.assertIsNone(data[1]['drift_detected'])
        self.assertEqual(['abc1234def', '999fff'], verdicts.await_args.args[1])

    def test_recent_commits_stamps_direct_tags(self) -> None:
        self._patch_query(
            [[self._commit_row('abc1234def'), self._commit_row('999fff')]]
        )
        tags = mock.AsyncMock(return_value={'abc1234def': 'v2.6.1'})
        with mock.patch(f'{_MODULE}._tags_by_sha', new=tags):
            with testclient.TestClient(self.test_app) as client:
                response = client.get(f'{self._BASE}/recent-commits')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual('v2.6.1', data[0]['tag'])
        # Most commits are not directly tagged and stay null (no badge).
        self.assertIsNone(data[1]['tag'])

    def test_tags_by_sha_picks_the_highest_release_per_commit(self) -> None:
        when = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        rows = [
            {'name': 'v1.2.0', 'sha': 'AAA111', 'tagged_at': when},
            # Semver order, not string order: v1.10.0 beats v1.2.0.
            {'name': 'v1.10.0', 'sha': 'aaa111', 'tagged_at': when},
            {'name': 'v0.9.0', 'sha': 'bbb222', 'tagged_at': when},
        ]
        query = mock.AsyncMock(return_value=rows)
        with mock.patch(f'{_MODULE}.clickhouse.query', new=query):
            tags = asyncio.run(
                project_deployments._tags_by_sha('p1', ['AAA111', 'bbb222'])
            )
        self.assertEqual({'aaa111': 'v1.10.0', 'bbb222': 'v0.9.0'}, tags)
        # The queried shas are lowercased to match the table join side.
        self.assertEqual(
            ['aaa111', 'bbb222'], query.await_args.kwargs['tables']['shas']
        )

    def test_tags_by_sha_answers_empty_on_clickhouse_failure(self) -> None:
        # {} means "no badges", never a failed commit list.
        query = mock.AsyncMock(side_effect=RuntimeError('boom'))
        with mock.patch(f'{_MODULE}.clickhouse.query', new=query):
            with self.assertLogs(project_deployments.LOGGER, level='ERROR'):
                tags = asyncio.run(
                    project_deployments._tags_by_sha('p1', ['aaa111'])
                )
        self.assertEqual({}, tags)

    def test_recent_commits_clamps_limit_and_passes_ref(self) -> None:
        query = self._patch_query([[]])
        with testclient.TestClient(self.test_app) as client:
            response = client.get(
                f'{self._BASE}/recent-commits?limit=9000&ref=main'
            )
        self.assertEqual(response.status_code, 200)
        params = query.await_args.args[1]
        self.assertEqual(params['limit'], 200)
        self.assertEqual(params['ref'], 'main')

    def test_release_drift_with_tag(self) -> None:
        when = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        self._patch_query(
            [
                [{'name': 'v1.0.0', 'sha': 'tagsha', 'tagged_at': when}],
                [{'sha': 'tagsha', 'authored_at': when}],
                [{'sha': 'headsha'}],
                [self._commit_row('feat1', message='feat: new thing')],
                [{'c': 1}],
            ]
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.get(f'{self._BASE}/release-drift')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['latest_tag'], 'v1.0.0')
        self.assertEqual(data['head_sha'], 'headsha')
        self.assertEqual(data['commits_since_tag'], 1)
        self.assertEqual(data['suggested_bump'], 'minor')
        self.assertEqual(data['suggested_tag'], 'v1.1.0')

    def test_release_drift_no_tag(self) -> None:
        self._patch_query(
            [
                [],  # no tags
                [{'sha': 'headsha'}],
                [self._commit_row('c1', message='feat: first feature')],
                [{'c': 1}],
            ]
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.get(f'{self._BASE}/release-drift')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIsNone(data['latest_tag'])
        # No prior tag + a feat commit -> minor bump off v0.0.0 -> v0.1.0.
        self.assertEqual(data['suggested_tag'], 'v0.1.0')
        self.assertEqual(data['commits_since_tag'], 1)

    def test_release_drift_tag_commit_not_synced(self) -> None:
        self._patch_query(
            [
                [{'name': 'v2.0.0', 'sha': 'missing', 'tagged_at': None}],
                [],  # tag commit not in ClickHouse
                [{'sha': 'headsha'}],
            ]
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.get(f'{self._BASE}/release-drift')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['commits_since_tag'], 0)
        self.assertEqual(data['commits'], [])
        self.assertEqual(data['suggested_tag'], 'v2.0.1')

    def test_bump_semver_rejects_a_double_v_prefix(self) -> None:
        """``vv1.2.3`` is not semver-shaped -> the ``v0.1.0`` fallback."""
        self.assertEqual(
            'v0.1.0', project_deployments._bump_semver('vv1.2.3', 'patch')
        )
        self.assertEqual(
            'v1.2.4', project_deployments._bump_semver('v1.2.3', 'patch')
        )
        self.assertEqual(
            '1.2.4', project_deployments._bump_semver('1.2.3', 'patch')
        )

    def test_bump_semver_major_below_one_bumps_the_minor(self) -> None:
        """A breaking change on 0.x is a minor bump, never 1.0.0."""
        self.assertEqual(
            'v0.5.0', project_deployments._bump_semver('v0.4.2', 'major')
        )
        self.assertEqual(
            '2.0.0', project_deployments._bump_semver('1.4.2', 'major')
        )

    def test_suggest_version_semver_policy_on_a_semver_shaped_date(
        self,
    ) -> None:
        """``2026.10.12`` is valid semver; the policy must not take it."""
        now = datetime.datetime(2026, 10, 12, tzinfo=datetime.UTC)
        with mock.patch.object(
            project_deployments.datetime, 'datetime', wraps=datetime.datetime
        ) as dt:
            dt.now.return_value = now
            self.assertEqual(
                'v0.1.0',
                project_deployments._suggest_version(
                    '2026.01.01', 'patch', [SEMVER_TAG_FORMAT.pattern]
                ),
            )

    def test_version_matches_bump_follows_a_configured_scheme(self) -> None:
        """A semver bump of ``26.04.2`` is not the scheme's next tag."""
        scheme = 'YY.0M.MICRO'
        matches = project_deployments._version_matches_bump
        now = datetime.datetime(2026, 10, 2, tzinfo=datetime.UTC)
        with mock.patch.object(
            project_deployments.datetime, 'datetime', wraps=datetime.datetime
        ) as dt:
            dt.now.return_value = now
            self.assertFalse(matches('26.04.2', '26.04.3', 'patch', [scheme]))
            self.assertTrue(matches('26.04.2', '26.10.0', 'patch', [scheme]))
            # Without the scheme, the semver bump stands.
            self.assertTrue(matches('26.04.2', '26.04.3', 'patch'))
            # Scheme-only policy, no prior tag or one from another
            # format: only the first tag of the period passes.
            patterns = [versioning.calver_scheme_pattern(scheme)]
            self.assertFalse(
                matches(None, '26.04.2', 'patch', [scheme], patterns)
            )
            self.assertTrue(
                matches(None, '26.10.0', 'patch', [scheme], patterns)
            )
            self.assertFalse(
                matches('v1.2.3', '26.04.2', 'patch', [scheme], patterns)
            )
            # A mixed policy keeps the old behaviour.
            self.assertTrue(
                matches(
                    None,
                    '26.04.2',
                    'patch',
                    [scheme],
                    [*patterns, SEMVER_TAG_FORMAT.pattern],
                )
            )

    def test_suggest_version_follows_a_configured_scheme(self) -> None:
        """``26.04.2`` is semver too; the scheme resets on a new month."""
        scheme = 'YY.0M.MICRO'
        patterns = [versioning.calver_scheme_pattern(scheme)]
        suggest = project_deployments._suggest_version
        now = datetime.datetime(2026, 10, 2, tzinfo=datetime.UTC)
        with mock.patch.object(
            project_deployments.datetime, 'datetime', wraps=datetime.datetime
        ) as dt:
            dt.now.return_value = now
            self.assertEqual(
                '26.10.0', suggest('26.04.2', 'patch', patterns, [scheme])
            )
            self.assertEqual(
                '26.10.1', suggest('26.10.0', 'patch', patterns, [scheme])
            )
            # No prior tag, or one from another scheme: the first tag.
            self.assertEqual(
                '26.10.0', suggest(None, 'patch', patterns, [scheme])
            )
            self.assertEqual(
                '26.10.0', suggest('v1.2.3', 'patch', patterns, [scheme])
            )
            # A mixed policy with no tags keeps the semver default.
            self.assertEqual(
                'v0.1.0',
                suggest(
                    None,
                    'patch',
                    [*patterns, SEMVER_TAG_FORMAT.pattern],
                    [scheme],
                ),
            )
            # Unpadded schemes also match ``0.1.0`` and a semver bump.
            for unpadded in ('YY.MINOR.MICRO', 'YY.M.MICRO'):
                first = versioning.next_scheme_tag(unpadded, None, now.date())
                unpadded_patterns = [
                    versioning.calver_scheme_pattern(unpadded)
                ]
                for last_tag in (None, 'v1.2.3'):
                    with self.subTest(scheme=unpadded, last_tag=last_tag):
                        self.assertEqual(
                            first,
                            suggest(
                                last_tag,
                                'patch',
                                unpadded_patterns,
                                [unpadded],
                            ),
                        )

    def test_suggest_version_padding_policy_after_an_ambiguous_tag(
        self,
    ) -> None:
        """``2026.10.31`` reads as unpadded; a padding policy gets a date."""
        now = datetime.datetime(2026, 11, 1, tzinfo=datetime.UTC)
        with mock.patch.object(
            project_deployments.datetime, 'datetime', wraps=datetime.datetime
        ) as dt:
            dt.now.return_value = now
            self.assertEqual(
                '2026.11.01',
                project_deployments._suggest_version(
                    '2026.10.31', 'patch', [r'^\d{4}\.\d{2}\.\d{2}$']
                ),
            )

    def test_suggest_version_honours_the_tag_policy(self) -> None:
        calver = [r'^\d{4}([.-])\d{1,2}\1\d{1,2}(?:[.-]\w+)?$']
        today = datetime.datetime.now(datetime.UTC).date()
        suggest = project_deployments._suggest_version
        # No policy: the historical semver answers stand.
        self.assertEqual('v1.2.4', suggest('v1.2.3', 'patch', []))
        self.assertEqual('v0.1.0', suggest(None, 'minor', []))
        # A calver prior tag advances by date, even with no policy.
        self.assertEqual(
            today.strftime('%Y.%m.%d-0'),
            suggest('2026.01.01-3', 'minor', []),
        )
        # Calver-only policy: a semver prior tag cannot be bumped into it.
        self.assertEqual(
            f'{today.year}.{today.month}.{today.day}',
            suggest('v1.2.3', 'patch', calver),
        )
        self.assertEqual(
            f'{today.year}.{today.month}.{today.day}',
            suggest(None, 'patch', calver),
        )
        # Semver-only policy with a calver prior tag: first semver default
        # (the built-in Semver format tolerates the ``v`` prefix).
        self.assertEqual(
            'v0.1.0',
            suggest('2026.01.01', 'patch', [SEMVER_TAG_FORMAT.pattern]),
        )
        # A policy that requires padding gets the padded date.
        self.assertEqual(
            today.strftime('%Y.%m.%d'),
            suggest(None, 'patch', [r'^\d{4}\.\d{2}\.\d{2}$']),
        )
        # A policy no known scheme satisfies: nothing to suggest.
        self.assertEqual('', suggest('v1.2.3', 'patch', [r'^REL-\d+$']))
        # A bare-tag policy after a ``v`` tag keeps the bump, never 0.1.0.
        bare = [r'^\d+\.\d+\.\d+$']
        self.assertEqual('1.3.0', suggest('v1.2.3', 'minor', bare))
        self.assertEqual(
            'v1.3.0', suggest('1.2.3', 'minor', [r'^v\d+\.\d+\.\d+$'])
        )

    def test_release_drift_no_tag_suggests_a_date_under_calver(self) -> None:
        self.mocks['_resolve_tag_formats'].return_value = [
            TagFormat(
                label='Calendar versioning',
                pattern=r'^\d{4}([.-])\d{1,2}\1\d{1,2}(?:[.-]\w+)?$',
            )
        ]
        self._patch_query(
            [
                [],  # no tags
                [{'sha': 'headsha'}],
                [self._commit_row('c1', message='feat: first feature')],
                [{'c': 1}],
            ]
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.get(f'{self._BASE}/release-drift')
        self.assertEqual(response.status_code, 200)
        today = datetime.datetime.now(datetime.UTC).date()
        self.assertEqual(
            response.json()['suggested_tag'],
            f'{today.year}.{today.month}.{today.day}',
        )

    def test_release_drift_calver_uses_the_requester_time_zone(
        self,
    ) -> None:
        """8 PM in New York on 10 November is 2026.11.10, not .11 (UTC)."""
        self.mocks['_resolve_tag_formats'].return_value = [
            TagFormat(
                label='Calendar versioning',
                pattern=r'^\d{4}([.-])\d{1,2}\1\d{1,2}(?:[.-]\w+)?$',
            )
        ]
        now = datetime.datetime(2026, 11, 11, 1, tzinfo=datetime.UTC)
        self._patch_query(
            [
                [],  # no tags
                [{'sha': 'headsha'}],
                [self._commit_row('c1', message='feat: first feature')],
                [{'c': 1}],
            ]
        )
        with (
            mock.patch.object(
                project_deployments.datetime,
                'datetime',
                wraps=datetime.datetime,
            ) as dt,
            testclient.TestClient(self.test_app) as client,
        ):
            dt.now.side_effect = now.astimezone
            response = client.get(
                f'{self._BASE}/release-drift',
                params={'tz': 'America/New_York'},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['suggested_tag'], '2026.11.10')

    def test_release_drift_rejects_an_unknown_time_zone(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            response = client.get(
                f'{self._BASE}/release-drift', params={'tz': 'Mars/Olympus'}
            )
        self.assertEqual(response.status_code, 422)

    def test_release_drift_backport_cannot_outrank_latest(self) -> None:
        """A backported lower version must not out-rank the latest release.

        The backport's commit lives on an unsynced release branch, so it
        has no row in ``commits`` -- and a tag whose commit isn't synced
        ranks below every tag whose commit is, however recently it was
        tagged.
        """
        older = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        newer = datetime.datetime(2026, 6, 1, tzinfo=datetime.UTC)
        self._patch_query(
            [
                [
                    # v4.1.3 (a backport) was tagged most recently, but
                    # v7.1.0 sits on a synced commit -> the real base.
                    {
                        'name': 'v4.1.3',
                        'sha': 'sha413',
                        'tagged_at': newer,
                        'recorded_at': newer,
                    },
                    {
                        'name': 'v7.1.0',
                        'sha': 'sha710',
                        'tagged_at': older,
                        'recorded_at': older,
                    },
                ],
                [{'sha': 'sha710', 'authored_at': older}],
                [{'sha': 'headsha'}],
                [self._commit_row('feat1', message='feat: new thing')],
                [{'c': 2}],
            ]
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.get(f'{self._BASE}/release-drift')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['latest_tag'], 'v7.1.0')
        self.assertEqual(data['latest_tag_sha'], 'sha710')
        # A feat commit bumps the minor off v7.1.0, not off v4.1.3.
        self.assertEqual(data['suggested_tag'], 'v7.2.0')

    def test_release_drift_follows_a_versioning_scheme_switch(self) -> None:
        """The tag on the newest commit wins over a higher old-scheme tag.

        A project that re-versioned (its own 9.0.0 down to a vendor's
        2.32.7) must base drift and the suggestion off 2.32.7 -- the
        highest-semver rule would suggest 9.1.0 and count everything
        since 9.0.0, releases included, as drift.
        """
        older = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        newer = datetime.datetime(2026, 6, 1, tzinfo=datetime.UTC)
        self._patch_query(
            [
                [
                    {
                        'name': '9.0.0',
                        'sha': 'sha900',
                        'tagged_at': older,
                        'recorded_at': older,
                    },
                    {
                        'name': '2.32.7',
                        'sha': 'sha2327',
                        'tagged_at': newer,
                        'recorded_at': newer,
                    },
                ],
                [
                    {'sha': 'sha900', 'authored_at': older},
                    {'sha': 'sha2327', 'authored_at': newer},
                ],
                [{'sha': 'headsha'}],
                [self._commit_row('fix1', message='fix: a thing')],
                [{'c': 1}],
            ]
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.get(f'{self._BASE}/release-drift')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['latest_tag'], '2.32.7')
        self.assertEqual(data['latest_tag_sha'], 'sha2327')
        # The suggestion keeps the scheme's bare (un-``v``-prefixed) shape.
        self.assertEqual(data['suggested_tag'], '2.32.8')

    def test_release_drift_latest_tag_at_falls_back_to_recorded_at(
        self,
    ) -> None:
        """``latest_tag_at`` uses ``recorded_at`` when ``tagged_at`` null."""
        recorded = datetime.datetime(2026, 3, 2, tzinfo=datetime.UTC)
        self._patch_query(
            [
                [
                    {
                        'name': 'v1.0.0',
                        'sha': 'tagsha',
                        'tagged_at': None,
                        'recorded_at': recorded,
                    }
                ],
                [{'sha': 'tagsha', 'authored_at': recorded}],
                [{'sha': 'headsha'}],
                [self._commit_row('feat1', message='feat: new thing')],
                [{'c': 1}],
            ]
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.get(f'{self._BASE}/release-drift')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIsNotNone(data['latest_tag_at'])
        self.assertEqual(
            datetime.datetime.fromisoformat(data['latest_tag_at']),
            recorded,
        )

    # --- ClickHouse naive-timestamp serialization ---------------------
    #
    # DateTime64 columns come back naive even though they hold UTC. Passed
    # straight into a Pydantic model the JSON carries no offset, and the
    # browser then reads the value in its own zone — commit and release
    # dates drifted by that zone's offset.

    # Naive on purpose: ClickHouse returns naive DateTime64 values.
    _NAIVE = datetime.datetime(2026, 1, 1, 12, 0, 0)  # noqa: DTZ001

    def _assert_utc(self, value: str) -> None:
        parsed = datetime.datetime.fromisoformat(value)
        self.assertIsNotNone(parsed.tzinfo, f'{value!r} carries no offset')
        self.assertEqual(parsed.utcoffset(), datetime.timedelta(0))
        self.assertEqual(parsed, self._NAIVE.replace(tzinfo=datetime.UTC))

    def test_recent_commits_authored_at_carries_utc_offset(self) -> None:
        row = self._commit_row('abc1234def')
        row['authored_at'] = self._NAIVE
        self._patch_query([[row]])
        with testclient.TestClient(self.test_app) as client:
            response = client.get(f'{self._BASE}/recent-commits')
        self.assertEqual(response.status_code, 200, response.text)
        self._assert_utc(response.json()[0]['authored_at'])

    def test_release_history_published_at_carries_utc_offset(self) -> None:
        self._patch_query(
            [
                [
                    {
                        'name': 'v1.0.0',
                        'sha': 'sha10',
                        'tagged_at': self._NAIVE,
                        'tagger_name': 'Rel Bot',
                        'url': '',
                        'recorded_at': None,
                    }
                ],
                [{'sha': 'sha10', 'ci_status': 'pass'}],
            ]
        )
        self.mock_db.execute = mock.AsyncMock(return_value=[])
        with testclient.TestClient(self.test_app) as client:
            response = client.get(f'{self._BASE}/release-history')
        self.assertEqual(response.status_code, 200, response.text)
        self._assert_utc(response.json()[0]['published_at'])

    def test_release_history_falls_back_to_recorded_at(self) -> None:
        """No tag date recorded -> recorded_at, still offset-bearing."""
        self._patch_query(
            [
                [
                    {
                        'name': 'v1.0.0',
                        'sha': 'sha10',
                        'tagged_at': None,
                        'tagger_name': '',
                        'url': '',
                        'recorded_at': self._NAIVE,
                    }
                ],
                [],
            ]
        )
        self.mock_db.execute = mock.AsyncMock(return_value=[])
        with testclient.TestClient(self.test_app) as client:
            response = client.get(f'{self._BASE}/release-history')
        self.assertEqual(response.status_code, 200, response.text)
        self._assert_utc(response.json()[0]['published_at'])

    def test_release_history_published_at_null_when_undated(self) -> None:
        self._patch_query(
            [
                [
                    {
                        'name': 'v1.0.0',
                        'sha': 'sha10',
                        'tagged_at': None,
                        'tagger_name': '',
                        'url': '',
                        'recorded_at': None,
                    }
                ],
                [],
            ]
        )
        self.mock_db.execute = mock.AsyncMock(return_value=[])
        with testclient.TestClient(self.test_app) as client:
            response = client.get(f'{self._BASE}/release-history')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(response.json()[0]['published_at'])

    def test_release_history_joins_tags_and_nodes(self) -> None:
        when = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        self._patch_query(
            [
                [
                    {
                        'name': 'v1.0.0',
                        'sha': 'sha10',
                        'tagged_at': when,
                        'tagger_name': 'Rel Bot',
                        'url': 'https://gh/releases/tag/v1.0.0',
                        'recorded_at': when,
                    },
                    {
                        'name': 'v0.9.0',
                        'sha': 'sha09',
                        'tagged_at': None,
                        'tagger_name': '',
                        'url': '',
                        'recorded_at': when,
                    },
                ],
                # ci_status lookup
                [{'sha': 'sha10', 'ci_status': 'pass'}],
            ]
        )

        def _mock_execute(query, params, columns):
            del params, columns
            if 'BLOCKED_BY' in query:
                return []
            return [
                {
                    'release': json.dumps(
                        {
                            'tag': 'v1.0.0',
                            'title': 'Release 1.0.0',
                            'description': '## Notes',
                            'created_by': 'gr',
                            'links': json.dumps(
                                [
                                    {
                                        'type': 'github_release',
                                        'url': 'https://gh/releases/v1.0.0',
                                    }
                                ]
                            ),
                        }
                    )
                }
            ]

        self.mock_db.execute = mock.AsyncMock(side_effect=_mock_execute)
        with testclient.TestClient(self.test_app) as client:
            response = client.get(f'{self._BASE}/release-history')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 2)
        first = data[0]
        self.assertEqual(first['tag'], 'v1.0.0')
        self.assertEqual(first['notes_markdown'], '## Notes')
        self.assertEqual(first['release_url'], 'https://gh/releases/v1.0.0')
        self.assertEqual(first['ci_status'], 'pass')
        # Tag with no matching Release node -> null metadata, and no CI
        # status anywhere: the mocked project is not deployable, so the
        # #211 fallback runs and answers ``not_applicable`` rather than
        # claiming a question was asked and came back empty.
        self.assertIsNone(data[1]['notes_markdown'])
        self.assertEqual(data[1]['ci_status'], 'not_applicable')

    def test_release_history_head_is_newest_tag(self) -> None:
        """The most recently tagged release heads the list.

        The tag time decides before the version, so a lower version
        tagged later ranks first.
        """
        older = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        newer = datetime.datetime(2026, 6, 1, tzinfo=datetime.UTC)
        self._patch_query(
            [
                [
                    {
                        'name': 'v4.1.3',
                        'sha': 'sha413',
                        'tagged_at': newer,
                        'tagger_name': 'Rel Bot',
                        'url': '',
                        'recorded_at': newer,
                    },
                    {
                        'name': 'v7.1.0',
                        'sha': 'sha710',
                        'tagged_at': older,
                        'tagger_name': 'Rel Bot',
                        'url': '',
                        'recorded_at': older,
                    },
                ],
                # ci_status lookup
                [],
            ]
        )
        self.mock_db.execute = mock.AsyncMock(return_value=[])
        with testclient.TestClient(self.test_app) as client:
            response = client.get(f'{self._BASE}/release-history')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual([e['tag'] for e in data], ['v4.1.3', 'v7.1.0'])

    def test_release_history_head_follows_the_commit_history(self) -> None:
        """The tag on the newest synced commit heads the list.

        After a versioning-scheme switch (9.0.0 re-versioned down to
        2.32.7) the current release is the one on the newest commit, not
        the highest number.
        """
        older = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        newer = datetime.datetime(2026, 6, 1, tzinfo=datetime.UTC)
        self._patch_query(
            [
                [
                    {
                        'name': '9.0.0',
                        'sha': 'sha900',
                        'tagged_at': older,
                        'tagger_name': 'Rel Bot',
                        'url': '',
                        'recorded_at': older,
                    },
                    {
                        'name': '2.32.7',
                        'sha': 'sha2327',
                        'tagged_at': newer,
                        'tagger_name': 'Rel Bot',
                        'url': '',
                        'recorded_at': newer,
                    },
                ],
                # ci_status / authored_at lookup
                [
                    {'sha': 'sha900', 'authored_at': older},
                    {'sha': 'sha2327', 'authored_at': newer},
                ],
            ]
        )
        self.mock_db.execute = mock.AsyncMock(return_value=[])
        with testclient.TestClient(self.test_app) as client:
            response = client.get(f'{self._BASE}/release-history')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual([e['tag'] for e in data], ['2.32.7', '9.0.0'])

    def test_release_history_limit_applies_after_semver_sort(self) -> None:
        """``limit`` slices the semver-sorted list, keeping top versions."""
        when = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        self._patch_query(
            [
                [
                    {
                        'name': f'v{major}.0.0',
                        'sha': f'sha{major}',
                        'tagged_at': when,
                        'tagger_name': 'Rel Bot',
                        'url': '',
                        'recorded_at': when,
                    }
                    for major in (1, 5, 3, 2, 4)
                ],
                [],
            ]
        )
        self.mock_db.execute = mock.AsyncMock(return_value=[])
        with testclient.TestClient(self.test_app) as client:
            response = client.get(f'{self._BASE}/release-history?limit=2')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual([e['tag'] for e in data], ['v5.0.0', 'v4.0.0'])

    def test_cut_release_creates_tag_and_release_no_deploy(self) -> None:
        triggered: dict[str, bool] = {'called': False}

        class _NoDeploy(_FakeDeploymentPlugin):
            async def trigger_deployment(  # type: ignore[override]
                self, ctx, credentials, ref_or_sha, inputs=None
            ):
                triggered['called'] = True
                return await super().trigger_deployment(
                    ctx, credentials, ref_or_sha, inputs
                )

        self.mocks['resolve_capability'].return_value = _make_resolved(
            _NoDeploy, options={'owner': 'octo', 'repo': 'demo'}
        )
        self.mock_db.execute = mock.AsyncMock(return_value=[])
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                f'{self._BASE}/releases/cut',
                json={
                    'committish': '1a9c610',
                    'tag': 'v6.5.0',
                    'release_notes_markdown': '## Notes',
                },
            )
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data['tag'], 'v6.5.0')
        self.assertEqual(data['committish'], '1a9c610')
        self.assertTrue(data['recorded'])
        self.assertEqual(data['release_url'], 'https://gh/releases/v6.5.0')
        self.assertIsNone(data['warning'])
        # No deployment is dispatched for a library release.
        self.assertFalse(triggered['called'])

    def test_cut_release_rejects_tag_violating_configured_format(
        self,
    ) -> None:
        self.mocks['_resolve_tag_formats'].return_value = [SEMVER_TAG_FORMAT]
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                f'{self._BASE}/releases/cut',
                json={'committish': '1a9c610', 'tag': 'main'},
            )
        self.assertEqual(response.status_code, 400)
        detail = response.json()['detail']
        self.assertIn('does not match any configured tag format', detail)
        self.assertIn('Semver', detail)

    def test_cut_release_accepts_tag_matching_custom_format(self) -> None:
        self.mocks['_resolve_tag_formats'].return_value = [
            TagFormat(label='CalVer', pattern=r'\d{4}\.\d{2}\.\d+')
        ]
        self.mock_db.execute = mock.AsyncMock(return_value=[])
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                f'{self._BASE}/releases/cut',
                json={'committish': '1a9c610', 'tag': '2026.06.1'},
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['tag'], '2026.06.1')

    def test_cut_release_allows_any_tag_when_no_format_configured(
        self,
    ) -> None:
        # Default policy is empty -> any tag is accepted.
        self.mock_db.execute = mock.AsyncMock(return_value=[])
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                f'{self._BASE}/releases/cut',
                json={'committish': '1a9c610', 'tag': 'nightly-build'},
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['tag'], 'nightly-build')

    def test_cut_release_rejects_non_sha_committish(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                f'{self._BASE}/releases/cut',
                json={'committish': 'main', 'tag': 'v1.2.3'},
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn('git SHA', response.json()['detail'])

    def test_cut_release_degrades_create_release_failure_to_warning(
        self,
    ) -> None:
        class _BoomRelease(_FakeDeploymentPlugin):
            async def create_release(  # type: ignore[override]
                self,
                ctx,
                credentials,
                tag,
                name,
                body_markdown,
                prerelease=False,
            ):
                raise RuntimeError('boom')

        self.mocks['resolve_capability'].return_value = _make_resolved(
            _BoomRelease, options={}
        )
        self.mock_db.execute = mock.AsyncMock(return_value=[])
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                f'{self._BASE}/releases/cut',
                json={'committish': '1a9c610', 'tag': 'v6.5.0'},
            )
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertIsNotNone(data['warning'])
        self.assertIn('create_release', data['warning'])


class ReleasePublishTestCase(ProjectDeploymentsTestCase):
    """Ratifying a Release: ``POST /deployments/releases/{tag}/publish``."""

    _BASE = '/organizations/myorg/projects/proj1/deployments'
    _PUBLISH = f'{_BASE}/releases/v6.4.0/publish'

    def _patch_execute(
        self,
        *,
        found: bool = True,
        blocked: bool = False,
    ) -> dict[str, list[dict[str, typing.Any]]]:
        """Route the endpoint's graph reads by query text.

        Returns a dict the test can inspect for the parameters of the
        ``Release``-node link upsert (empty when it never ran).
        """
        node = self._release_node() if found else None
        seen: dict[str, list[dict[str, typing.Any]]] = {'upsert': []}

        def _execute(
            query: str, params: dict[str, typing.Any], columns: typing.Any
        ) -> list[dict[str, typing.Any]]:
            del columns
            if 'RETURN r{{.tag, .committish}} AS release' in query:
                return (
                    [
                        {
                            'release': json.dumps({'tag': 'v6.4.0'}),
                            'blocker': json.dumps(
                                {
                                    'id': 'blk1',
                                    'type': 'manual',
                                    'description': 'Regression',
                                    'status': 'open',
                                }
                            ),
                        }
                    ]
                    if blocked
                    else []
                )
            if 'RETURN r{{.id, .tag' in query:
                return [] if node is None else [{'release': json.dumps(node)}]
            if 'MERGE (p)-[:HAS_RELEASE]->' in query:
                seen['upsert'].append(params)
                return [{'rid': 'rel-1'}]
            if 'p.delivery_mode AS mode' in query:
                # A library: only a library records a publish row.
                return [
                    {
                        'mode': json.dumps(None),
                        'flags': json.dumps([False]),
                        'releasable': json.dumps([True]),
                    }
                ]
            return []

        self.mock_db.execute = mock.AsyncMock(side_effect=_execute)
        return seen

    @staticmethod
    def _release_node(**overrides: typing.Any) -> dict[str, typing.Any]:
        return {
            'id': 'rel-1',
            'tag': 'v6.4.0',
            'committish': '1a9c610',
            'title': 'Release 6.4.0',
            'description': '## Highlights\n- foo',
            'created_at': '2026-01-01T00:00:00+00:00',
            **overrides,
        }

    def test_publish_creates_the_remote_release(self) -> None:
        seen = self._patch_execute()
        with testclient.TestClient(self.test_app) as client:
            response = client.post(self._PUBLISH)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['tag'], 'v6.4.0')
        self.assertTrue(data['published'])
        self.assertEqual(data['release_url'], 'https://gh/releases/v6.4.0')
        self.assertIsNone(data['warning'])
        # The github_release link was written back onto the node.
        self.assertEqual(len(seen['upsert']), 1)
        self.assertIn('https://gh/releases/v6.4.0', seen['upsert'][0]['links'])
        # ...without clobbering the notes already recorded there.
        self.assertEqual(seen['upsert'][0]['description'], '')

    def test_publish_uses_the_nodes_title_and_notes(self) -> None:
        # The ratification must not drift from what Imbi recorded at
        # promote time, so title/body come from the Release node rather
        # than from the caller.
        captured: dict[str, typing.Any] = {}

        class _Capturing(_FakeDeploymentPlugin):
            async def create_release(  # type: ignore[override]
                self,
                ctx,
                credentials,
                tag,
                name,
                body_markdown,
                prerelease=False,
            ):
                captured.update(
                    tag=tag,
                    name=name,
                    body_markdown=body_markdown,
                    prerelease=prerelease,
                )
                return await super().create_release(
                    ctx, credentials, tag, name, body_markdown, prerelease
                )

        self.mocks['resolve_capability'].return_value = _make_resolved(
            _Capturing
        )
        self._patch_execute()
        with testclient.TestClient(self.test_app) as client:
            response = client.post(self._PUBLISH, json={'prerelease': True})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(captured['tag'], 'v6.4.0')
        self.assertEqual(captured['name'], 'Release 6.4.0')
        self.assertEqual(captured['body_markdown'], '## Highlights\n- foo')
        self.assertTrue(captured['prerelease'])

    def test_publish_unknown_tag_is_404(self) -> None:
        self._patch_execute(found=False)
        with testclient.TestClient(self.test_app) as client:
            response = client.post(self._PUBLISH)
        self.assertEqual(response.status_code, 404)
        self.assertIn('No release found', response.json()['detail'])

    def test_publish_of_a_blocked_release_is_409(self) -> None:
        self._patch_execute(blocked=True)
        with testclient.TestClient(self.test_app) as client:
            response = client.post(self._PUBLISH)
        self.assertEqual(response.status_code, 409)
        self.assertIn('is blocked', response.json()['detail'])

    def test_publish_degrades_a_plugin_failure_to_a_warning(self) -> None:
        class _Boom(_FakeDeploymentPlugin):
            async def create_release(  # type: ignore[override]
                self,
                ctx,
                credentials,
                tag,
                name,
                body_markdown,
                prerelease=False,
            ):
                raise RuntimeError('boom')

        self.mocks['resolve_capability'].return_value = _make_resolved(_Boom)
        seen = self._patch_execute()
        with testclient.TestClient(self.test_app) as client:
            response = client.post(self._PUBLISH)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertFalse(data['published'])
        self.assertIsNone(data['release_url'])
        self.assertIn('create_release', data['warning'])
        # Nothing was written back -- there is no URL to record.
        self.assertEqual(seen['upsert'], [])

    def test_publish_is_idempotent_for_an_existing_remote_release(
        self,
    ) -> None:
        # A 422 "already exists" is the second delivery of the same
        # deployment_status webhook, not a failure: the endpoint reports
        # published and recovers the URL via ``get_release``.
        class _AlreadyThere(_FakeDeploymentPlugin):
            async def create_release(  # type: ignore[override]
                self,
                ctx,
                credentials,
                tag,
                name,
                body_markdown,
                prerelease=False,
            ):
                raise httpx.HTTPStatusError(
                    'already exists',
                    request=httpx.Request('POST', 'https://api.gh/releases'),
                    response=httpx.Response(
                        422, json={'message': 'Reference already exists'}
                    ),
                )

            async def get_release(  # type: ignore[override]
                self, ctx, credentials, tag
            ):
                return RemoteRelease(
                    tag=tag, html_url=f'https://gh/releases/{tag}'
                )

        self.mocks['resolve_capability'].return_value = _make_resolved(
            _AlreadyThere
        )
        seen = self._patch_execute()
        with testclient.TestClient(self.test_app) as client:
            response = client.post(self._PUBLISH)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['published'])
        self.assertEqual(data['release_url'], 'https://gh/releases/v6.4.0')
        self.assertIsNone(data['warning'])
        self.assertEqual(len(seen['upsert']), 1)

    def test_publish_is_idempotent_for_a_validation_failed_conflict(
        self,
    ) -> None:
        # ``POST /releases`` does not report a duplicate tag the way
        # ``POST /git/refs`` does: the top-level message is the generic
        # "Validation Failed" and ``already_exists`` shows up only as an
        # error code.  Both shapes are the same idempotent no-op.
        class _AlreadyThere(_FakeDeploymentPlugin):
            async def create_release(  # type: ignore[override]
                self,
                ctx,
                credentials,
                tag,
                name,
                body_markdown,
                prerelease=False,
            ):
                raise httpx.HTTPStatusError(
                    "Client error '422 Unprocessable Entity'",
                    request=httpx.Request('POST', 'https://api.gh/releases'),
                    response=httpx.Response(
                        422,
                        json={
                            'message': 'Validation Failed',
                            'errors': [
                                {
                                    'resource': 'Release',
                                    'code': 'already_exists',
                                    'field': 'tag_name',
                                }
                            ],
                        },
                    ),
                )

            async def get_release(  # type: ignore[override]
                self, ctx, credentials, tag
            ):
                return RemoteRelease(
                    tag=tag, html_url=f'https://gh/releases/{tag}'
                )

        self.mocks['resolve_capability'].return_value = _make_resolved(
            _AlreadyThere
        )
        seen = self._patch_execute()
        with testclient.TestClient(self.test_app) as client:
            response = client.post(self._PUBLISH)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['published'])
        self.assertEqual(data['release_url'], 'https://gh/releases/v6.4.0')
        self.assertIsNone(data['warning'])
        self.assertEqual(len(seen['upsert']), 1)

    def test_publish_writes_an_operations_log_audit(self) -> None:
        self._patch_execute()
        with testclient.TestClient(self.test_app) as client:
            response = client.post(self._PUBLISH)
        self.assertEqual(response.status_code, 200)
        publish = self.mocks['publish_rows']
        publish.assert_awaited()
        row = publish.await_args.args[2][0]
        self.assertEqual(row['version'], 'v6.4.0')
        self.assertEqual(json.loads(row['description'])['action'], 'publish')


class ReleaseBlockTestCase(ProjectDeploymentsTestCase):
    """Blocking a release, unblocking it, and the deploy / promote gate.

    ``block`` / ``unblock`` are the pre-Blocker API kept for the callers
    written against it; they now file and resolve ``Blocker`` nodes.
    """

    _BASE = '/organizations/myorg/projects/proj1/deployments'
    _BLOCK = f'{_BASE}/releases/v3.32.2/block'

    @staticmethod
    def _blocker(
        *,
        blocker_id: str = 'blk1',
        blocker_type: str = 'manual',
        description: str = 'Regression in checkout',
        status: str = 'open',
        created_by: str = 'admin@example.com',
        **extra: typing.Any,
    ) -> str:
        """A ``Blocker`` node map as the graph hands it back."""
        return json.dumps(
            {
                'id': blocker_id,
                'type': blocker_type,
                'description': description,
                'status': status,
                'created_by': created_by,
                'created_at': '2026-01-03T00:00:00+00:00',
                **extra,
            }
        )

    @classmethod
    def _open_blocker_rows(
        cls,
        *,
        tag: str = 'v3.32.2',
        committish: str = '1a9c610',
        descriptions: tuple[str, ...] = ('Regression in checkout',),
    ) -> list[dict[str, typing.Any]]:
        """Rows shaped like the ``_open_blockers`` projection."""
        release = json.dumps({'tag': tag, 'committish': committish})
        return [
            {
                'release': release,
                'blocker': cls._blocker(
                    blocker_id=f'blk{index}', description=description
                ),
            }
            for index, description in enumerate(descriptions)
        ]

    def _dispatch(
        self,
        *,
        release_found: bool = True,
        existing: list[dict[str, typing.Any]] | None = None,
        created: str | None = None,
        resolved: list[dict[str, typing.Any]] | None = None,
    ) -> mock.AsyncMock:
        """Route each blocker query to its answer.

        Dispatching on the query text rather than call order keeps the
        tests readable as the helpers grow round-trips.
        """

        def _execute(
            query: str, params: typing.Any, columns: typing.Any
        ) -> list[dict[str, typing.Any]]:
            del params, columns
            if 'CREATE (r)-[:BLOCKED_BY]' in query:
                return [{'blocker': created}] if created else []
            if "SET b.status = 'resolved'" in query:
                return resolved or []
            if 'MATCH (r)-[:BLOCKED_BY]->(b:Blocker)' in query:
                return existing or []
            if 'RETURN r.id AS rid' in query:
                return [{'rid': 'r1'}] if release_found else []
            return []

        return mock.AsyncMock(side_effect=_execute)

    def test_block_files_a_manual_blocker_and_echoes_the_reason(self) -> None:
        self.mock_db.execute = self._dispatch(created=self._blocker())
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                self._BLOCK, json={'reason': 'Regression in checkout'}
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['tag'], 'v3.32.2')
        self.assertTrue(data['blocked'])
        self.assertEqual(data['blocked_reason'], 'Regression in checkout')
        self.assertEqual(data['blocked_by'], 'admin@example.com')
        self.assertIsNotNone(data['blocked_at'])

    def test_reblocking_updates_the_one_blocker(self) -> None:
        """The flag it replaced was one bit, so repeats must not stack."""
        updated: list[str] = []

        def _execute(
            query: str, params: typing.Any, columns: typing.Any
        ) -> list[dict[str, typing.Any]]:
            del columns
            if 'SET b.type = COALESCE' in query:
                updated.append(params['description'])
                return [
                    {
                        'blocker': self._blocker(
                            description=params['description']
                        )
                    }
                ]
            if 'MATCH (r)-[:BLOCKED_BY]->(b:Blocker)' in query:
                self.assertEqual(
                    project_deployments.MANUAL_BLOCK_REF,
                    params['external_ref'],
                )
                return [{'blocker': self._blocker()}]
            if 'RETURN r.id AS rid' in query:
                return [{'rid': 'r1'}]
            self.fail(f'unexpected query: {query}')

        self.mock_db.execute = mock.AsyncMock(side_effect=_execute)
        with testclient.TestClient(self.test_app) as client:
            response = client.post(self._BLOCK, json={'reason': 'Second look'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(['Second look'], updated)
        self.assertEqual('Second look', response.json()['blocked_reason'])

    def test_block_requires_a_reason(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            blank = client.post(self._BLOCK, json={'reason': '   '})
            missing = client.post(self._BLOCK, json={})
        self.assertEqual(blank.status_code, 422)
        self.assertEqual(missing.status_code, 422)

    def test_block_creates_release_node_for_a_synced_tag(self) -> None:
        """A tag synced but never cut in Imbi still blocks."""
        created: dict[str, bool] = {'node': False}

        def _execute(
            query: str, params: typing.Any, columns: typing.Any
        ) -> list[dict[str, typing.Any]]:
            del params, columns
            if 'MERGE (p)-[:HAS_RELEASE]' in query:
                created['node'] = True
                return [{'rid': 'r9'}]
            if 'RETURN r.id AS rid' in query:
                return [{'rid': 'r9'}] if created['node'] else []
            if 'CREATE (r)-[:BLOCKED_BY]' in query:
                return [{'blocker': self._blocker(description='Rolled back')}]
            return []

        self.mock_db.execute = mock.AsyncMock(side_effect=_execute)
        query = mock.AsyncMock(return_value=[{'sha': '1a9c610abcdef'}])
        with (
            mock.patch(f'{_MODULE}.clickhouse.query', new=query),
            testclient.TestClient(self.test_app) as client,
        ):
            response = client.post(self._BLOCK, json={'reason': 'Rolled back'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['blocked'])
        self.assertEqual(query.await_args.args[1]['tag'], 'v3.32.2')

    def test_block_unknown_tag_is_404(self) -> None:
        self.mock_db.execute = self._dispatch(release_found=False)
        with (
            mock.patch(
                f'{_MODULE}.clickhouse.query',
                new=mock.AsyncMock(return_value=[]),
            ),
            testclient.TestClient(self.test_app) as client,
        ):
            response = client.post(self._BLOCK, json={'reason': 'Rolled back'})
        self.assertEqual(response.status_code, 404)
        self.assertIn('No release found', response.json()['detail'])

    def test_unblock_resolves_every_open_blocker(self) -> None:
        """One bit meant "make this shippable" -- so every blocker goes."""
        self.mock_db.execute = self._dispatch(
            resolved=[
                {'blocker': self._blocker(status='resolved')},
                {
                    'blocker': self._blocker(
                        blocker_id='blk2',
                        blocker_type='qa',
                        status='resolved',
                    )
                },
            ]
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.delete(self._BLOCK)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertFalse(data['blocked'])
        self.assertIsNone(data['blocked_reason'])
        # One bulk resolve, not one write per blocker -- and it must not
        # target a single blocker: the empty id is the "all open" match.
        writes = [
            call.args[1]
            for call in self.mock_db.execute.await_args_list
            if "SET b.status = 'resolved'" in call.args[0]
        ]
        self.assertEqual(1, len(writes))
        self.assertEqual('', writes[0]['blocker_id'])

    def test_unblock_unknown_tag_is_404(self) -> None:
        self.mock_db.execute = self._dispatch(release_found=False)
        with testclient.TestClient(self.test_app) as client:
            response = client.delete(self._BLOCK)
        self.assertEqual(response.status_code, 404)

    def test_deploy_of_a_blocked_release_is_409_with_the_reason(self) -> None:
        self.mock_db.execute = mock.AsyncMock(
            return_value=self._open_blocker_rows()
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                self._BASE,
                json={
                    'action': 'deploy',
                    'environment': 'production',
                    'committish': '1a9c610',
                    'ref_label': 'v3.32.2',
                },
            )
        self.assertEqual(response.status_code, 409)
        detail = response.json()['detail']
        self.assertIn("Release 'v3.32.2' is blocked", detail)
        self.assertIn('[manual] Regression in checkout', detail)

    def test_the_409_enumerates_every_open_blocker(self) -> None:
        self.mock_db.execute = mock.AsyncMock(
            return_value=self._open_blocker_rows(
                descriptions=('Regression in checkout', 'QA tests missing')
            )
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                self._BASE,
                json={
                    'action': 'deploy',
                    'environment': 'production',
                    'committish': '1a9c610',
                    'ref_label': 'v3.32.2',
                },
            )
        self.assertEqual(response.status_code, 409)
        detail = response.json()['detail']
        self.assertIn('Regression in checkout', detail)
        self.assertIn('QA tests missing', detail)

    def test_promote_of_a_blocked_release_is_409(self) -> None:
        self.mock_db.execute = mock.AsyncMock(
            return_value=self._open_blocker_rows()
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                self._BASE,
                json={
                    'action': 'promote',
                    'from_environment': 'staging',
                    'to_environment': 'production',
                    'from_committish': '1a9c610',
                    'tag': 'v3.32.2',
                },
            )
        self.assertEqual(response.status_code, 409)
        self.assertIn('is blocked', response.json()['detail'])

    def test_release_history_reports_open_blockers(self) -> None:
        when = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        query = mock.AsyncMock(
            side_effect=[
                [
                    {
                        'name': 'v3.32.2',
                        'sha': 'sha3322',
                        'tagged_at': when,
                        'tagger_name': 'Rel Bot',
                        'url': '',
                        'recorded_at': when,
                    },
                    {
                        'name': 'v3.32.1',
                        'sha': 'sha3321',
                        'tagged_at': when,
                        'tagger_name': 'Rel Bot',
                        'url': '',
                        'recorded_at': when,
                    },
                ],
                [],  # ci_status lookup
            ]
        )

        def _execute(
            statement: str, params: typing.Any, columns: typing.Any
        ) -> list[dict[str, typing.Any]]:
            del params, columns
            if 'BLOCKED_BY' in statement:
                return [
                    {'tag': 'v3.32.2', 'blocker': self._blocker()},
                ]
            return [
                {
                    'release': json.dumps(
                        {
                            'tag': 'v3.32.2',
                            'title': 'Release 3.32.2',
                            'created_by': 'gr',
                        }
                    )
                }
            ]

        self.mock_db.execute = mock.AsyncMock(side_effect=_execute)
        with (
            mock.patch(f'{_MODULE}.clickhouse.query', new=query),
            testclient.TestClient(self.test_app) as client,
        ):
            response = client.get(f'{self._BASE}/release-history')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data[0]['tag'], 'v3.32.2')
        self.assertTrue(data[0]['blocked'])
        self.assertEqual(data[0]['blocked_reason'], 'Regression in checkout')
        self.assertEqual(data[0]['blocked_by'], 'admin@example.com')
        self.assertIsNotNone(data[0]['blocked_at'])
        self.assertEqual(['manual'], [b['type'] for b in data[0]['blockers']])
        # A tag with no open blocker is not blocked.
        self.assertFalse(data[1]['blocked'])
        self.assertEqual([], data[1]['blockers'])

    def test_release_history_includes_release_without_synced_tag(
        self,
    ) -> None:
        """A ``Release`` node whose tag never reached the repository.

        A promote creates the node before dispatching the build; when
        that build fails, the ``build-failure`` blocker hangs off a tag
        ClickHouse has never synced.  The history used to be driven by
        the synced tags alone, so the blocked release -- the one thing
        the operator has to act on -- was the one thing it could not
        show.
        """
        when = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        query = mock.AsyncMock(
            side_effect=[
                [
                    {
                        'name': '2.8.6',
                        'sha': 'd3fe0505aa6a2896ba29b96151f89c12d88c2542',
                        'tagged_at': when,
                        'tagger_name': 'Rel Bot',
                        'url': 'https://gh/releases/tag/2.8.6',
                        'recorded_at': when,
                    },
                ],
                [],  # ci_status lookup
            ]
        )

        def _execute(
            statement: str, params: typing.Any, columns: typing.Any
        ) -> list[dict[str, typing.Any]]:
            del params, columns
            if 'BLOCKED_BY' in statement:
                return [
                    {
                        'tag': '2.9.0',
                        'blocker': self._blocker(
                            blocker_type='build-failure',
                            description='Release build reported failure',
                            created_by='deploybee',
                        ),
                    },
                ]
            return [
                {
                    'release': json.dumps(
                        {
                            'tag': '2.8.6',
                            'committish': 'd3fe050',
                            'title': 'Release 2.8.6',
                            'created_by': 'gr',
                        }
                    )
                },
                {
                    'release': json.dumps(
                        {
                            'tag': '2.9.0',
                            'committish': '28ae5f2',
                            'title': '2.9.0',
                            'created_by': 'deploybee',
                            'created_at': '2026-01-02T00:00:00+00:00',
                        }
                    )
                },
            ]

        self.mock_db.execute = mock.AsyncMock(side_effect=_execute)
        with (
            mock.patch(f'{_MODULE}.clickhouse.query', new=query),
            testclient.TestClient(self.test_app) as client,
        ):
            response = client.get(f'{self._BASE}/release-history')
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        # The unsynced release leads because it is the newest.
        self.assertEqual(['2.9.0', '2.8.6'], [e['tag'] for e in data])
        unsynced = data[0]
        self.assertFalse(unsynced['tag_synced'])
        self.assertEqual(unsynced['sha'], '28ae5f2')
        self.assertEqual(unsynced['short_sha'], '28ae5f2')
        self.assertTrue(unsynced['published_at'].startswith('2026-01-02T'))
        self.assertIsNone(unsynced['tag_url'])
        self.assertEqual(unsynced['title'], '2.9.0')
        self.assertTrue(unsynced['blocked'])
        self.assertEqual(
            ['build-failure'], [b['type'] for b in unsynced['blockers']]
        )
        self.assertEqual(
            unsynced['blocked_reason'], 'Release build reported failure'
        )
        synced = data[1]
        self.assertTrue(synced['tag_synced'])
        self.assertEqual(synced['tag_url'], 'https://gh/releases/tag/2.8.6')
        self.assertFalse(synced['blocked'])

    def test_release_history_old_unsynced_release_sorts_by_its_age(
        self,
    ) -> None:
        """An old ``Release`` node with no synced tag does not lead.

        Legacy nodes (``saml``, ``0.26.0``) with no ``tags`` row went to
        the top of every history, above the current release.
        """
        when = datetime.datetime(2026, 11, 4, tzinfo=datetime.UTC)
        query = mock.AsyncMock(
            side_effect=[
                [
                    {
                        'name': '2.43.0',
                        'sha': 'e42e585aa6a2896ba29b96151f89c12d88c2542',
                        'tagged_at': when,
                        'tagger_name': 'Rel Bot',
                        'url': '',
                        'recorded_at': when,
                    },
                ],
                [],  # ci_status lookup
            ]
        )

        def _execute(
            statement: str, params: typing.Any, columns: typing.Any
        ) -> list[dict[str, typing.Any]]:
            del params, columns
            if 'BLOCKED_BY' in statement:
                return []
            return [
                {
                    'release': json.dumps(
                        {
                            'tag': tag,
                            'committish': '',
                            'title': tag,
                            'created_at': created_at,
                        }
                    )
                }
                for tag, created_at in (
                    ('saml', '2024-10-01T00:00:00+00:00'),
                    ('0.26.0', '2025-10-01T00:00:00+00:00'),
                )
            ]

        self.mock_db.execute = mock.AsyncMock(side_effect=_execute)
        with (
            mock.patch(f'{_MODULE}.clickhouse.query', new=query),
            testclient.TestClient(self.test_app) as client,
        ):
            response = client.get(f'{self._BASE}/release-history')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            ['2.43.0', '0.26.0', 'saml'], [e['tag'] for e in response.json()]
        )

    def test_release_history_limit_keeps_the_newest_synced_release(
        self,
    ) -> None:
        """``limit`` cannot push the current release out of the response.

        Unsynced releases rank first, so a project with ``limit`` or
        more of them would fill the whole response and ``ReleasesTab``
        -- which shows the newest synced release as current -- would
        find none.  The newest synced release takes the last slot
        instead of the lowest-ranked unsynced one.
        """
        when = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        query = mock.AsyncMock(
            side_effect=[
                [
                    {
                        'name': 'v1.0.0',
                        'sha': 'd3fe0505aa6a2896ba29b96151f89c12d88c2542',
                        'tagged_at': when,
                        'tagger_name': 'Rel Bot',
                        'url': 'https://gh/releases/tag/v1.0.0',
                        'recorded_at': when,
                    },
                ],
                [],  # ci_status lookup
            ]
        )

        def _execute(
            statement: str, params: typing.Any, columns: typing.Any
        ) -> list[dict[str, typing.Any]]:
            del params, columns
            if 'BLOCKED_BY' in statement:
                return []
            return [
                {
                    'release': json.dumps(
                        {
                            'tag': tag,
                            'committish': sha,
                            'title': tag,
                            'created_by': 'deploybee',
                            'created_at': '2026-01-02T00:00:00+00:00',
                        }
                    )
                }
                for tag, sha in (
                    ('v1.0.0', 'd3fe050'),
                    ('v2.0.0', '28ae5f2'),
                    ('v3.0.0', '9b1c4e7'),
                )
            ]

        self.mock_db.execute = mock.AsyncMock(side_effect=_execute)
        with (
            mock.patch(f'{_MODULE}.clickhouse.query', new=query),
            testclient.TestClient(self.test_app) as client,
        ):
            response = client.get(f'{self._BASE}/release-history?limit=2')
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        # v2.0.0, the lowest-ranked unsynced release, gives up its slot.
        self.assertEqual(['v3.0.0', 'v1.0.0'], [e['tag'] for e in data])
        self.assertEqual([False, True], [e['tag_synced'] for e in data])


class ReleaseBlockerTestCase(ProjectDeploymentsTestCase):
    """The blocker endpoints: add, list, update, resolve, delete."""

    _BASE = '/organizations/myorg/projects/proj1/deployments'
    _BLOCKERS = f'{_BASE}/releases/v3.32.2/blockers'

    _blocker = staticmethod(ReleaseBlockTestCase._blocker)

    def test_add_records_the_type_and_description(self) -> None:
        captured: dict[str, typing.Any] = {}

        def _execute(
            query: str, params: typing.Any, columns: typing.Any
        ) -> list[dict[str, typing.Any]]:
            del columns
            if 'CREATE (r)-[:BLOCKED_BY]' in query:
                captured.update(params)
                return [
                    {
                        'blocker': self._blocker(
                            blocker_type='product-review',
                            description='Product has not signed off',
                        )
                    }
                ]
            if 'RETURN r.id AS rid' in query:
                return [{'rid': 'r1'}]
            return []

        self.mock_db.execute = mock.AsyncMock(side_effect=_execute)
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                self._BLOCKERS,
                json={
                    'type': 'product-review',
                    'description': 'Product has not signed off',
                },
            )
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual('product-review', data['type'])
        self.assertEqual('open', data['status'])
        self.assertEqual('product-review', captured['type'])
        # Everything filed by hand blocks the commit, not just the tag.
        self.assertEqual('commit', captured['scope'])

    def test_add_rejects_an_unknown_type(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                self._BLOCKERS,
                json={'type': 'vibes', 'description': 'no'},
            )
        self.assertEqual(response.status_code, 422)

    def test_external_ref_makes_creation_idempotent(self) -> None:
        """A process re-filing its blocker updates, never stacks."""
        creates = 0
        lookups: list[str] = []

        def _execute(
            query: str, params: typing.Any, columns: typing.Any
        ) -> list[dict[str, typing.Any]]:
            nonlocal creates
            del columns
            if 'CREATE (r)-[:BLOCKED_BY]' in query:
                creates += 1
                return [{'blocker': self._blocker()}]
            if 'SET b.type = COALESCE' in query:
                return [
                    {
                        'blocker': self._blocker(
                            blocker_id='blk-existing',
                            description=params['description'],
                            external_ref='ci:run/42',
                        )
                    }
                ]
            if 'MATCH (r)-[:BLOCKED_BY]->(b:Blocker)' in query:
                lookups.append(params['external_ref'])
                return [
                    {
                        'blocker': self._blocker(
                            blocker_id='blk-existing',
                            external_ref='ci:run/42',
                        )
                    }
                ]
            if 'RETURN r.id AS rid' in query:
                return [{'rid': 'r1'}]
            return []

        self.mock_db.execute = mock.AsyncMock(side_effect=_execute)
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                self._BLOCKERS,
                json={
                    'type': 'build-failure',
                    'description': 'Build 42 failed again',
                    'external_ref': 'ci:run/42',
                },
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(0, creates)
        self.assertEqual(['ci:run/42'], lookups)
        self.assertEqual('blk-existing', response.json()['id'])

    def test_list_filters_by_external_ref(self) -> None:
        captured: dict[str, typing.Any] = {}

        def _execute(
            query: str, params: typing.Any, columns: typing.Any
        ) -> list[dict[str, typing.Any]]:
            del columns
            if 'MATCH (r)-[:BLOCKED_BY]->(b:Blocker)' in query:
                captured.update(params)
                return [{'blocker': self._blocker(external_ref='ci:run/42')}]
            return []

        self.mock_db.execute = mock.AsyncMock(side_effect=_execute)
        with testclient.TestClient(self.test_app) as client:
            response = client.get(
                self._BLOCKERS,
                params={'status': 'open', 'external_ref': 'ci:run/42'},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual('ci:run/42', captured['external_ref'])
        self.assertEqual('open', captured['status'])
        self.assertEqual(1, len(response.json()))

    def test_resolve_records_who_and_the_note(self) -> None:
        captured: dict[str, typing.Any] = {}

        def _execute(
            query: str, params: typing.Any, columns: typing.Any
        ) -> list[dict[str, typing.Any]]:
            del columns
            if "SET b.status = 'resolved'" in query:
                captured.update(params)
                return [
                    {
                        'blocker': self._blocker(
                            status='resolved',
                            resolved_by='admin@example.com',
                            resolved_at='2026-01-04T00:00:00+00:00',
                            resolution_note='Product signed off',
                        )
                    }
                ]
            return []

        self.mock_db.execute = mock.AsyncMock(side_effect=_execute)
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                f'{self._BLOCKERS}/blk1/resolve',
                json={'resolution_note': 'Product signed off'},
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual('resolved', data['status'])
        self.assertEqual('admin@example.com', data['resolved_by'])
        self.assertEqual('Product signed off', data['resolution_note'])
        self.assertEqual('blk1', captured['blocker_id'])
        self.assertEqual('admin@example.com', captured['resolved_by'])

    def test_resolving_twice_is_not_an_error(self) -> None:
        def _execute(
            query: str, params: typing.Any, columns: typing.Any
        ) -> list[dict[str, typing.Any]]:
            del params, columns
            if "SET b.status = 'resolved'" in query:
                return []
            if 'MATCH (r)-[:BLOCKED_BY]->(b:Blocker {{id: {blocker_id}}})' in (
                query
            ):
                return [{'blocker': self._blocker(status='resolved')}]
            return []

        self.mock_db.execute = mock.AsyncMock(side_effect=_execute)
        with testclient.TestClient(self.test_app) as client:
            response = client.post(f'{self._BLOCKERS}/blk1/resolve', json={})
        self.assertEqual(response.status_code, 200)
        self.assertEqual('resolved', response.json()['status'])

    def test_resolving_an_unknown_blocker_is_404(self) -> None:
        self.mock_db.execute = mock.AsyncMock(return_value=[])
        with testclient.TestClient(self.test_app) as client:
            response = client.post(f'{self._BLOCKERS}/nope/resolve', json={})
        self.assertEqual(response.status_code, 404)

    def test_update_changes_the_type_and_wording(self) -> None:
        self.mock_db.execute = mock.AsyncMock(
            return_value=[
                {'blocker': self._blocker(blocker_type='qa', description='x')}
            ]
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.patch(
                f'{self._BLOCKERS}/blk1',
                json={'type': 'qa', 'description': 'x'},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual('qa', response.json()['type'])

    def test_delete_requires_an_administrator(self) -> None:
        self.test_user.is_admin = False
        self.mock_db.execute = mock.AsyncMock(
            return_value=[{'blocker': self._blocker()}]
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.delete(f'{self._BLOCKERS}/blk1')
        self.assertEqual(response.status_code, 403)
        self.assertIn('resolve it instead', response.json()['detail'])

    def test_delete_removes_the_blocker_for_an_administrator(self) -> None:
        deleted: list[str] = []

        def _execute(
            query: str, params: typing.Any, columns: typing.Any
        ) -> list[dict[str, typing.Any]]:
            del columns
            if 'DETACH DELETE b' in query:
                deleted.append(params['blocker_id'])
                return []
            if 'MATCH (r)-[:BLOCKED_BY]->(b:Blocker {{id: {blocker_id}}})' in (
                query
            ):
                return [{'blocker': self._blocker()}]
            return []

        self.mock_db.execute = mock.AsyncMock(side_effect=_execute)
        with testclient.TestClient(self.test_app) as client:
            response = client.delete(f'{self._BLOCKERS}/blk1')
        self.assertEqual(response.status_code, 204)
        self.assertEqual(['blk1'], deleted)


class ResolveTagFormatsTestCase(unittest.IsolatedAsyncioTestCase):
    """Unit tests for the ``_resolve_tag_formats`` cascade helper."""

    @staticmethod
    def _db(
        org_formats: typing.Any,
        pt_formats: typing.Any,
        project_formats: typing.Any = None,
    ) -> mock.AsyncMock:
        db = mock.AsyncMock(spec=graph.Graph)
        db.execute = mock.AsyncMock(
            return_value=[
                {
                    'org_formats': org_formats,
                    'pt_formats': pt_formats,
                    'project_formats': project_formats,
                }
            ]
        )
        return db

    async def test_project_overrides_project_type_and_org(self) -> None:
        db = self._db(
            org_formats=[{'label': 'Org', 'pattern': 'a'}],
            pt_formats=[[{'label': 'PT', 'pattern': 'b'}]],
            project_formats=[{'label': 'Proj', 'pattern': 'c'}],
        )
        result = await project_deployments._resolve_tag_formats(
            db, 'org', 'pid'
        )
        self.assertEqual([f.label for f in result], ['Proj'])

    async def test_empty_project_formats_inherit_project_type(self) -> None:
        db = self._db(
            org_formats=[{'label': 'Org', 'pattern': 'a'}],
            pt_formats=[[{'label': 'PT', 'pattern': 'b'}]],
            project_formats=[],
        )
        result = await project_deployments._resolve_tag_formats(
            db, 'org', 'pid'
        )
        self.assertEqual([f.label for f in result], ['PT'])

    async def test_exclude_project_gives_inherited(self) -> None:
        db = self._db(
            org_formats=None,
            pt_formats=[[{'label': 'PT', 'pattern': 'b'}]],
            project_formats=[{'label': 'Proj', 'pattern': 'c'}],
        )
        result = await project_deployments._resolve_tag_formats(
            db, 'org', 'pid', include_project=False
        )
        self.assertEqual([f.label for f in result], ['PT'])

    async def test_all_malformed_project_formats_inherit(self) -> None:
        db = self._db(
            org_formats=[{'label': 'Org', 'pattern': 'a'}],
            pt_formats=[[]],
            project_formats=[{'oops': 1}],
        )
        result = await project_deployments._resolve_tag_formats(
            db, 'org', 'pid'
        )
        self.assertEqual([f.label for f in result], ['Org'])

    async def test_project_type_overrides_org(self) -> None:
        db = self._db(
            org_formats=[{'label': 'Org', 'pattern': 'a'}],
            pt_formats=[[{'label': 'PT', 'pattern': 'b'}]],
        )
        result = await project_deployments._resolve_tag_formats(
            db, 'org', 'pid'
        )
        self.assertEqual([f.label for f in result], ['PT'])

    async def test_falls_back_to_org_when_no_project_type_formats(
        self,
    ) -> None:
        db = self._db(
            org_formats=[{'label': 'Org', 'pattern': 'a'}],
            pt_formats=[[]],
        )
        result = await project_deployments._resolve_tag_formats(
            db, 'org', 'pid'
        )
        self.assertEqual([f.label for f in result], ['Org'])

    async def test_empty_when_neither_configured(self) -> None:
        db = self._db(org_formats=None, pt_formats=[])
        result = await project_deployments._resolve_tag_formats(
            db, 'org', 'pid'
        )
        self.assertEqual(result, [])

    async def test_unions_multiple_project_types(self) -> None:
        db = self._db(
            org_formats=[{'label': 'Org', 'pattern': 'a'}],
            pt_formats=[
                [{'label': 'A', 'pattern': 'a'}],
                [{'label': 'B', 'pattern': 'b'}],
            ],
        )
        result = await project_deployments._resolve_tag_formats(
            db, 'org', 'pid'
        )
        self.assertEqual({f.label for f in result}, {'A', 'B'})

    async def test_lookup_failure_returns_empty(self) -> None:
        db = mock.AsyncMock(spec=graph.Graph)
        db.execute = mock.AsyncMock(side_effect=RuntimeError('boom'))
        result = await project_deployments._resolve_tag_formats(
            db, 'org', 'pid'
        )
        self.assertEqual(result, [])

    async def test_skips_malformed_stored_format(self) -> None:
        db = self._db(
            org_formats=None,
            pt_formats=[[{'label': 'Good', 'pattern': 'a'}, {'oops': 1}]],
        )
        result = await project_deployments._resolve_tag_formats(
            db, 'org', 'pid'
        )
        self.assertEqual([f.label for f in result], ['Good'])

    async def test_falls_back_to_org_when_project_type_all_malformed(
        self,
    ) -> None:
        db = self._db(
            org_formats=[{'label': 'Org', 'pattern': 'a'}],
            pt_formats=[[{'oops': 1}]],
        )
        result = await project_deployments._resolve_tag_formats(
            db, 'org', 'pid'
        )
        self.assertEqual([f.label for f in result], ['Org'])


class ExistingTagForCommittishTestCase(unittest.IsolatedAsyncioTestCase):
    """Unit tests for the ``_existing_tag_for_committish`` reconcile helper."""

    @staticmethod
    def _db(rows: list[dict[str, typing.Any]]) -> mock.AsyncMock:
        db = mock.AsyncMock(spec=graph.Graph)
        db.execute = mock.AsyncMock(return_value=rows)
        return db

    async def test_returns_none_when_no_tagged_release(self) -> None:
        db = self._db([])
        result = await project_deployments._existing_tag_for_committish(
            db, project_id='pid', committish='deadbeef'
        )
        self.assertIsNone(result)

    async def test_returns_single_tag(self) -> None:
        db = self._db([{'tag': 'v1.0.0'}])
        result = await project_deployments._existing_tag_for_committish(
            db, project_id='pid', committish='deadbeef'
        )
        self.assertEqual(result, 'v1.0.0')

    async def test_deduplicates_repeated_tag(self) -> None:
        db = self._db([{'tag': 'v1.0.0'}, {'tag': 'v1.0.0'}])
        result = await project_deployments._existing_tag_for_committish(
            db, project_id='pid', committish='deadbeef'
        )
        self.assertEqual(result, 'v1.0.0')

    async def test_raises_when_commit_has_multiple_tags(self) -> None:
        db = self._db([{'tag': 'v1.0.0'}, {'tag': 'v2.0.0'}])
        with self.assertRaises(ValueError):
            await project_deployments._existing_tag_for_committish(
                db, project_id='pid', committish='deadbeef'
            )

    async def test_prefers_the_exact_committish_match(self) -> None:
        """IMBI-41: one Release holds the commit, one was promoted from it.

        The Release whose own committish is the commit wins over the one
        that only carries it as ``promoted_committish``.
        """
        db = self._db(
            [
                {'tag': 'v1.0.0', 'exact': True},
                {'tag': 'v1.1.0', 'exact': False},
            ]
        )
        result = await project_deployments._existing_tag_for_committish(
            db, project_id='pid', committish='deadbeef'
        )
        self.assertEqual(result, 'v1.0.0')

    async def test_raises_when_exact_matches_disagree(self) -> None:
        db = self._db(
            [
                {'tag': 'v1.0.0', 'exact': True},
                {'tag': 'v2.0.0', 'exact': True},
            ]
        )
        with self.assertRaises(ValueError):
            await project_deployments._existing_tag_for_committish(
                db, project_id='pid', committish='deadbeef'
            )

    async def test_matches_the_promoted_committish(self) -> None:
        """A promote heals the node onto the version-bump commit.

        The testing deployments that preceded it still resync carrying
        the promoted commit, so the lookup has to consider both.
        """
        db = self._db([{'tag': 'v1.0.0'}])
        await project_deployments._existing_tag_for_committish(
            db, project_id='pid', committish='deadbeef'
        )
        self.assertIn(
            'r.promoted_committish = {committish}',
            db.execute.await_args.args[0],
        )


class AdoptUntaggedReleaseTestCase(unittest.IsolatedAsyncioTestCase):
    """The promote tags the node already holding the commit's history."""

    @staticmethod
    def _db(*results: list[dict[str, typing.Any]]) -> mock.AsyncMock:
        db = support.lock_on_execute(mock.AsyncMock(spec=graph.Graph))
        db.execute = mock.AsyncMock(side_effect=list(results))
        return db

    async def test_tags_the_untagged_release_for_the_commit(self) -> None:
        db = self._db(
            [{'id': 'rel-1', 'untagged': True}],
            [{'id': 'rel-1'}],  # adopt
            [{'id': 'rel-1'}],  # clear an idle promote
        )
        result = await project_deployments._adopt_untagged_release(
            db, project_id='pid', committish='1A9C610FFFF', tag='v1.0.0'
        )
        self.assertEqual(result, 'rel-1')
        # The probe and the write share the lock of every Release write.
        self.assertEqual(
            releases.release_lock_key('pid'), db.locked.await_args.args[0]
        )
        # Normalized, because the untagged node was keyed on the short
        # form when the resync created it.
        self.assertEqual(
            db.execute.await_args_list[0].args[1]['committish'], '1a9c610'
        )
        query, params, _ = db.execute.await_args_list[1].args
        self.assertIn('SET r.tag', query)
        self.assertEqual(params['release_id'], 'rel-1')
        self.assertEqual(params['tag'], 'v1.0.0')

    async def test_skips_when_a_release_already_carries_the_tag(self) -> None:
        db = self._db(
            [
                {'id': 'rel-1', 'untagged': True},
                {'id': 'rel-existing', 'untagged': False},
            ]
        )
        result = await project_deployments._adopt_untagged_release(
            db, project_id='pid', committish='1a9c610', tag='v1.0.0'
        )
        self.assertIsNone(result)
        self.assertEqual(db.execute.await_count, 1)

    async def test_returns_none_when_nothing_to_adopt(self) -> None:
        db = self._db([])
        result = await project_deployments._adopt_untagged_release(
            db, project_id='pid', committish='1a9c610', tag='v1.0.0'
        )
        self.assertIsNone(result)

    async def test_skips_when_several_untagged_nodes_share_the_commit(
        self,
    ) -> None:
        """Tagging every match would create the duplicate we avoid."""
        db = self._db(
            [
                {'id': 'rel-1', 'untagged': True},
                {'id': 'rel-2', 'untagged': True},
            ]
        )
        with self.assertLogs('imbi.api.endpoints', level='WARNING') as logs:
            result = await project_deployments._adopt_untagged_release(
                db, project_id='pid', committish='1a9c610', tag='v1.0.0'
            )
        self.assertIsNone(result)
        self.assertEqual(db.execute.await_count, 1)
        self.assertTrue(
            any('Not adopting' in line for line in logs.output),
        )


class ClaimReleaseTagTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_rejects_a_blank_tag(self) -> None:
        execute = mock.AsyncMock()
        for tag in ('', '   '):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                await releases.claim_release_tag(
                    execute, project_id='pid', tag=tag, committish='1a9c610'
                )
        execute.assert_not_awaited()


class AdoptUntaggedReleaseConcurrencyTestCase(
    unittest.IsolatedAsyncioTestCase
):
    """Adoption against the real graph, racing a tagged upsert (#1402)."""

    async def asyncSetUp(self) -> None:
        self.project_id = f'proj-{uuid.uuid4().hex[:10]}'
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self.graph.close)
        await self.graph.execute(
            """
            CREATE (p:Project {{id: {project}}}),
                   (p)-[:HAS_RELEASE]->(:Release {{id: {rid},
                       committish: '1a9c610', title: 'x'}})
            RETURN 1 AS ok
            """,
            {'project': self.project_id, 'rid': f'{self.project_id}-u'},
            ['ok'],
        )
        self.addAsyncCleanup(self._cleanup)

    async def _cleanup(self) -> None:
        await self.graph.execute(
            """
            MATCH (p:Project {{id: {project}}})
            OPTIONAL MATCH (p)-[:HAS_RELEASE]->(r:Release)
            DETACH DELETE r, p
            RETURN 1 AS ok
            """,
            {'project': self.project_id},
            ['ok'],
        )

    async def test_adopts_a_release_whose_tag_is_empty(self) -> None:
        """An older writer stored '' as the tag; that is untagged.

        Read as tagged, it was not adopted, and the upsert then made a
        second node for the tag.
        """
        await self.graph.execute(
            "MATCH (r:Release {{id: {rid}}}) SET r.tag = '' RETURN 1 AS ok",
            {'rid': f'{self.project_id}-u'},
            ['ok'],
        )
        self.assertEqual(
            f'{self.project_id}-u',
            await project_deployments._adopt_untagged_release(
                self.graph,
                project_id=self.project_id,
                committish='1a9c610',
                tag='v1.0.0',
            ),
        )
        rows = await self.graph.execute(
            """
            MATCH (:Project {{id: {project}}})-[:HAS_RELEASE]->(r:Release)
            RETURN r.tag AS tag
            """,
            {'project': self.project_id},
            ['tag'],
        )
        self.assertEqual(
            ['v1.0.0'], [graph.parse_agtype(r['tag']) for r in rows]
        )

    async def test_keeps_the_state_of_a_promote_in_flight(self) -> None:
        """Cleared, a second promote of the tag could claim it mid-build."""
        rid = f'{self.project_id}-u'
        await self.graph.execute(
            'MATCH (r:Release {{id: {rid}}})'
            " SET r.promote_status = 'building', r.promote_owner = 'a',"
            ' r.promote_at = {at} RETURN 1 AS ok',
            {'rid': rid, 'at': release_promote_service.now_iso()},
            ['ok'],
        )
        self.assertEqual(
            rid,
            await project_deployments._adopt_untagged_release(
                self.graph,
                project_id=self.project_id,
                committish='1a9c610',
                tag='v1.0.0',
            ),
        )
        rows = await self.graph.execute(
            'MATCH (r:Release {{id: {rid}}})'
            ' RETURN r.promote_owner AS owner, r.promote_status AS status',
            {'rid': rid},
            ['owner', 'status'],
        )
        self.assertEqual(
            ['a', 'building'],
            [graph.parse_agtype(rows[0][k]) for k in ('owner', 'status')],
        )

    async def test_waits_for_a_tagged_upsert_and_does_not_duplicate(
        self,
    ) -> None:
        """A tagged upsert holding the lock makes adoption wait.

        Without the lock the adoption probes, finds no Release with the
        tag, and tags the untagged node while the upsert writes a tagged
        node of its own: two Releases for one tag.
        """

        async def upsert_while_adoption_waits(
            execute: graph.CypherExecute,
            conn: psycopg.AsyncConnection[typing.Any],
        ) -> asyncio.Task[str | None]:
            adoption = asyncio.create_task(
                project_deployments._adopt_untagged_release(
                    self.graph,
                    project_id=self.project_id,
                    committish='1a9c610',
                    tag='v1.0.0',
                )
            )
            await support.until_blocked_by(self.graph.pool, conn)
            await execute(
                """
                MATCH (p:Project {{id: {project}}})
                CREATE (p)-[:HAS_RELEASE]->(:Release {{id: {rid},
                    tag: 'v1.0.0', committish: 'bump123', title: 'x'}})
                RETURN 1 AS ok
                """,
                {'project': self.project_id, 'rid': f'{self.project_id}-t'},
                ['ok'],
            )
            return adoption

        adoption = await self.graph.locked_with_connection(
            releases.release_lock_key(self.project_id),
            upsert_while_adoption_waits,
        )
        self.assertIsNone(await adoption)
        rows = await self.graph.execute(
            """
            MATCH (:Project {{id: {project}}})-[:HAS_RELEASE]->(r:Release)
            WHERE r.tag = 'v1.0.0'
            RETURN r.id AS id
            """,
            {'project': self.project_id},
            ['id'],
        )
        self.assertEqual(1, len(rows))


class ReleaseCommittishHealTestCase(unittest.IsolatedAsyncioTestCase):
    """The heal keeps the commit it moves away from."""

    async def test_preserves_the_promoted_committish(self) -> None:
        db = mock.AsyncMock(spec=graph.Graph)
        db.execute = mock.AsyncMock(return_value=[])
        await project_deployments._set_release_committish(
            db, release_id='rel-1', committish='bump123'
        )
        query = db.execute.await_args.args[0]
        self.assertIn(
            'r.promoted_committish = COALESCE(\n            '
            'r.promoted_committish, r.committish)',
            query,
        )
        self.assertIn('r.committish = {committish}', query)


class ReleaseCommittishGuardedHealTestCase(unittest.IsolatedAsyncioTestCase):
    """The reconcile heal lands only on the committish it read."""

    async def _heal(self, expected: str | None) -> dict[str, typing.Any]:
        db = mock.AsyncMock(spec=graph.Graph)
        db.execute = mock.AsyncMock(return_value=[])
        await project_deployments._set_release_committish_if_unchanged(
            db,
            release_id='rel-1',
            committish='bump123',
            expected_committish=expected,
        )
        query, params = db.execute.await_args.args[:2]
        self.assertIn(
            "WHERE COALESCE(r.committish, '') = {expected_committish}",
            query,
        )
        self.assertIn(
            'r.promoted_committish = COALESCE(\n            '
            'r.promoted_committish, r.committish)',
            query,
        )
        self.assertIn('r.committish = {committish}', query)
        return typing.cast('dict[str, typing.Any]', params)

    async def test_guards_on_the_committish_that_was_read(self) -> None:
        params = await self._heal('28ae5f2')
        self.assertEqual('28ae5f2', params['expected_committish'])
        self.assertEqual('bump123', params['committish'])

    async def test_a_missing_committish_matches_an_empty_read(self) -> None:
        params = await self._heal(None)
        self.assertEqual('', params['expected_committish'])


class ReleaseCommittishReconcileTestCase(unittest.IsolatedAsyncioTestCase):
    """The full commit sync points tagged nodes at their synced sha.

    A tag re-promoted from a new commit after its first build failed
    keeps the first promote's commit on the node, and no resync rewrites
    it; the ``tags`` table is the one place that knows where the tag
    really points.
    """

    def setUp(self) -> None:
        self.tag_rows: list[dict[str, typing.Any]] = []
        self.nodes: dict[str, dict[str, typing.Any]] = {}
        self.query = mock.AsyncMock(side_effect=lambda *_: self.tag_rows)
        self.by_tag = mock.AsyncMock(side_effect=lambda *_: self.nodes)
        for target, replacement in (
            ('clickhouse.query', self.query),
            ('_release_nodes_by_tag', self.by_tag),
        ):
            patcher = mock.patch(f'{_MODULE}.{target}', new=replacement)
            self.addCleanup(patcher.stop)
            patcher.start()
        self.db = mock.AsyncMock()
        self.db.execute = mock.AsyncMock(return_value=[])

    async def _reconcile(self) -> int:
        return await project_deployments.reconcile_release_committishes(
            self.db, org_slug='octo', project_id='p1'
        )

    def _writes(self) -> list[dict[str, typing.Any]]:
        return [
            call.args[1]
            for call in self.db.execute.await_args_list
            if 'r.committish = {committish}' in call.args[0]
        ]

    async def test_heals_a_node_whose_tag_moved(self) -> None:
        self.tag_rows = [{'name': '2.9.0', 'sha': 'a8507bb0123456'}]
        self.nodes = {'2.9.0': {'id': 'rel1', 'committish': '28ae5f2'}}
        self.assertEqual(1, await self._reconcile())
        writes = self._writes()
        self.assertEqual(1, len(writes))
        self.assertEqual('rel1', writes[0]['release_id'])
        self.assertEqual('a8507bb', writes[0]['committish'])
        # The heal is guarded on the committish the decision was made
        # from, so a node a promote moved in the meantime is left alone.
        self.assertEqual('28ae5f2', writes[0]['expected_committish'])

    async def test_an_agreeing_node_is_left_alone(self) -> None:
        self.tag_rows = [{'name': '2.9.0', 'sha': 'a8507bb0123456'}]
        self.nodes = {'2.9.0': {'id': 'rel1', 'committish': 'A8507BB'}}
        self.assertEqual(0, await self._reconcile())
        self.assertFalse(self._writes())

    async def test_a_node_with_no_committish_takes_the_tag(self) -> None:
        self.tag_rows = [{'name': '2.9.0', 'sha': 'a8507bb0123456'}]
        self.nodes = {'2.9.0': {'id': 'rel1'}}
        self.assertEqual(1, await self._reconcile())
        writes = self._writes()
        self.assertEqual('a8507bb', writes[0]['committish'])
        self.assertEqual('', writes[0]['expected_committish'])

    async def test_skips_tags_without_a_node_and_nodes_without_a_tag_row(
        self,
    ) -> None:
        """Nothing to heal on either side of the join."""
        self.tag_rows = [
            {'name': '2.8.0', 'sha': '1111111'},
            {'name': '2.9.0', 'sha': ''},
        ]
        self.nodes = {
            '2.9.0': {'id': 'rel1', 'committish': '28ae5f2'},
            '2.10.0': {'id': 'rel2', 'committish': '2222222'},
        }
        self.assertEqual(0, await self._reconcile())
        self.assertFalse(self._writes())

    async def test_no_synced_tags_reads_no_nodes(self) -> None:
        self.assertEqual(0, await self._reconcile())
        self.by_tag.assert_not_awaited()


class ReleaseAuthorTestCase(unittest.TestCase):
    """Who a release-history entry is attributed to."""

    @staticmethod
    def _author(
        tagger: str | None,
        created_by: str | None,
        commit: tuple[str | None, str | None] = (None, None),
    ) -> tuple[str | None, str | None]:
        from imbi.api.endpoints.project_deployments import (
            _CommitFacts,
            _release_author,
        )

        facts = _CommitFacts(
            ci_status='unknown', author=commit[0], author_email=commit[1]
        )
        return _release_author(tagger, created_by, facts)

    def test_annotated_tagger_wins(self) -> None:
        self.assertEqual(
            ('Gavin M. Roy', None), self._author('Gavin M. Roy', None)
        )

    def test_recorded_person_is_used_with_their_email(self) -> None:
        self.assertEqual(
            ('gavinr@aweber.com', 'gavinr@aweber.com'),
            self._author(None, 'gavinr@aweber.com'),
        )

    def test_worker_principal_is_never_the_author(self) -> None:
        # The reported break: a release the resync observed read as
        # "released by deployment-sync" -- a process, not a person.
        self.assertEqual(
            ('Gavin M. Roy', 'gavinr@aweber.com'),
            self._author(
                None, 'deployment-sync', ('Gavin M. Roy', 'gavinr@aweber.com')
            ),
        )
        for principal in ('commit-sync', 'maintenance', 'pr-sync', 'system'):
            self.assertEqual((None, None), self._author(None, principal))

    def test_falls_back_to_the_tagged_commits_author(self) -> None:
        self.assertEqual(
            ('Gavin M. Roy', 'gavinr@aweber.com'),
            self._author(None, None, ('Gavin M. Roy', 'gavinr@aweber.com')),
        )

    def test_nothing_known_is_none(self) -> None:
        self.assertEqual((None, None), self._author(None, None))


class ReleaseAuthorPrincipalTestCase(unittest.IsolatedAsyncioTestCase):
    """What ``created_by`` a remote release is stored under."""

    @staticmethod
    async def _principal(
        release: typing.Any, resolver: object = None
    ) -> str | None:
        from imbi.api.endpoints.project_deployments import _remote_principal

        if release is None:
            return None
        return await _remote_principal(
            release.author,
            release.author_subject,
            resolver,  # type: ignore[arg-type]
        )

    async def test_resolves_the_remote_subject_to_an_imbi_user(self) -> None:
        from imbi.common.plugins.base import RemoteRelease

        release = RemoteRelease(
            tag='2.21.0', author='gavinr', author_subject='175531'
        )
        resolver = mock.AsyncMock(return_value='gavinr@aweber.com')
        self.assertEqual(
            'gavinr@aweber.com', await self._principal(release, resolver)
        )
        resolver.assert_awaited_once_with('175531')

    async def test_falls_back_to_the_remote_login(self) -> None:
        from imbi.common.plugins.base import RemoteRelease

        release = RemoteRelease(
            tag='2.21.0', author='gavinr', author_subject='175531'
        )
        resolver = mock.AsyncMock(return_value=None)
        self.assertEqual('gavinr', await self._principal(release, resolver))

    async def test_resolver_failure_still_yields_the_login(self) -> None:
        from imbi.common.plugins.base import RemoteRelease

        release = RemoteRelease(
            tag='2.21.0', author='gavinr', author_subject='175531'
        )
        resolver = mock.AsyncMock(side_effect=RuntimeError('boom'))
        self.assertEqual('gavinr', await self._principal(release, resolver))

    async def test_no_release_is_none(self) -> None:
        self.assertIsNone(await self._principal(None))


def _http_status_error(status_code: int) -> httpx.HTTPStatusError:
    request = httpx.Request('GET', 'https://api.github.test/commits/x')
    return httpx.HTTPStatusError(
        f'HTTP {status_code}',
        request=request,
        response=httpx.Response(status_code, request=request),
    )


class ResolveRemoteTagsTestCase(unittest.IsolatedAsyncioTestCase):
    """The phase-3 tag lookup behind the dup-merge and orphan check."""

    def setUp(self) -> None:
        self.resolve_committish = mock.AsyncMock(
            return_value=mock.Mock(sha='27f2f81abcdef012345')
        )
        for target, replacement in (
            ('_resolve_and_context', mock.AsyncMock()),
            (
                '_handler',
                mock.Mock(
                    return_value=mock.Mock(
                        resolve_committish=self.resolve_committish
                    )
                ),
            ),
            ('_resolve_credentials', mock.Mock(return_value={})),
        ):
            patcher = mock.patch(f'{_MODULE}.{target}', replacement)
            self.addCleanup(patcher.stop)
            patcher.start()
        project_deployments._resolve_and_context.return_value = (
            mock.Mock(plugin_slug='github'),
            mock.Mock(environment_config=None),
            {},
        )

    async def _resolve(
        self, tags: list[str], probe: bool = False
    ) -> dict[str, str] | None:
        return await project_deployments.resolve_remote_tags(
            mock.AsyncMock(),
            org_slug='octo',
            project_id='p1',
            tags=tags,
            probe=probe,
        )

    async def test_resolves_each_tag_to_its_sha(self) -> None:
        result = await self._resolve(['1.0.0'])
        self.assertEqual({'1.0.0': '27f2f81abcdef012345'}, result)

    async def test_a_remote_404_reads_as_absent(self) -> None:
        self.resolve_committish.side_effect = _http_status_error(404)
        self.assertEqual({'1.0.0': 'absent'}, await self._resolve(['1.0.0']))

    async def test_a_remote_422_reads_as_absent(self) -> None:
        self.resolve_committish.side_effect = _http_status_error(422)
        self.assertEqual({'1.0.0': 'absent'}, await self._resolve(['1.0.0']))

    async def test_a_remote_failure_reads_as_error_not_absence(self) -> None:
        self.resolve_committish.side_effect = _http_status_error(500)
        self.assertEqual({'1.0.0': 'error'}, await self._resolve(['1.0.0']))

    async def test_a_transport_failure_reads_as_error(self) -> None:
        self.resolve_committish.side_effect = httpx.ConnectError('down')
        self.assertEqual({'1.0.0': 'error'}, await self._resolve(['1.0.0']))

    async def test_no_capability_answers_none(self) -> None:
        project_deployments._resolve_and_context.side_effect = (
            fastapi.HTTPException(status_code=404, detail='none')
        )
        self.assertIsNone(await self._resolve(['1.0.0']))

    async def test_an_unimplemented_plugin_answers_none(self) -> None:
        self.resolve_committish.side_effect = NotImplementedError
        self.assertIsNone(await self._resolve(['1.0.0']))

    async def test_probe_failure_answers_none(self) -> None:
        # An unreachable repository would 404 every tag; a caller
        # deleting on 'absent' must never see that as absence.
        self.resolve_committish.side_effect = _http_status_error(404)
        self.assertIsNone(await self._resolve(['1.0.0'], probe=True))

    async def test_probe_success_resolves_the_tags(self) -> None:
        result = await self._resolve(['1.0.0'], probe=True)
        self.assertEqual({'1.0.0': '27f2f81abcdef012345'}, result)
        self.assertEqual(
            'HEAD',
            self.resolve_committish.await_args_list[0].kwargs['committish'],
        )

    async def test_rate_limiting_propagates(self) -> None:
        self.resolve_committish.side_effect = plugin_errors.PluginRateLimited(
            retry_at=1.0
        )
        with self.assertRaises(plugin_errors.PluginRateLimited):
            await self._resolve(['1.0.0'])


class ResolveCommittishForTagTestCase(unittest.IsolatedAsyncioTestCase):
    """The tag lookup behind a tag-only release create.

    ``create_release`` rejects the release with a 422 when this answers
    ``None``, so the same absence-vs-failure distinction
    ``resolve_remote_tags`` draws has to hold here: only a positive "no
    such ref" may answer ``None``. A failure to reach the remote must
    raise, or a timeout would read as an invalid tag.
    """

    def setUp(self) -> None:
        self.resolve_committish = mock.AsyncMock(
            return_value=mock.Mock(sha='9b2356a5da56631e3faf75bc5710bad1')
        )
        for target, replacement in (
            ('_resolve_and_context', mock.AsyncMock()),
            (
                '_handler',
                mock.Mock(
                    return_value=mock.Mock(
                        resolve_committish=self.resolve_committish
                    )
                ),
            ),
            ('_resolve_credentials', mock.Mock(return_value={})),
            ('persist_link_writeback', mock.AsyncMock()),
        ):
            patcher = mock.patch(f'{_MODULE}.{target}', replacement)
            self.addCleanup(patcher.stop)
            patcher.start()
        project_deployments._resolve_and_context.return_value = (
            mock.Mock(plugin_slug='github'),
            mock.Mock(environment_config=None),
            {},
        )

    async def _resolve(self, tag: str = '5.0.2') -> str | None:
        return await project_deployments.resolve_committish_for_tag(
            mock.AsyncMock(),
            org_slug='octo',
            project_id='p1',
            tag=tag,
            auth=mock.Mock(),
        )

    async def test_resolves_the_tag_to_a_short_committish(self) -> None:
        self.assertEqual('9b2356a', await self._resolve())

    async def test_a_remote_404_answers_none(self) -> None:
        self.resolve_committish.side_effect = _http_status_error(404)
        self.assertIsNone(await self._resolve())

    async def test_a_remote_422_answers_none(self) -> None:
        self.resolve_committish.side_effect = _http_status_error(422)
        self.assertIsNone(await self._resolve())

    async def test_no_capability_answers_none(self) -> None:
        project_deployments._resolve_and_context.side_effect = (
            fastapi.HTTPException(status_code=404, detail='none')
        )
        self.assertIsNone(await self._resolve())

    async def test_a_missing_credential_propagates_its_503(self) -> None:
        # ``_resolve_and_context`` raises this deliberately, and its own
        # comment calls a retry reasonable.  Reading it as an absent tag
        # is the same mistake as swallowing the timeout, one call up.
        project_deployments._resolve_and_context.side_effect = (
            fastapi.HTTPException(
                status_code=503,
                detail={'error': 'no_service_credential'},
            )
        )
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await self._resolve()
        self.assertEqual(503, ctx.exception.status_code)

    async def test_an_authorization_failure_propagates_its_403(self) -> None:
        # The gateway posts as a service principal, so act-as-service
        # checks are reachable here.  Not an answer about the tag.
        project_deployments._resolve_and_context.side_effect = (
            fastapi.HTTPException(status_code=403, detail='nope')
        )
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await self._resolve()
        self.assertEqual(403, ctx.exception.status_code)

    async def test_an_ambiguous_capability_propagates_its_400(self) -> None:
        # "Multiple integrations provide this capability" is a config
        # error to surface, not a tag that does not exist.
        project_deployments._resolve_and_context.side_effect = (
            fastapi.HTTPException(status_code=400, detail='ambiguous')
        )
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await self._resolve()
        self.assertEqual(400, ctx.exception.status_code)

    async def test_an_unimplemented_plugin_answers_none(self) -> None:
        self.resolve_committish.side_effect = NotImplementedError
        self.assertIsNone(await self._resolve())

    async def test_a_remote_500_raises_503_rather_than_absence(self) -> None:
        self.resolve_committish.side_effect = _http_status_error(500)
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await self._resolve()
        self.assertEqual(503, ctx.exception.status_code)

    async def test_a_remote_403_raises_503_rather_than_absence(self) -> None:
        # A revoked credential is not the tag failing to exist.
        self.resolve_committish.side_effect = _http_status_error(403)
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await self._resolve()
        self.assertEqual(503, ctx.exception.status_code)

    async def test_a_transport_failure_raises_503(self) -> None:
        self.resolve_committish.side_effect = httpx.ConnectError('down')
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await self._resolve()
        self.assertEqual(503, ctx.exception.status_code)

    async def test_a_timeout_keeps_its_503_and_retry_after(self) -> None:
        # ``call_with_timeout`` raises this; swallowing it turned a
        # "retry in 5s" into a terminal "your tag is invalid".
        self.resolve_committish.side_effect = fastapi.HTTPException(
            status_code=503,
            detail='Plugin timed out',
            headers={'Retry-After': '5'},
        )
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await self._resolve()
        self.assertEqual(503, ctx.exception.status_code)
        self.assertEqual({'Retry-After': '5'}, ctx.exception.headers)

    async def test_rate_limiting_propagates(self) -> None:
        self.resolve_committish.side_effect = plugin_errors.PluginRateLimited(
            retry_at=1.0
        )
        with self.assertRaises(plugin_errors.PluginRateLimited):
            await self._resolve()


class IngestDriftNotesTests(ProjectDeploymentsTestCase):
    URL = '/organizations/myorg/projects/proj1/deployments/drift-notes'
    BODY: typing.ClassVar[dict[str, str]] = {
        'before': 'a' * 40,
        'after': 'b' * 40,
    }

    def test_forwards_the_push_to_the_drift_ingester(self) -> None:
        apply_diff = mock.AsyncMock(return_value=3)
        with (
            mock.patch('imbi.api.drift.apply_notes_diff', apply_diff),
            testclient.TestClient(self.test_app) as client,
        ):
            response = client.post(self.URL, json=self.BODY)
        self.assertEqual(200, response.status_code)
        self.assertEqual({'updated': 3}, response.json())
        kwargs = apply_diff.await_args.kwargs
        self.assertEqual('a' * 40, kwargs['before'])
        self.assertEqual('b' * 40, kwargs['after'])

    def test_project_of_another_org_is_404(self) -> None:
        # The real PROJECT_MEMBER check: the route does not check the
        # project again (#1138). The graph finds no project in myorg.
        del self.test_app.dependency_overrides[
            organizations.member_project_org_id
        ]
        with testclient.TestClient(self.test_app) as client:
            response = client.post(self.URL, json=self.BODY)
        self.assertEqual(404, response.status_code)
        self.assertIn('not found in', response.json()['detail'])

    def test_without_write_permission_is_403(self) -> None:
        # The gateway posts here as the drift-sync principal; the
        # permission gate is the contract most likely to regress.
        non_admin = models.User(
            email='user@example.com',
            display_name='Regular User',
            is_active=True,
            is_admin=False,
            password_hash=password.hash_password('testpassword123'),
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.auth_context = permissions.AuthContext(
            user=non_admin,
            session_id='test-session',
            auth_method='jwt',
            permissions={'project:deployment:read'},
        )
        with testclient.TestClient(self.test_app) as client:
            response = client.post(self.URL, json=self.BODY)
        self.assertEqual(403, response.status_code)

    def test_plugin_without_notes_support_is_400(self) -> None:
        with (
            mock.patch(
                'imbi.api.drift.apply_notes_diff',
                mock.AsyncMock(side_effect=NotImplementedError),
            ),
            testclient.TestClient(self.test_app) as client,
        ):
            response = client.post(self.URL, json=self.BODY)
        self.assertEqual(400, response.status_code)

    def test_malformed_shas_are_422(self) -> None:
        with testclient.TestClient(self.test_app) as client:
            response = client.post(
                self.URL, json={'before': 'nope', 'after': 'b' * 40}
            )
        self.assertEqual(422, response.status_code)


class DerivedRankTestCase(unittest.TestCase):
    """The tie-break shared with the current-release reader.

    Both readers answer "which is the newest successful attempt", so a
    tied timestamp has to break the same way in each.  It did not: this
    one compared the run id as text, so ``'9'`` outranked ``'10'`` and
    the two readers could name different attempts -- reported as a
    ``derived_disagrees_with_remote`` that was not real.
    """

    @staticmethod
    def _entry(run_id: str | None) -> project_deployments._DerivedDeployment:
        return project_deployments._DerivedDeployment(
            timestamp='2026-05-13T15:00:00+00:00',
            external_run_id=run_id,
            release_id='release-id',
        )

    def test_numeric_run_ids_rank_by_value(self) -> None:
        self.assertGreater(
            project_deployments._derived_rank(self._entry('10')),
            project_deployments._derived_rank(self._entry('9')),
        )

    def test_matches_the_current_release_reader(self) -> None:
        # The two must agree, so pin them against each other rather than
        # against a copy of the expected ordering.
        for run_id in ('9', '10', 'abc', ''):
            with self.subTest(run_id=run_id):
                self.assertEqual(
                    project_deployments._derived_rank(self._entry(run_id))[1],
                    common_deployments.run_id_rank(run_id),
                )

    def test_a_null_run_id_still_orders(self) -> None:
        # ``None`` does not compare against a string, which is why the
        # rank exists at all.
        self.assertGreater(
            project_deployments._derived_rank(self._entry('1')),
            project_deployments._derived_rank(self._entry(None)),
        )


class DirectDeployRecordingTestCase(unittest.IsolatedAsyncioTestCase):
    """A direct deploy of an unreleased commit, against the live graph.

    The writes only matter if the readers find them: the deploy has to
    land where current-releases looks, and where the ``deployment_status``
    webhook for the same run lands, so a mocked graph cannot show it.
    """

    async def asyncSetUp(self) -> None:
        suffix = uuid.uuid4().hex[:10]
        self.org = f'direct-deploy-org-{suffix}'
        self.team = f'direct-deploy-team-{suffix}'
        self.project = f'direct-deploy-project-{suffix}'
        self.env = f'direct-deploy-env-{suffix}'
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self._cleanup)
        await self.graph.execute(
            """
            CREATE (o:Organization {{id: {org}, slug: {org}, name: {org}}})
            CREATE (t:Team {{id: {team}, slug: {team}, name: {team}}})
            CREATE (p:Project {{id: {project}, slug: {project},
                                name: {project}}})
            CREATE (e:Environment {{id: {env}, slug: {env}, name: {env},
                                    sort_order: 1}})
            CREATE (t)-[:BELONGS_TO]->(o)
            CREATE (p)-[:OWNED_BY]->(t)
            CREATE (e)-[:BELONGS_TO]->(o)
            CREATE (p)-[:DEPLOYED_IN]->(e)
            RETURN p.id AS id
            """,
            {
                'org': self.org,
                'team': self.team,
                'project': self.project,
                'env': self.env,
            },
            ['id'],
        )
        self.auth = permissions.AuthContext(
            user=models.User(
                email='deployer@example.com',
                display_name='Deployer',
                is_active=True,
                is_admin=True,
                created_at=datetime.datetime.now(datetime.UTC),
            ),
            session_id='s',
            auth_method='jwt',
            permissions={'project:read', 'project:deployment:write'},
        )

    async def _cleanup(self) -> None:
        for query in (
            'MATCH (:Project {{id: {project}}})-[:HAS_RELEASE]->(r:Release)'
            ' DETACH DELETE r RETURN 1 AS ok',
            'MATCH (:Project {{id: {project}}})<-[:BELONGS_TO]-(d:Deployment)'
            ' DETACH DELETE d RETURN 1 AS ok',
        ):
            await self.graph.execute(query, {'project': self.project}, ['ok'])
        await self.graph.execute(
            'MATCH (n) WHERE n.id IN {ids} DETACH DELETE n RETURN 1 AS ok',
            {'ids': [self.org, self.team, self.project, self.env]},
            ['ok'],
        )
        await self.graph.close()

    async def _deploy(
        self, environment: str | None = None, ref_label: str = 'main'
    ) -> typing.Any:
        ctx = mock.Mock(
            environment_config={},
            actor_user_id=None,
            project_slug=self.project,
            credential_note=None,
        )
        patches = {
            '_load_env_flags': _EnvFlags(
                found=True, can_deploy=True, can_promote=True
            ),
            '_resolve_and_context': (_make_resolved(), ctx, {}),
            '_assert_ci_not_failing': 'unknown',
            'call_with_identity_retry': DeploymentRun(
                run_id='4242', run_url=None, status='queued'
            ),
            'persist_link_writeback': None,
        }
        with contextlib.ExitStack() as stack:
            for name, value in patches.items():
                stack.enter_context(
                    mock.patch(
                        f'{_MODULE}.{name}',
                        mock.AsyncMock(return_value=value),
                    )
                )
            return await project_deployments._handle_deploy(
                self.graph,
                self.org,
                self.project,
                self.auth,
                project_deployments.DeployActionRequest(
                    action='deploy',
                    environment=environment or self.env,
                    committish='abc1234def5678',
                    ref_label=ref_label,
                ),
                background=fastapi.BackgroundTasks(),
                source=None,
            )

    async def _current(self) -> typing.Any:
        with (
            mock.patch(
                f'{_MODULE}._resolve_and_context',
                mock.AsyncMock(side_effect=fastapi.HTTPException(404)),
            ),
            mock.patch(
                'imbi.api.endpoints.releases.lookup_ops_log_performed_by',
                mock.AsyncMock(return_value={}),
            ),
        ):
            rows = await releases.list_current_releases(
                self.org, self.project, self.graph, self.auth
            )
        self.assertEqual(1, len(rows))
        return rows[0]

    async def test_deploy_without_a_release_is_in_flight(self) -> None:
        response = await self._deploy()
        self.assertTrue(response.recorded)
        current = await self._current()
        self.assertIsNone(current.release)
        assert current.latest_deployment is not None
        self.assertEqual('in_progress', current.latest_deployment.status)
        self.assertEqual('abc1234', current.latest_deployment.committish)

    async def test_found_release_is_not_duplicated_when_append_fails(
        self,
    ) -> None:
        """An environment deleted mid-deploy must not fork the Release.

        The env-flag gate normally 404s a missing environment before
        anything is dispatched, so the gate is patched to model the
        environment vanishing during the remote call.
        """
        await self.graph.execute(
            """
            MATCH (p:Project {{id: {project}}})
            CREATE (p)-[:HAS_RELEASE]->(:Release {{
                id: {release}, committish: 'abc1234', title: 'main',
                links: '[]', created_by: 'deployer@example.com',
                created_at: '2026-10-01T00:00:00+00:00',
                updated_at: '2026-10-01T00:00:00+00:00'}})
            RETURN p.id AS id
            """,
            {'project': self.project, 'release': f'{self.project}-rel'},
            ['id'],
        )
        response = await self._deploy(
            environment=f'{self.env}-gone', ref_label='1.2.3'
        )
        self.assertFalse(response.recorded)
        found = await releases.list_releases(
            self.org, self.project, self.graph, self.auth
        )
        self.assertEqual([f'{self.project}-rel'], [r.id for r in found])

    async def test_webhook_for_the_run_lands_on_the_same_deployment(
        self,
    ) -> None:
        await self._deploy()
        # The gateway resolves the webhook's release by committish.
        found = await releases.list_releases(
            self.org, self.project, self.graph, self.auth, committish='abc1234'
        )
        self.assertEqual(1, len(found))
        with mock.patch(
            'imbi.api.endpoints.releases.complete_opslog_entry',
            mock.AsyncMock(return_value=True),
        ):
            await releases.record_deployment(
                self.org,
                self.project,
                found[0].id,
                self.env,
                releases.DeploymentEventInput(
                    status='success', external_run_id='4242'
                ),
                self.graph,
                None,
                self.auth,
            )
        deployed = await common_deployments.deployments_by_project(
            self.graph, [self.project]
        )
        self.assertEqual(1, len(deployed))
        self.assertEqual('success', deployed[0].event.status)
        current = await self._current()
        assert current.release is not None
        self.assertEqual(found[0].id, current.release.id)
        self.assertEqual('success', current.current_status)
        self.assertIsNone(current.latest_deployment)
