"""Tests for workflow filter."""

import pathlib
import typing
from unittest import mock

import pydantic

from imbi.swarm import models, workflow_filter
from libraries.swarm.tests import base, factories


def make_project(
    project_id: str = 'proj_123',
    *,
    slug: str = 'test-project',
    name: str = 'test-project',
    team_slug: str = 'platform',
    project_type_slugs: tuple[str, ...] = ('api',),
    environments: list[models.ImbiEnvironment] | None = None,
    links: dict[str, str] | None = None,
    services: list[dict[str, str]] | None = None,
    extras: dict[str, typing.Any] | None = None,
) -> models.ImbiProject:
    """Build an :class:`ImbiProject` populated with sensible v2 defaults."""
    payload: dict[str, typing.Any] = {
        'id': project_id,
        'name': name,
        'slug': slug,
        'team': {'name': team_slug.title(), 'slug': team_slug},
        'project_types': [
            {'name': pt.title(), 'slug': pt} for pt in project_type_slugs
        ],
        'environments': [env.model_dump() for env in environments or []],
        'links': links or {},
        'services': services or [],
    }
    if extras:
        payload.update(extras)
    return models.ImbiProject.model_validate(payload)


PROD = models.ImbiEnvironment(name='Production', slug='production')
STAGE = models.ImbiEnvironment(name='Staging', slug='staging')
TEST_ENV = models.ImbiEnvironment(
    name='Testing Environment', slug='testing-environment'
)


class WorkflowFilterTestCase(base.AsyncTestCase):
    """Test cases for :class:`workflow_filter.Filter`."""

    def setUp(self) -> None:
        super().setUp()
        self.configuration = base.configuration(
            github=models.GitHubConfiguration(),
            imbi=models.ImbiConfiguration(
                organization='test-org',
            ),
        )
        self.workflow = models.Workflow(
            path=pathlib.Path('/workflows/test'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow', actions=[]
            ),
        )
        self.filter = workflow_filter.Filter(
            self.configuration, self.workflow, verbose=False
        )

    def test_filter_environments_match_by_name(self) -> None:
        project = make_project(environments=[PROD, STAGE])
        wf = models.WorkflowFilter(
            project_environments={'Production', 'Staging'}
        )
        result = self.filter._filter_environments(project, wf)
        self.assertIsNotNone(result)
        self.assertEqual(result.id, 'proj_123')

    def test_filter_environments_match_by_slug(self) -> None:
        project = make_project(environments=[PROD, STAGE])
        wf = models.WorkflowFilter(
            project_environments={'production', 'staging'}
        )
        result = self.filter._filter_environments(project, wf)
        self.assertIsNotNone(result)

    def test_filter_environments_no_match(self) -> None:
        project = make_project(environments=[PROD, STAGE])
        wf = models.WorkflowFilter(
            project_environments={'development', 'testing'}
        )
        self.assertIsNone(self.filter._filter_environments(project, wf))

    def test_filter_environments_partial_match(self) -> None:
        project = make_project(environments=[PROD, STAGE])
        wf = models.WorkflowFilter(
            project_environments={'Production', 'Development'}
        )
        self.assertIsNone(self.filter._filter_environments(project, wf))

    def test_filter_environments_project_no_environments(self) -> None:
        project = make_project()
        wf = models.WorkflowFilter(project_environments={'production'})
        self.assertIsNone(self.filter._filter_environments(project, wf))

    def test_filter_environments_empty_project_environments(self) -> None:
        project = make_project(environments=[])
        wf = models.WorkflowFilter(project_environments={'production'})
        self.assertIsNone(self.filter._filter_environments(project, wf))

    def test_filter_environments_mixed_case(self) -> None:
        project = make_project(environments=[PROD, TEST_ENV])
        wf = models.WorkflowFilter(
            project_environments={'production', 'Testing Environment'}
        )
        result = self.filter._filter_environments(project, wf)
        self.assertIsNotNone(result)

    async def test_github_integration_required_no_services(self) -> None:
        project = make_project()
        wf = models.WorkflowFilter(github_integration_required=True)
        self.assertIsNone(await self.filter.filter_project(project, wf))

    async def test_github_integration_required_other_integration(self) -> None:
        project = make_project(
            services=[
                factories.make_service(
                    'abc', 'sonarqube', 'https://sonar.example.com/api/abc'
                )
            ]
        )
        wf = models.WorkflowFilter(github_integration_required=True)
        self.assertIsNone(await self.filter.filter_project(project, wf))

    async def test_github_integration_required_empty_identifier(self) -> None:
        project = make_project(services=[factories.make_service('')])
        wf = models.WorkflowFilter(github_integration_required=True)
        self.assertIsNone(await self.filter.filter_project(project, wf))

    async def test_github_integration_required_has_github(self) -> None:
        project = make_project(
            services=[factories.make_service()],
            links={'github-repository': 'https://github.com/org/repo'},
        )
        wf = models.WorkflowFilter(github_integration_required=True)
        result = await self.filter.filter_project(project, wf)
        self.assertIsNotNone(result)
        self.assertEqual(result.id, 'proj_123')

    async def test_github_integration_required_no_link(self) -> None:
        """A verified repository needs a link to find it by name."""
        project = make_project(services=[factories.make_service()])
        wf = models.WorkflowFilter(github_integration_required=True)
        self.assertIsNone(await self.filter.filter_project(project, wf))

    def test_unknown_filter_key_rejected(self) -> None:
        with self.assertRaises(pydantic.ValidationError):
            models.WorkflowFilter(github_identifier_required=True)

    async def test_project_types_match_name_or_slug(self) -> None:
        project = make_project(project_type_slugs=('http-api',))
        for value, expected in (
            ('http-api', 'match'),
            ('Http-Api', 'match'),
            ('consumer', None),
        ):
            with self.subTest(value=value):
                result = await self.filter.reason(
                    project, models.WorkflowFilter(project_types={value})
                )
                self.assertEqual(
                    result,
                    None if expected else models.NotSelectedReason.filter,
                )

    async def test_github_integration_required_other_host(self) -> None:
        self.configuration.github.host = 'example.ghe.com'
        project = make_project(services=[factories.make_service()])
        wf = models.WorkflowFilter(github_integration_required=True)
        self.assertIsNone(await self.filter.filter_project(project, wf))


