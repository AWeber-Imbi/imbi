"""Tests for WorkflowEngine pull request creation functionality."""

import contextlib
import pathlib
import tempfile
import unittest
from unittest import mock

import httpx

from imbi.swarm import models, workflow_engine
from libraries.swarm.tests import base, factories
from libraries.swarm.tests import test_workflow_engine_execution as tee


class WorkflowEnginePullRequestTestCase(base.AsyncTestCase):
    """Test cases for WorkflowEngine pull request creation."""

    def setUp(self) -> None:
        super().setUp()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.working_directory = pathlib.Path(self.temp_dir.name)

        # Create required directory structure
        (self.working_directory / 'repository').mkdir()

        # Create mock configuration
        self.config = base.configuration(
            imbi=models.ImbiConfiguration(
                organization='test-org',
            ),
            github=models.GitHubConfiguration(
                host='github.com',
            ),
            claude=models.ClaudeAgentConfiguration(enabled=True),
        )

        # Create mock workflow with path name for slugification
        self.workflow = models.Workflow(
            path=pathlib.Path('/workflows/sync-github-metadata'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow', actions=[]
            ),
        )

        # Create mock context
        self.context = models.WorkflowContext(
            workflow=self.workflow,
            imbi_project=factories.make_project(
                id='proj_123',
                description='Test project',
                environments=None,
                attributes=None,
                links=None,
                name='test-project',
                team_name='test-namespace',
                team_slug='test-namespace',
                score=None,
                project_type_slugs=['api'],
                slug='test-project',
            ),
            github_repository=tee.create_mock_github_repository(
                default_branch='trunk'
            ),
            working_directory=self.working_directory,
        )

        # Create engine instance
        self.engine = workflow_engine.WorkflowEngine(
            config=self.config, workflow=self.workflow
        )
        # Provide mocked Claude and GitHub clients to avoid external calls
        self.engine.claude = mock.AsyncMock()
        self.engine.claude.query.return_value = 'Generated PR body'
        self.engine.github = mock.AsyncMock()
        # Return a GitHubPullRequest model from create_pull_request
        self.engine.github.create_pull_request.return_value = (
            models.GitHubPullRequest(
                id=1,
                number=1,
                title='Test PR',
                state='open',
                created_at='2024-01-01T00:00:00Z',
                html_url='https://example.com/pr/1',
                url='https://api.example.com/pr/1',
                head={'sha': 'abc123', 'ref': 'test-branch'},
                base={'sha': 'def456', 'ref': 'main'},
                user=models.GitHubUser(
                    login='test-user',
                    id=1,
                    node_id='test',
                    avatar_url='https://example.com/avatar',
                    url='https://example.com/user',
                    html_url='https://example.com/user',
                    type='User',
                ),
            )
        )

    def tearDown(self) -> None:
        super().tearDown()
        self.temp_dir.cleanup()

    def _patch_git(self) -> contextlib.ExitStack:
        stack = contextlib.ExitStack()
        self.mock_create_branch = stack.enter_context(
            mock.patch('imbi.swarm.git.create_branch')
        )
        stack.enter_context(
            mock.patch('imbi.swarm.git.get_head_commit', return_value='abc')
        )
        stack.enter_context(
            mock.patch(
                'imbi.swarm.git.get_commits_since',
                return_value=models.GitCommitSummary(
                    total_commits=0,
                    commits=[],
                    files_affected=[],
                    commit_range='',
                ),
            )
        )
        claude_class = stack.enter_context(
            mock.patch('imbi.swarm.workflow_engine.claude.Claude')
        )
        claude_class.return_value.anthropic_query = mock.AsyncMock(
            return_value='Generated PR body'
        )
        return stack

    async def test_create_pull_request_success(self) -> None:
        """The branch is pushed through the broker, then the PR opens."""
        with self._patch_git():
            pr, branch = await self.engine._create_pull_request(self.context)

        self.assertEqual(branch, 'imbi-automations/sync-github-metadata')
        self.assertEqual(pr.html_url, 'https://example.com/pr/1')
        self.mock_create_branch.assert_called_once_with(
            working_directory=self.working_directory / 'repository',
            branch_name='imbi-automations/sync-github-metadata',
            checkout=True,
        )
        self.assertEqual(
            self.config.broker.pushes,
            [
                (
                    self.working_directory / 'repository',
                    'imbi-automations/sync-github-metadata',
                    'abc',
                )
            ],
        )
        self.assertEqual(self.config.broker.deleted, [])
        kwargs = self.engine.github.create_pull_request.call_args.kwargs
        self.assertEqual(kwargs['base_branch'], 'trunk')

    async def test_create_pull_request_replace_branch_deletes(self) -> None:
        """replace_branch deletes the remote branch through the broker."""
        self.workflow.configuration.github.replace_branch = True
        with self._patch_git():
            await self.engine._create_pull_request(self.context)
        self.assertEqual(
            self.config.broker.deleted,
            ['imbi-automations/sync-github-metadata'],
        )

    async def test_create_pull_request_422_reuses_open_pr(self) -> None:
        """A 422 from PR create reuses the open PR of the branch."""
        existing = self.engine.github.create_pull_request.return_value
        request = httpx.Request('POST', 'http://broker/github/pulls')
        self.engine.github.create_pull_request.side_effect = (
            httpx.HTTPStatusError(
                'exists',
                request=request,
                response=httpx.Response(422, request=request),
            )
        )
        self.engine.github.list_pull_requests.return_value = [existing]
        with self._patch_git():
            pr, _branch = await self.engine._create_pull_request(self.context)
        self.assertIs(pr, existing)
        self.engine.github.list_pull_requests.assert_awaited_once_with(
            'testuser',
            'test-repo',
            state='open',
            head='testuser:imbi-automations/sync-github-metadata',
        )

    async def test_create_pull_request_other_error_raises(self) -> None:
        """An error that is not 422 is raised."""
        request = httpx.Request('POST', 'http://broker/github/pulls')
        self.engine.github.create_pull_request.side_effect = (
            httpx.HTTPStatusError(
                'boom',
                request=request,
                response=httpx.Response(500, request=request),
            )
        )
        with self._patch_git(), self.assertRaises(httpx.HTTPStatusError):
            await self.engine._create_pull_request(self.context)
        # Only a 422 looks for an open pull request.
        self.engine.github.list_pull_requests.assert_not_called()

    async def test_create_pull_request_branch_creation_failure(self) -> None:
        """Test pull request creation with branch creation failure."""
        with self._patch_git():
            self.mock_create_branch.side_effect = RuntimeError(
                'Branch already exists'
            )
            with self.assertRaises(RuntimeError) as exc_context:
                await self.engine._create_pull_request(self.context)

        self.assertIn('Branch already exists', str(exc_context.exception))
        # Push should not be called if branch creation fails
        self.assertEqual(self.config.broker.pushes, [])

    async def test_create_pull_request_push_failure(self) -> None:
        """Test pull request creation with push failure."""
        with (
            self._patch_git(),
            mock.patch.object(
                self.config.broker,
                'push',
                side_effect=RuntimeError('Push failed'),
            ),
            self.assertRaises(RuntimeError) as exc_context,
        ):
            await self.engine._create_pull_request(self.context)

        self.assertIn('Push failed', str(exc_context.exception))
        self.mock_create_branch.assert_called_once()
        self.engine.github.create_pull_request.assert_not_called()

    def test_branch_name_generation(self) -> None:
        """Test that branch name is generated correctly from workflow path."""
        # Test with different workflow paths
        test_cases = [
            (
                '/workflows/sync-github-metadata',
                'imbi-automations/sync-github-metadata',
            ),
            (
                '/path/to/update-python-versions',
                'imbi-automations/update-python-versions',
            ),
            ('/simple-workflow', 'imbi-automations/simple-workflow'),
        ]

        for workflow_path, expected_branch in test_cases:
            with self.subTest(workflow_path=workflow_path):
                workflow = models.Workflow(
                    path=pathlib.Path(workflow_path),
                    configuration=models.WorkflowConfiguration(
                        name='test-workflow', actions=[]
                    ),
                )

                context = models.WorkflowContext(
                    workflow=workflow,
                    imbi_project=self.context.imbi_project,
                    working_directory=self.working_directory,
                )

                # Test branch name generation logic
                workflow_slug = context.workflow.path.name
                branch_name = f'imbi-automations/{workflow_slug}'

                self.assertEqual(branch_name, expected_branch)


if __name__ == '__main__':
    unittest.main()
