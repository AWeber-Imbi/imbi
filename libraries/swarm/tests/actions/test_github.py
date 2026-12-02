"""Tests for GitHub actions."""

import pathlib
import tempfile
from unittest import mock

import httpx

from imbi.swarm import errors, models
from imbi.swarm.actions import github
from libraries.swarm.tests import base, factories


class GitHubActionsTestCase(base.AsyncTestCase):
    """Test cases for GitHubActions class."""

    def setUp(self) -> None:
        super().setUp()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.working_directory = pathlib.Path(self.temp_dir.name)

        # Create mock workflow
        self.workflow = models.Workflow(
            path=pathlib.Path('/workflows/test'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow', actions=[]
            ),
        )

        # Create mock GitHub repository
        self.github_repository = mock.Mock(spec=models.GitHubRepository)
        self.github_repository.id = 12345
        self.github_repository.name = 'test-repo'
        self.github_repository.full_name = 'test-org/test-repo'
        self.github_repository.default_branch = 'main'

        # Create mock Imbi project
        self.imbi_project = factories.make_project(
            id='proj_123',
            description='Test project',
            environments=[
                models.ImbiEnvironment(name='Development', slug='development'),
                models.ImbiEnvironment(name='Staging', slug='staging'),
                models.ImbiEnvironment(name='Production', slug='production'),
            ],
            name='test-project',
            team_slug='test-namespace',
            team_name='test-namespace',
            project_type_slugs=['api'],
            slug='test-project',
        )

        # Create context with GitHub repository
        self.context = models.WorkflowContext(
            workflow=self.workflow,
            imbi_project=self.imbi_project,
            github_repository=self.github_repository,
            working_directory=self.working_directory,
        )

        # Create configuration
        self.configuration = base.configuration(
            imbi=models.ImbiConfiguration(
                organization='test-org',
            ),
        )

        # Create GitHubActions instance
        self.github_actions = github.GitHubActions(
            self.configuration, self.context, verbose=True
        )

    def tearDown(self) -> None:
        super().tearDown()
        self.temp_dir.cleanup()

    async def test_sync_environments_success_create_and_delete(self) -> None:
        """Test successful environment sync with creates and deletes."""
        action = models.WorkflowGitHubAction(
            name='sync-envs',
            type='github',
            command=models.WorkflowGitHubCommand.sync_environments,
        )

        # Mock GitHub client
        mock_github_client = mock.AsyncMock()

        # Mock get_repository_environments - return GitHub with extra env
        mock_github_client.get_repository_environments.return_value = [
            models.GitHubEnvironment(
                id=1, name='development', created_at='2024-01-01T00:00:00Z'
            ),
            models.GitHubEnvironment(
                id=2, name='production', created_at='2024-01-01T00:00:00Z'
            ),
            models.GitHubEnvironment(
                id=3, name='old-env', created_at='2024-01-01T00:00:00Z'
            ),
        ]

        # Mock create and delete to succeed
        mock_github_client.create_environment.return_value = (
            models.GitHubEnvironment(
                id=4, name='staging', created_at='2024-01-01T00:00:00Z'
            )
        )
        mock_github_client.delete_environment.return_value = True

        # Patch GitHub client constructor
        with mock.patch(
            'imbi.swarm.actions.github.clients.GitHub',
            return_value=mock_github_client,
        ):
            await self.github_actions.execute(action)

        # Verify calls
        mock_github_client.get_repository_environments.assert_called_once_with(
            'test-org', 'test-repo'
        )
        mock_github_client.create_environment.assert_called_once_with(
            'test-org', 'test-repo', 'staging'
        )
        mock_github_client.delete_environment.assert_called_once_with(
            'test-org', 'test-repo', 'old-env'
        )

    async def _sync(self, github_names: list[str]) -> mock.AsyncMock:
        client = mock.AsyncMock()
        client.get_repository_environments.return_value = [
            models.GitHubEnvironment(
                id=i, name=name, created_at='2024-01-01T00:00:00Z'
            )
            for i, name in enumerate(github_names)
        ]
        with mock.patch(
            'imbi.swarm.actions.github.clients.GitHub', return_value=client
        ):
            await self.github_actions.execute(
                models.WorkflowGitHubAction(
                    name='sync-envs',
                    type='github',
                    command=models.WorkflowGitHubCommand.sync_environments,
                )
            )
        return client

    async def test_sync_environments_ignores_case(self) -> None:
        client = await self._sync(['Development', 'Staging', 'Production'])
        client.create_environment.assert_not_called()
        client.delete_environment.assert_not_called()

    async def test_sync_environments_creates_before_delete(self) -> None:
        client = await self._sync(['development', 'production', 'old-env'])
        names = [
            name
            for name, *_ in client.mock_calls
            if name in ('create_environment', 'delete_environment')
        ]
        self.assertEqual(names, ['create_environment', 'delete_environment'])

    async def test_sync_environments_no_delete_after_create_fails(
        self,
    ) -> None:
        client = mock.AsyncMock()
        client.get_repository_environments.return_value = [
            models.GitHubEnvironment(
                id=1, name='old-env', created_at='2024-01-01T00:00:00Z'
            )
        ]
        client.create_environment.side_effect = httpx.HTTPError('failed')
        with (
            mock.patch(
                'imbi.swarm.actions.github.clients.GitHub',
                return_value=client,
            ),
            self.assertRaises(RuntimeError),
        ):
            await self.github_actions.execute(
                models.WorkflowGitHubAction(
                    name='sync-envs',
                    type='github',
                    command=models.WorkflowGitHubCommand.sync_environments,
                )
            )
        client.delete_environment.assert_not_called()

    async def test_update_repository_refreshes_context(self) -> None:
        """A later update compares with the values of an earlier one."""
        self.github_repository.description = 'old'
        self.github_repository.model_copy.side_effect = lambda update: (
            mock.Mock(
                spec=models.GitHubRepository,
                full_name='test-org/test-repo',
                **update,
            )
        )
        client = mock.AsyncMock()
        with mock.patch(
            'imbi.swarm.actions.github.clients.GitHub', return_value=client
        ):
            for value in ('new', 'old'):
                await self.github_actions.execute(
                    models.WorkflowGitHubAction(
                        name='update',
                        type='github',
                        command=models.WorkflowGitHubCommand.update_repository,
                        attributes={'description': value},
                    )
                )
        self.assertEqual(
            [
                c.kwargs['attributes']
                for c in client.update_repository.mock_calls
            ],
            [{'description': 'new'}, {'description': 'old'}],
        )

    async def test_sync_environments_no_environments_in_imbi(self) -> None:
        """Test sync with None environments deletes all GitHub envs."""
        # Create context with no environments (None)
        imbi_project_no_envs = factories.make_project(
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
        )

        context_no_envs = models.WorkflowContext(
            workflow=self.workflow,
            imbi_project=imbi_project_no_envs,
            github_repository=self.github_repository,
            working_directory=self.working_directory,
        )

        github_actions_no_envs = github.GitHubActions(
            self.configuration, context_no_envs, verbose=True
        )

        action = models.WorkflowGitHubAction(
            name='sync-envs',
            type='github',
            command=models.WorkflowGitHubCommand.sync_environments,
        )

        # Mock GitHub client with existing environments
        mock_github_client = mock.AsyncMock()
        mock_github_client.get_repository_environments.return_value = [
            models.GitHubEnvironment(
                id=1, name='old-env', created_at='2024-01-01T00:00:00Z'
            )
        ]

        with mock.patch(
            'imbi.swarm.actions.github.clients.GitHub',
            return_value=mock_github_client,
        ):
            await github_actions_no_envs.execute(action)

        # Should fetch environments and delete the existing one
        mock_github_client.get_repository_environments.assert_called_once()
        mock_github_client.delete_environment.assert_called_once_with(
            'test-org', 'test-repo', 'old-env'
        )
        mock_github_client.create_environment.assert_not_called()

    async def test_sync_environments_no_github_repository(self) -> None:
        """Test sync raises error when no GitHub repository in context."""
        # Create context without GitHub repository
        context_no_github = models.WorkflowContext(
            workflow=self.workflow,
            imbi_project=self.imbi_project,
            github_repository=None,
            working_directory=self.working_directory,
        )

        github_actions_no_repo = github.GitHubActions(
            self.configuration, context_no_github, verbose=True
        )

        action = models.WorkflowGitHubAction(
            name='sync-envs',
            type='github',
            command=models.WorkflowGitHubCommand.sync_environments,
        )

        with self.assertRaises(ValueError) as ctx:
            await github_actions_no_repo.execute(action)

        self.assertIn('No GitHub repository', str(ctx.exception))

    async def test_sync_environments_repository_not_found(self) -> None:
        """Test sync handles repository not found error."""
        action = models.WorkflowGitHubAction(
            name='sync-envs',
            type='github',
            command=models.WorkflowGitHubCommand.sync_environments,
        )

        # Mock GitHub client to raise not found error
        mock_github_client = mock.AsyncMock()
        mock_github_client.get_repository_environments.side_effect = (
            errors.GitHubNotFoundError('Repository not found')
        )

        with (
            mock.patch(
                'imbi.swarm.actions.github.clients.GitHub',
                return_value=mock_github_client,
            ),
            self.assertRaises(RuntimeError) as ctx,
        ):
            await self.github_actions.execute(action)

        self.assertIn('Environment sync failed', str(ctx.exception))
        self.assertIn(
            'Repository test-org/test-repo not found', str(ctx.exception)
        )

    async def test_sync_environments_http_error(self) -> None:
        """Test sync handles generic HTTP errors."""
        action = models.WorkflowGitHubAction(
            name='sync-envs',
            type='github',
            command=models.WorkflowGitHubCommand.sync_environments,
        )

        # Mock GitHub client to raise HTTP error
        mock_github_client = mock.AsyncMock()
        mock_github_client.get_repository_environments.side_effect = (
            httpx.HTTPStatusError(
                'Server error',
                request=mock.Mock(),
                response=mock.Mock(status_code=500),
            )
        )

        with (
            mock.patch(
                'imbi.swarm.actions.github.clients.GitHub',
                return_value=mock_github_client,
            ),
            self.assertRaises(RuntimeError) as ctx,
        ):
            await self.github_actions.execute(action)

        self.assertIn('Environment sync failed', str(ctx.exception))

    async def test_sync_environments_exact_match(self) -> None:
        """Test sync with exact slug matches (no creates/deletes)."""
        action = models.WorkflowGitHubAction(
            name='sync-envs',
            type='github',
            command=models.WorkflowGitHubCommand.sync_environments,
        )

        # Mock GitHub client with exact slug matches
        mock_github_client = mock.AsyncMock()
        mock_github_client.get_repository_environments.return_value = [
            models.GitHubEnvironment(
                id=1, name='development', created_at='2024-01-01T00:00:00Z'
            ),
            models.GitHubEnvironment(
                id=2, name='staging', created_at='2024-01-01T00:00:00Z'
            ),
            models.GitHubEnvironment(
                id=3, name='production', created_at='2024-01-01T00:00:00Z'
            ),
        ]

        with mock.patch(
            'imbi.swarm.actions.github.clients.GitHub',
            return_value=mock_github_client,
        ):
            await self.github_actions.execute(action)

        # Should not create or delete (all match exactly)
        mock_github_client.create_environment.assert_not_called()
        mock_github_client.delete_environment.assert_not_called()

    async def test_sync_environments_partial_failure(self) -> None:
        """Test sync handles partial failures during create/delete."""
        action = models.WorkflowGitHubAction(
            name='sync-envs',
            type='github',
            command=models.WorkflowGitHubCommand.sync_environments,
        )

        # Mock GitHub client
        mock_github_client = mock.AsyncMock()
        mock_github_client.get_repository_environments.return_value = [
            models.GitHubEnvironment(
                id=1, name='old-env', created_at='2024-01-01T00:00:00Z'
            )
        ]

        # Mock delete to fail
        mock_github_client.delete_environment.side_effect = httpx.HTTPError(
            'Delete failed'
        )

        # Mock create to succeed
        mock_github_client.create_environment.return_value = (
            models.GitHubEnvironment(
                id=2, name='development', created_at='2024-01-01T00:00:00Z'
            )
        )

        with (
            mock.patch(
                'imbi.swarm.actions.github.clients.GitHub',
                return_value=mock_github_client,
            ),
            self.assertRaises(RuntimeError) as ctx,
        ):
            await self.github_actions.execute(action)

        self.assertIn('Environment sync failed', str(ctx.exception))

    async def test_sync_environments_empty_imbi_list(self) -> None:
        """Test sync with empty environments list deletes all GitHub envs."""
        # Create project with empty list (not None)
        imbi_project_empty = factories.make_project(
            id='proj_123',
            description='Test project',
            environments=[],
            attributes=None,
            links=None,
            name='test-project',
            team_name='test-namespace',
            team_slug='test-namespace',
            score=None,
            project_type_slugs=['api'],
            slug='test-project',
        )

        context_empty = models.WorkflowContext(
            workflow=self.workflow,
            imbi_project=imbi_project_empty,
            github_repository=self.github_repository,
            working_directory=self.working_directory,
        )

        github_actions_empty = github.GitHubActions(
            self.configuration, context_empty, verbose=True
        )

        action = models.WorkflowGitHubAction(
            name='sync-envs',
            type='github',
            command=models.WorkflowGitHubCommand.sync_environments,
        )

        # Mock GitHub client with existing environments
        mock_github_client = mock.AsyncMock()
        mock_github_client.get_repository_environments.return_value = [
            models.GitHubEnvironment(
                id=1, name='old-env-1', created_at='2024-01-01T00:00:00Z'
            ),
            models.GitHubEnvironment(
                id=2, name='old-env-2', created_at='2024-01-01T00:00:00Z'
            ),
        ]

        with mock.patch(
            'imbi.swarm.actions.github.clients.GitHub',
            return_value=mock_github_client,
        ):
            await github_actions_empty.execute(action)

        # Should fetch environments and delete all existing ones
        mock_github_client.get_repository_environments.assert_called_once()
        self.assertEqual(mock_github_client.delete_environment.call_count, 2)
        mock_github_client.create_environment.assert_not_called()

    async def test_execute_unsupported_command(self) -> None:
        """Test execute raises error for unsupported command."""
        # Create action with invalid command (using mock)
        action = mock.Mock(spec=models.WorkflowGitHubAction)
        action.command = 'invalid_command'
        action.name = 'test-action'

        with self.assertRaises(RuntimeError) as ctx:
            await self.github_actions.execute(action)

        self.assertIn('Unsupported command', str(ctx.exception))

    async def test_sync_environments_sorted_order(self) -> None:
        """Test environments are sorted alphabetically in logs."""
        # Create project with unsorted environments
        imbi_project_unsorted = factories.make_project(
            id='proj_123',
            description='Test project',
            environments=[
                models.ImbiEnvironment(name='Staging', slug='staging'),
                models.ImbiEnvironment(name='Production', slug='production'),
                models.ImbiEnvironment(name='Development', slug='development'),
            ],
            name='test-project',
            team_slug='test-namespace',
            team_name='test-namespace',
            project_type_slugs=['api'],
            slug='test-project',
        )

        context_unsorted = models.WorkflowContext(
            workflow=self.workflow,
            imbi_project=imbi_project_unsorted,
            github_repository=self.github_repository,
            working_directory=self.working_directory,
        )

        github_actions_unsorted = github.GitHubActions(
            self.configuration, context_unsorted, verbose=True
        )

        action = models.WorkflowGitHubAction(
            name='sync-envs',
            type='github',
            command=models.WorkflowGitHubCommand.sync_environments,
        )

        # Mock GitHub client
        mock_github_client = mock.AsyncMock()
        mock_github_client.get_repository_environments.return_value = []

        with mock.patch(
            'imbi.swarm.actions.github.clients.GitHub',
            return_value=mock_github_client,
        ):
            await github_actions_unsorted.execute(action)

        # Verify the environments were sorted when passed to sync function
        # The call should have ['development', 'production', 'staging']
        # Check that create was called with sorted environments
        # (In this case, they should all be created since GitHub has none)
        self.assertEqual(mock_github_client.create_environment.call_count, 3)

        # Verify order by checking call arguments
        calls = mock_github_client.create_environment.call_args_list
        env_names = [
            call.args[2] if call.args else call.kwargs['env_name']
            for call in calls
        ]
        self.assertEqual(env_names, ['development', 'production', 'staging'])