class OpenWorkflowPullRequestTestCase(base.AsyncTestCase):
    """The exclude_open_workflow_prs filter gives open_pull_request."""

    def setUp(self) -> None:
        super().setUp()
        from libraries.swarm.tests import test_workflow_engine_execution

        self.repository = (
            test_workflow_engine_execution.create_mock_github_repository()
        )
        self.filter = workflow_filter.Filter(
            base.configuration(),
            models.Workflow(
                path=pathlib.Path('/workflows/test'),
                configuration=models.WorkflowConfiguration(
                    name='test-workflow', actions=[]
                ),
            ),
            verbose=False,
        )

    def _pr(self, ref: str, state: str, merged: bool = False) -> mock.Mock:
        # The list endpoint gives merged_at, never merged
        return mock.Mock(
            head={'ref': ref},
            state=state,
            merged=None,
            merged_at='2026-01-01T00:00:00Z' if merged else None,
            number=1,
        )

    async def _reason(
        self,
        pulls: list[mock.Mock] | Exception,
        value: bool | str = True,
        repository: models.GitHubRepository | None = None,
    ) -> models.NotSelectedReason | None:
        with (
            mock.patch(
                'imbi.swarm.clients.GitHub.get_repository',
                return_value=repository or self.repository,
            ),
            mock.patch(
                'imbi.swarm.clients.GitHub.list_pull_requests',
                side_effect=[pulls] if isinstance(pulls, list) else pulls,
            ),
        ):
            return await self.filter.reason(
                make_project(),
                models.WorkflowFilter(exclude_open_workflow_prs=value),
            )

    async def test_reasons(self) -> None:
        branch = 'imbi-automations/test'
        cases = (
            ([self._pr(branch, 'open')], True, 'open_pull_request'),
            ([self._pr(branch, 'closed')], True, 'open_pull_request'),
            ([self._pr(branch, 'closed', merged=True)], True, None),
            ([self._pr('other', 'open')], True, None),
            (
                [self._pr('imbi-automations/x', 'open')],
                'x',
                'open_pull_request',
            ),
            (KeyError('head'), True, None),
        )
        for pulls, value, expected in cases:
            with self.subTest(pulls=pulls, value=value):
                self.assertEqual(await self._reason(pulls, value), expected)

    async def test_head_filter_has_owner(self) -> None:
        with (
            mock.patch(
                'imbi.swarm.clients.GitHub.get_repository',
                return_value=self.repository,
            ),
            mock.patch(
                'imbi.swarm.clients.GitHub.list_pull_requests',
                return_value=[],
            ) as list_pulls,
        ):
            await self.filter.reason(
                make_project(),
                models.WorkflowFilter(exclude_open_workflow_prs=True),
            )
        self.assertEqual(
            list_pulls.call_args.kwargs['head'], 'org:imbi-automations/test'
        )

    async def test_no_repository(self) -> None:
        with mock.patch(
            'imbi.swarm.clients.GitHub.get_repository', return_value=None
        ):
            self.assertIsNone(
                await self.filter.reason(
                    make_project(),
                    models.WorkflowFilter(exclude_open_workflow_prs=True),
                )
            )
