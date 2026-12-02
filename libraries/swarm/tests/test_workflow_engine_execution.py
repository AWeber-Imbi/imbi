"""Tests for workflow_engine.py execution logic.

Covers setup, initialization, primary stage execution, pull request creation,
and followup stage cycling.
"""

# ruff: noqa: E501

import datetime
import pathlib
import tempfile
import unittest
from unittest import mock

from imbi.swarm import models, workflow_engine
from libraries.swarm.tests import base, factories


def create_mock_github_repository(
    id: int = 456,
    name: str = 'test-repo',
    full_name: str = 'org/test-repo',
    description: str = 'Test repository',
    private: bool = False,
    default_branch: str = 'main',
) -> models.GitHubRepository:
    """Create a GitHubRepository with all required fields for testing."""
    return models.GitHubRepository(
        id=id,
        node_id='MDEwOlJlcG9zaXRvcnl7aWR9',
        name=name,
        full_name=full_name,
        owner=models.GitHubUser(
            login='testuser',
            id=1,
            node_id='MDQ6VXNlcjE=',
            avatar_url='https://github.com/images/error/testuser.png',
            gravatar_id='',
            url='https://api.github.com/users/testuser',
            html_url='https://github.com/testuser',
            type='User',
            site_admin=False,
        ),
        private=private,
        html_url=f'https://github.com/{full_name}',
        description=description,
        fork=False,
        url=f'https://api.github.com/repos/{full_name}',
        default_branch=default_branch,
        clone_url=f'https://github.com/{full_name}.git',
        ssh_url=f'git@github.com:{full_name}.git',
        git_url=f'git://github.com/{full_name}.git',
        archived=False,
        disabled=False,
    )


class WorkflowEngineSetupTestCase(base.AsyncTestCase):
    """Test cases for WorkflowEngine setup and initialization."""

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch(
            'imbi.swarm.git.get_head_commit',
            new_callable=mock.AsyncMock,
            return_value='abc123',
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = base.configuration(
            claude=models.ClaudeAgentConfiguration(enabled=True),
            github=models.GitHubConfiguration(),
            imbi=models.ImbiConfiguration(
                organization='test-org',
            ),
        )
        self.workflow = models.Workflow(
            path=pathlib.Path('/mock/workflow'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow', actions=[]
            ),
        )
        self.project = factories.make_project(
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

    async def test_init_validates_claude_requirement_for_claude_actions(
        self,
    ) -> None:
        """Test that __init__ raises error when Claude action exists but Claude disabled."""
        workflow = models.Workflow(
            path=pathlib.Path('/mock/workflow'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow',
                actions=[
                    models.WorkflowClaudeAction(
                        name='claude-action',
                        type=models.WorkflowActionTypes.claude,
                        task_prompt='prompts/task.md.j2',
                    )
                ],
            ),
        )
        config_no_claude = base.configuration(
            claude=models.ClaudeAgentConfiguration(enabled=False),
            github=models.GitHubConfiguration(),
            imbi=models.ImbiConfiguration(
                organization='test-org',
            ),
        )

        with self.assertRaisesRegex(
            RuntimeError,
            'Workflow requires Claude Code, but it is not enabled',
        ):
            workflow_engine.WorkflowEngine(config_no_claude, workflow)

    async def test_init_validates_claude_requirement_for_pr_creation(
        self,
    ) -> None:
        """Test that __init__ raises error when PR creation enabled but Claude disabled."""
        workflow = models.Workflow(
            path=pathlib.Path('/mock/workflow'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow',
                actions=[],
                github=models.WorkflowGitHub(create_pull_request=True),
            ),
        )
        config_no_claude = base.configuration(
            claude=models.ClaudeAgentConfiguration(enabled=False),
            github=models.GitHubConfiguration(),
            imbi=models.ImbiConfiguration(
                organization='test-org',
            ),
        )

        with self.assertRaisesRegex(
            RuntimeError,
            'Workflow requires Claude Code, but it is not enabled',
        ):
            workflow_engine.WorkflowEngine(config_no_claude, workflow)

    async def test_setup_workflow_run_creates_directory_structure(
        self,
    ) -> None:
        """Test that _setup_workflow_run creates proper directory structure."""
        with tempfile.TemporaryDirectory() as temp_dir:
            working_dir = pathlib.Path(temp_dir)
            engine = workflow_engine.WorkflowEngine(self.config, self.workflow)

            context = engine._setup_workflow_run(
                self.project, str(working_dir), None
            )

            # Check directory structure
            self.assertTrue((working_dir / 'workflow').is_symlink())
            self.assertTrue((working_dir / 'extracted').exists())
            self.assertTrue((working_dir / 'repository').exists())

            # Check context values
            self.assertEqual(context.imbi_project, self.project)
            self.assertEqual(context.working_directory, working_dir)
            self.assertIsNone(context.starting_commit)
            self.assertFalse(context.has_repository_changes)

    async def test_setup_workflow_run_raises_on_symlink_failure(self) -> None:
        """Test that _setup_workflow_run raises if symlink creation fails."""
        with tempfile.TemporaryDirectory() as temp_dir:
            working_dir = pathlib.Path(temp_dir)

            # Create a regular file where symlink should be to trigger an error
            workflow_link = working_dir / 'workflow'
            workflow_link.write_text('blocking file')

            engine = workflow_engine.WorkflowEngine(self.config, self.workflow)

            # symlink_to raises FileExistsError before is_symlink check
            with self.assertRaises(FileExistsError):
                engine._setup_workflow_run(
                    self.project, str(working_dir), None
                )


class WorkflowEnginePrimaryStageTestCase(base.AsyncTestCase):
    """Test cases for primary stage execution."""

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch(
            'imbi.swarm.git.get_head_commit',
            new_callable=mock.AsyncMock,
            return_value='abc123',
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.working_directory = pathlib.Path(self.temp_dir.name)

        self.config = base.configuration(
            claude=models.ClaudeAgentConfiguration(enabled=True),
            github=models.GitHubConfiguration(),
            imbi=models.ImbiConfiguration(
                organization='test-org',
            ),
        )

        self.workflow = models.Workflow(
            path=pathlib.Path('/mock/workflow'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow',
                git=models.WorkflowGit(clone=False),
                actions=[
                    models.WorkflowShellAction(
                        name='action-1',
                        type=models.WorkflowActionTypes.shell,
                        command='echo test',
                    )
                ],
            ),
        )

        self.project = factories.make_project(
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

    def tearDown(self) -> None:
        super().tearDown()
        self.temp_dir.cleanup()

    async def test_execute_single_action_success(self) -> None:
        """Test successful execution of a single action."""
        # Create repository directory
        (self.working_directory / 'repository').mkdir(parents=True)

        engine = workflow_engine.WorkflowEngine(self.config, self.workflow)

        with (
            mock.patch.object(engine, '_setup_workflow_run') as mock_setup,
            mock.patch.object(
                engine.condition_checker, 'check_remote', return_value=True
            ),
            mock.patch.object(
                engine.condition_checker, 'check', return_value=True
            ),
            mock.patch.object(
                engine.actions, 'execute', new_callable=mock.AsyncMock
            ) as mock_execute,
            mock.patch.object(engine.committer, 'commit', return_value=False),
        ):
            mock_context = models.WorkflowContext(
                workflow=self.workflow,
                imbi_project=self.project,
                working_directory=self.working_directory,
                github_repository=create_mock_github_repository(
                    default_branch='develop'
                ),
            )
            mock_setup.return_value = mock_context

            result = await engine.execute(self.project)

            self.assertEqual(result.state, models.ProjectRunState.succeeded)
            mock_execute.assert_called_once()

    async def test_execute_skips_action_when_filter_fails(self) -> None:
        """Test that action is skipped when filter doesn't match."""
        workflow = models.Workflow(
            path=pathlib.Path('/mock/workflow'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow',
                git=models.WorkflowGit(clone=False),
                actions=[
                    models.WorkflowShellAction(
                        name='action-1',
                        type=models.WorkflowActionTypes.shell,
                        command='echo test',
                        filter=models.WorkflowFilter(
                            project_types=['different-type']
                        ),
                    )
                ],
            ),
        )

        engine = workflow_engine.WorkflowEngine(self.config, workflow)

        with (
            mock.patch.object(engine, '_setup_workflow_run') as mock_setup,
            mock.patch.object(
                engine.condition_checker, 'check_remote', return_value=True
            ),
            mock.patch.object(
                engine.condition_checker, 'check', return_value=True
            ),
            mock.patch.object(
                engine.actions, 'execute', new_callable=mock.AsyncMock
            ) as mock_execute,
        ):
            mock_context = models.WorkflowContext(
                workflow=workflow,
                imbi_project=self.project,
                working_directory=self.working_directory,
                github_repository=create_mock_github_repository(
                    default_branch='develop'
                ),
            )
            mock_setup.return_value = mock_context

            result = await engine.execute(self.project)

            self.assertEqual(result.state, models.ProjectRunState.succeeded)
            mock_execute.assert_not_called()

    async def test_execute_skips_action_when_condition_fails(self) -> None:
        """Test that action is skipped when condition check fails."""
        workflow = models.Workflow(
            path=pathlib.Path('/mock/workflow'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow',
                git=models.WorkflowGit(clone=False),
                actions=[
                    models.WorkflowShellAction(
                        name='action-1',
                        type=models.WorkflowActionTypes.shell,
                        command='echo test',
                        conditions=[
                            models.WorkflowCondition(
                                file_exists='nonexistent.txt'
                            )
                        ],
                    )
                ],
            ),
        )

        engine = workflow_engine.WorkflowEngine(self.config, workflow)

        with (
            mock.patch.object(engine, '_setup_workflow_run') as mock_setup,
            mock.patch.object(
                engine.condition_checker, 'check_remote', return_value=True
            ),
            # First call (workflow-level conditions) returns True, second call (action-level) returns False
            mock.patch.object(
                engine.condition_checker, 'check', side_effect=[True, False]
            ),
            mock.patch.object(
                engine.actions, 'execute', new_callable=mock.AsyncMock
            ) as mock_execute,
        ):
            mock_context = models.WorkflowContext(
                workflow=workflow,
                imbi_project=self.project,
                working_directory=self.working_directory,
                github_repository=create_mock_github_repository(
                    default_branch='develop'
                ),
            )
            mock_setup.return_value = mock_context

            result = await engine.execute(self.project)

            self.assertEqual(result.state, models.ProjectRunState.succeeded)
            mock_execute.assert_not_called()

    async def test_action_condition_type_is_used(self) -> None:
        """The action condition_type, not the workflow one, is checked."""
        conditions = [models.WorkflowCondition(file_exists='a.txt')]
        action = models.WorkflowShellAction(
            name='action-1',
            type=models.WorkflowActionTypes.shell,
            command='echo test',
            conditions=conditions,
            condition_type=models.WorkflowConditionType.any,
        )
        engine = workflow_engine.WorkflowEngine(self.config, self.workflow)
        context = models.WorkflowContext(
            workflow=self.workflow,
            imbi_project=self.project,
            working_directory=self.working_directory,
        )
        with (
            mock.patch.object(
                engine.condition_checker, 'check', return_value=True
            ) as check,
            mock.patch.object(
                engine.condition_checker, 'check_remote', return_value=True
            ) as check_remote,
            mock.patch.object(
                engine.actions, 'execute', new_callable=mock.AsyncMock
            ),
        ):
            await engine._run_action(context, action, 'primary')

        any_ = models.WorkflowConditionType.any
        check.assert_called_once_with(context, any_, conditions)
        check_remote.assert_awaited_once_with(context, any_, conditions)

    async def _run_mixed_any_action(
        self, local: bool, remote: bool
    ) -> tuple[bool, mock.AsyncMock]:
        """Run an action with 'any' over a local and a remote condition."""
        remote_condition = models.WorkflowCondition(remote_file_exists='r')
        action = models.WorkflowShellAction(
            name='action-1',
            type=models.WorkflowActionTypes.shell,
            command='echo test',
            conditions=[
                models.WorkflowCondition(file_exists='a.txt'),
                remote_condition,
            ],
            condition_type=models.WorkflowConditionType.any,
        )
        engine = workflow_engine.WorkflowEngine(self.config, self.workflow)
        context = models.WorkflowContext(
            workflow=self.workflow,
            imbi_project=self.project,
            working_directory=self.working_directory,
        )
        with (
            mock.patch.object(
                engine.condition_checker, 'check', return_value=local
            ),
            mock.patch.object(
                engine.condition_checker, 'check_remote', return_value=remote
            ) as check_remote,
            mock.patch.object(
                engine.actions, 'execute', new_callable=mock.AsyncMock
            ),
        ):
            executed = await engine._run_action(context, action, 'primary')
        if check_remote.await_count:
            check_remote.assert_awaited_once_with(
                context, action.condition_type, [remote_condition]
            )
        return executed, check_remote

    async def test_any_runs_on_remote_match_only(self) -> None:
        """Under 'any', a remote match runs the action."""
        executed, _ = await self._run_mixed_any_action(False, True)
        self.assertTrue(executed)

    async def test_any_runs_on_local_match_only(self) -> None:
        """Under 'any', a local match runs the action, with no remote call."""
        executed, check_remote = await self._run_mixed_any_action(True, False)
        self.assertTrue(executed)
        check_remote.assert_not_awaited()

    async def test_any_skips_when_no_phase_matches(self) -> None:
        """Under 'any', the action is skipped only if both phases fail."""
        executed, _ = await self._run_mixed_any_action(False, False)
        self.assertFalse(executed)

    async def test_skipped_error_handler_is_not_recovery(self) -> None:
        """An error handler that is skipped does not recover the action."""
        handler = models.WorkflowShellAction(
            name='handler',
            type=models.WorkflowActionTypes.shell,
            command='echo fix',
            stage=models.WorkflowActionStage.on_error,
            committable=False,
            recovery_behavior=models.ErrorRecoveryBehavior.skip,
        )
        engine = workflow_engine.WorkflowEngine(self.config, self.workflow)
        context = models.WorkflowContext(
            workflow=self.workflow,
            imbi_project=self.project,
            working_directory=self.working_directory,
        )
        with mock.patch.object(engine, '_execute_action', return_value=False):
            result = await engine._recover(
                context,
                self.workflow.configuration.actions[0],
                handler,
                RuntimeError('boom'),
                'primary',
            )
        self.assertEqual(result, 'failed')

    async def test_execute_committable_action_makes_commit(self) -> None:
        """Test that committable action triggers commit."""
        # Create repository directory for the action to run in
        (self.working_directory / 'repository').mkdir(parents=True)

        workflow = models.Workflow(
            path=pathlib.Path('/mock/workflow'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow',
                git=models.WorkflowGit(clone=False),
                github=models.WorkflowGitHub(create_pull_request=False),
                actions=[
                    models.WorkflowShellAction(
                        name='action-1',
                        type=models.WorkflowActionTypes.shell,
                        command='echo test',
                        committable=True,
                    )
                ],
            ),
        )

        engine = workflow_engine.WorkflowEngine(self.config, workflow)

        with (
            mock.patch.object(engine, '_setup_workflow_run') as mock_setup,
            mock.patch.object(
                engine.condition_checker, 'check_remote', return_value=True
            ),
            mock.patch.object(
                engine.condition_checker, 'check', return_value=True
            ),
            mock.patch.object(
                engine.actions, 'execute', new_callable=mock.AsyncMock
            ),
            mock.patch.object(
                engine.committer, 'commit', return_value=True
            ) as mock_commit,
        ):
            mock_context = models.WorkflowContext(
                workflow=workflow,
                imbi_project=self.project,
                working_directory=self.working_directory,
                github_repository=create_mock_github_repository(
                    default_branch='develop'
                ),
            )
            mock_setup.return_value = mock_context

            result = await engine.execute(self.project)

            self.assertEqual(result.state, models.ProjectRunState.succeeded)
            mock_commit.assert_called_once()
            self.assertTrue(mock_context.has_repository_changes)

    async def test_execute_returns_false_when_remote_conditions_not_met(
        self,
    ) -> None:
        """Test that execute returns False when remote conditions fail."""
        engine = workflow_engine.WorkflowEngine(self.config, self.workflow)

        with (
            mock.patch.object(engine, '_setup_workflow_run'),
            mock.patch.object(
                engine.condition_checker, 'check_remote', return_value=False
            ),
        ):
            result = await engine.execute(self.project)

            self.assertEqual(result.state, models.ProjectRunState.skipped)

    async def test_execute_returns_false_when_local_conditions_not_met(
        self,
    ) -> None:
        """Test that execute returns False when local conditions fail."""
        engine = workflow_engine.WorkflowEngine(self.config, self.workflow)

        with (
            mock.patch.object(engine, '_setup_workflow_run'),
            mock.patch.object(
                engine.condition_checker, 'check_remote', return_value=True
            ),
            mock.patch.object(
                engine.condition_checker, 'check', return_value=False
            ),
        ):
            result = await engine.execute(self.project)

            self.assertEqual(result.state, models.ProjectRunState.skipped)

    async def test_execute_any_remote_match_skips_local_check(self) -> None:
        """Under 'any', a remote match is enough for the workflow."""
        remote_condition = models.WorkflowCondition(remote_file_exists='r')
        workflow = models.Workflow(
            path=pathlib.Path('/mock/workflow'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow',
                git=models.WorkflowGit(clone=False),
                condition_type=models.WorkflowConditionType.any,
                conditions=[
                    models.WorkflowCondition(file_exists='a.txt'),
                    remote_condition,
                ],
                actions=[],
            ),
        )
        engine = workflow_engine.WorkflowEngine(self.config, workflow)

        with (
            mock.patch.object(engine, '_setup_workflow_run'),
            mock.patch.object(
                engine.condition_checker, 'check_remote', return_value=True
            ) as check_remote,
            mock.patch.object(
                engine.condition_checker, 'check', return_value=False
            ) as check,
            # The run passes the condition gate and reaches the actions
            mock.patch.object(
                engine, '_run_actions', side_effect=RuntimeError('reached')
            ),
            self.assertRaisesRegex(RuntimeError, 'reached'),
        ):
            await engine.execute(self.project)

        check.assert_not_called()
        self.assertEqual(check_remote.await_args.args[2], [remote_condition])

    async def test_execute_clones_repository_when_configured(self) -> None:
        """Test that repository is cloned when git.clone=True."""
        workflow = models.Workflow(
            path=pathlib.Path('/mock/workflow'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow',
                git=models.WorkflowGit(clone=True, starting_branch='main'),
                actions=[],
            ),
        )

        github_repo = create_mock_github_repository()

        engine = workflow_engine.WorkflowEngine(self.config, workflow)

        with (
            mock.patch.object(engine, '_setup_workflow_run') as mock_setup,
            mock.patch.object(
                engine.condition_checker, 'check_remote', return_value=True
            ),
            mock.patch.object(
                engine.condition_checker, 'check', return_value=True
            ),
            mock.patch(
                'imbi.swarm.git.clone_repository',
                return_value='commit-abc',
            ) as mock_clone,
        ):
            mock_context = models.WorkflowContext(
                workflow=workflow,
                imbi_project=self.project,
                working_directory=self.working_directory,
                github_repository=github_repo,
            )
            mock_setup.return_value = mock_context

            result = await engine.execute(self.project, github_repo)

            self.assertEqual(result.state, models.ProjectRunState.succeeded)
            mock_clone.assert_called_once()
            self.assertEqual(mock_context.starting_commit, 'commit-abc')


class WorkflowEnginePullRequestTestCase(base.AsyncTestCase):
    """Test cases for pull request creation."""

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch(
            'imbi.swarm.git.get_head_commit',
            new_callable=mock.AsyncMock,
            return_value='abc123',
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.working_directory = pathlib.Path(self.temp_dir.name)

        self.config = base.configuration(
            claude=models.ClaudeAgentConfiguration(enabled=True),
            github=models.GitHubConfiguration(),
            imbi=models.ImbiConfiguration(
                organization='test-org',
            ),
        )

        self.workflow = models.Workflow(
            path=pathlib.Path('/mock/workflow'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow',
                slug='test-workflow',
                git=models.WorkflowGit(clone=False),
                github=models.WorkflowGitHub(create_pull_request=True),
                actions=[
                    models.WorkflowShellAction(
                        name='action-1',
                        type=models.WorkflowActionTypes.shell,
                        command='echo test',
                        committable=True,
                    )
                ],
            ),
        )

        self.project = factories.make_project(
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

        self.github_repo = create_mock_github_repository()

    def tearDown(self) -> None:
        super().tearDown()
        self.temp_dir.cleanup()

    async def test_create_pull_request_generates_branch_and_pr(self) -> None:
        """Test that _create_pull_request creates branch and PR."""
        # Create repository directory
        (self.working_directory / 'repository').mkdir(parents=True)

        # Create workflow with explicit slug to match expected branch name
        workflow_with_slug = models.Workflow(
            path=self.workflow.path,
            configuration=self.workflow.configuration,
            slug='test-workflow',
        )

        engine = workflow_engine.WorkflowEngine(
            self.config, workflow_with_slug
        )

        context = models.WorkflowContext(
            workflow=workflow_with_slug,
            imbi_project=self.project,
            working_directory=self.working_directory,
            starting_commit='commit-abc',
            github_repository=self.github_repo,
        )

        pr = models.GitHubPullRequest(
            id=789,
            number=42,
            title='Test PR',
            body='Test body',
            state='open',
            html_url='https://github.com/org/test-repo/pull/42',
            url='https://api.github.com/repos/org/test-repo/pulls/42',
            user=models.GitHubUser(
                login='testuser',
                id=1,
                node_id='MDQ6VXNlcjE=',
                avatar_url='https://github.com/images/error/testuser.png',
                gravatar_id='',
                url='https://api.github.com/users/testuser',
                html_url='https://github.com/testuser',
                type='User',
                site_admin=False,
            ),
            created_at=datetime.datetime.now(tz=datetime.UTC),
            updated_at=datetime.datetime.now(tz=datetime.UTC),
            head={'ref': 'imbi-automations/test-workflow', 'sha': 'abc123'},
            base={'ref': 'main', 'sha': 'def456'},
        )

        with (
            mock.patch(
                'imbi.swarm.git.create_branch',
                new_callable=mock.AsyncMock,
            ) as mock_create_branch,
            mock.patch(
                'imbi.swarm.git.get_commits_since',
                new_callable=mock.AsyncMock,
                return_value=models.GitCommitSummary(
                    total_commits=0,
                    commits=[],
                    files_affected=[],
                    commit_range='abc123..abc123',
                ),
            ),
            mock.patch('imbi.swarm.prompts.render', return_value='prompt'),
            mock.patch('imbi.swarm.claude.Claude') as mock_claude_class,
            mock.patch.object(
                engine.github,
                'create_pull_request',
                new_callable=mock.AsyncMock,
                return_value=pr,
            ) as mock_create_pr,
        ):
            mock_claude_instance = mock.Mock()
            mock_claude_instance.anthropic_query = mock.AsyncMock(
                return_value='PR body'
            )
            mock_claude_class.return_value = mock_claude_instance

            result_pr, branch_name = await engine._create_pull_request(context)

            self.assertEqual(result_pr, pr)
            self.assertEqual(branch_name, 'imbi-automations/test-workflow')
            self.assertEqual(self.config.broker.deleted, [])
            mock_create_branch.assert_called_once()
            self.assertEqual(
                self.config.broker.pushes,
                [
                    (
                        self.working_directory / 'repository',
                        'imbi-automations/test-workflow',
                        'abc123',
                    )
                ],
            )
            mock_create_pr.assert_called_once()
            self.assertEqual(
                mock_create_pr.call_args.kwargs['base_branch'], 'main'
            )

    async def test_create_pull_request_deletes_branch_when_replace_enabled(
        self,
    ) -> None:
        """Test that _create_pull_request deletes remote branch when replace_branch=True."""
        # Create repository directory
        (self.working_directory / 'repository').mkdir(parents=True)

        workflow = models.Workflow(
            path=pathlib.Path('/mock/workflow'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow',
                slug='test-workflow',
                git=models.WorkflowGit(clone=False),
                github=models.WorkflowGitHub(
                    create_pull_request=True, replace_branch=True
                ),
                actions=[],
            ),
        )

        engine = workflow_engine.WorkflowEngine(self.config, workflow)

        context = models.WorkflowContext(
            workflow=workflow,
            imbi_project=self.project,
            working_directory=self.working_directory,
            starting_commit='commit-abc',
            github_repository=self.github_repo,
        )

        pr = models.GitHubPullRequest(
            id=789,
            number=42,
            title='Test PR',
            body='Test body',
            state='open',
            html_url='https://github.com/org/test-repo/pull/42',
            url='https://api.github.com/repos/org/test-repo/pulls/42',
            user=models.GitHubUser(
                login='testuser',
                id=1,
                node_id='MDQ6VXNlcjE=',
                avatar_url='https://github.com/images/error/testuser.png',
                gravatar_id='',
                url='https://api.github.com/users/testuser',
                html_url='https://github.com/testuser',
                type='User',
                site_admin=False,
            ),
            created_at=datetime.datetime.now(tz=datetime.UTC),
            updated_at=datetime.datetime.now(tz=datetime.UTC),
            head={'ref': 'imbi-automations/test-workflow', 'sha': 'abc123'},
            base={'ref': 'main', 'sha': 'def456'},
        )

        with (
            mock.patch(
                'imbi.swarm.git.create_branch',
                new_callable=mock.AsyncMock,
            ),
            mock.patch(
                'imbi.swarm.git.get_commits_since',
                new_callable=mock.AsyncMock,
                return_value=models.GitCommitSummary(
                    total_commits=0,
                    commits=[],
                    files_affected=[],
                    commit_range='abc123..abc123',
                ),
            ),
            mock.patch('imbi.swarm.prompts.render', return_value='prompt'),
            mock.patch('imbi.swarm.claude.Claude') as mock_claude_class,
            mock.patch.object(
                engine.github,
                'create_pull_request',
                new_callable=mock.AsyncMock,
                return_value=pr,
            ),
        ):
            mock_claude_instance = mock.Mock()
            mock_claude_instance.anthropic_query = mock.AsyncMock(
                return_value='PR body'
            )
            mock_claude_class.return_value = mock_claude_instance

            await engine._create_pull_request(context)

            # The slug comes from the workflow path, /mock/workflow.
            self.assertEqual(
                self.config.broker.deleted, ['imbi-automations/workflow']
            )

    async def test_execute_creates_pr_when_changes_exist(self) -> None:
        """Test that execute creates PR when has_repository_changes=True."""
        # Create repository directory
        (self.working_directory / 'repository').mkdir(parents=True)

        engine = workflow_engine.WorkflowEngine(self.config, self.workflow)

        pr = models.GitHubPullRequest(
            id=789,
            number=42,
            title='Test PR',
            body='Test body',
            state='open',
            html_url='https://github.com/org/test-repo/pull/42',
            url='https://api.github.com/repos/org/test-repo/pulls/42',
            user=models.GitHubUser(
                login='testuser',
                id=1,
                node_id='MDQ6VXNlcjE=',
                avatar_url='https://github.com/images/error/testuser.png',
                gravatar_id='',
                url='https://api.github.com/users/testuser',
                html_url='https://github.com/testuser',
                type='User',
                site_admin=False,
            ),
            created_at=datetime.datetime.now(tz=datetime.UTC),
            updated_at=datetime.datetime.now(tz=datetime.UTC),
            head={'ref': 'imbi-automations/test-workflow', 'sha': 'abc123'},
            base={'ref': 'main', 'sha': 'def456'},
        )

        with (
            mock.patch.object(engine, '_setup_workflow_run') as mock_setup,
            mock.patch.object(
                engine.condition_checker, 'check_remote', return_value=True
            ),
            mock.patch.object(
                engine.condition_checker, 'check', return_value=True
            ),
            mock.patch.object(
                engine.actions, 'execute', new_callable=mock.AsyncMock
            ),
            mock.patch.object(engine.committer, 'commit', return_value=True),
            mock.patch.object(
                engine,
                '_create_pull_request',
                new_callable=mock.AsyncMock,
                return_value=(pr, 'imbi-automations/test-workflow'),
            ) as mock_create_pr,
        ):
            mock_context = models.WorkflowContext(
                workflow=self.workflow,
                imbi_project=self.project,
                working_directory=self.working_directory,
                github_repository=self.github_repo,
            )
            mock_setup.return_value = mock_context

            result = await engine.execute(self.project, self.github_repo)

            self.assertEqual(
                result.outcome, models.ProjectRunOutcome.pull_request
            )
            self.assertEqual(result.pull_request_url, pr.html_url)
            mock_create_pr.assert_called_once()
            self.assertEqual(mock_context.pull_request, pr)
            self.assertEqual(
                mock_context.pr_branch, 'imbi-automations/test-workflow'
            )

    async def test_execute_pushes_without_pr_when_pr_creation_disabled(
        self,
    ) -> None:
        """Test that execute pushes directly when create_pull_request=False."""
        workflow = models.Workflow(
            path=pathlib.Path('/mock/workflow'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow',
                git=models.WorkflowGit(clone=False),
                github=models.WorkflowGitHub(create_pull_request=False),
                actions=[
                    models.WorkflowShellAction(
                        name='action-1',
                        type=models.WorkflowActionTypes.shell,
                        command='echo test',
                        committable=True,
                    )
                ],
            ),
        )

        engine = workflow_engine.WorkflowEngine(self.config, workflow)

        with (
            mock.patch.object(engine, '_setup_workflow_run') as mock_setup,
            mock.patch.object(
                engine.condition_checker, 'check_remote', return_value=True
            ),
            mock.patch.object(
                engine.condition_checker, 'check', return_value=True
            ),
            mock.patch.object(
                engine.actions, 'execute', new_callable=mock.AsyncMock
            ),
            mock.patch.object(engine.committer, 'commit', return_value=True),
        ):
            mock_context = models.WorkflowContext(
                workflow=workflow,
                imbi_project=self.project,
                working_directory=self.working_directory,
                github_repository=create_mock_github_repository(
                    default_branch='develop'
                ),
            )
            mock_setup.return_value = mock_context

            result = await engine.execute(self.project)

            self.assertEqual(result.state, models.ProjectRunState.succeeded)
            self.assertEqual(result.outcome, models.ProjectRunOutcome.pushed)
            self.assertEqual(result.pushed_commit, 'abc123')
            self.assertEqual(
                self.config.broker.pushes,
                [(self.working_directory / 'repository', 'develop', 'abc123')],
            )


class WorkflowEngineFollowupStageTestCase(base.AsyncTestCase):
    """Test cases for followup stage execution."""

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch(
            'imbi.swarm.git.get_head_commit',
            new_callable=mock.AsyncMock,
            return_value='abc123',
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.working_directory = pathlib.Path(self.temp_dir.name)

        self.config = base.configuration(
            claude=models.ClaudeAgentConfiguration(enabled=True),
            github=models.GitHubConfiguration(),
            imbi=models.ImbiConfiguration(
                organization='test-org',
            ),
        )

        self.project = factories.make_project(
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

        self.pr = models.GitHubPullRequest(
            id=789,
            number=42,
            title='Test PR',
            body='Test body',
            state='open',
            html_url='https://github.com/org/test-repo/pull/42',
            url='https://api.github.com/repos/org/test-repo/pulls/42',
            user=models.GitHubUser(
                login='testuser',
                id=1,
                node_id='MDQ6VXNlcjE=',
                avatar_url='https://github.com/images/error/testuser.png',
                gravatar_id='',
                url='https://api.github.com/users/testuser',
                html_url='https://github.com/testuser',
                type='User',
                site_admin=False,
            ),
            created_at=datetime.datetime.now(tz=datetime.UTC),
            updated_at=datetime.datetime.now(tz=datetime.UTC),
            head={'ref': 'imbi-automations/test', 'sha': 'abc123'},
            base={'ref': 'main', 'sha': 'def456'},
        )

    def tearDown(self) -> None:
        super().tearDown()
        self.temp_dir.cleanup()

    async def test_execute_followup_stage_single_cycle_no_commits(
        self,
    ) -> None:
        """Test followup stage completes after single cycle with no commits."""
        # Create repository directory
        (self.working_directory / 'repository').mkdir(parents=True)

        workflow = models.Workflow(
            path=pathlib.Path('/mock/workflow'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow',
                slug='test-workflow',
                git=models.WorkflowGit(clone=False),
                github=models.WorkflowGitHub(create_pull_request=True),
                max_followup_cycles=3,
                actions=[
                    models.WorkflowShellAction(
                        name='primary-action',
                        type=models.WorkflowActionTypes.shell,
                        command='echo test',
                        stage=models.WorkflowActionStage.primary,
                        committable=True,
                    ),
                    models.WorkflowShellAction(
                        name='followup-action',
                        type=models.WorkflowActionTypes.shell,
                        command='echo followup',
                        stage=models.WorkflowActionStage.followup,
                        committable=False,
                    ),
                ],
            ),
        )

        engine = workflow_engine.WorkflowEngine(self.config, workflow)

        with (
            mock.patch.object(engine, '_setup_workflow_run') as mock_setup,
            mock.patch.object(
                engine.condition_checker, 'check_remote', return_value=True
            ),
            mock.patch.object(
                engine.condition_checker, 'check', return_value=True
            ),
            mock.patch.object(
                engine.actions, 'execute', new_callable=mock.AsyncMock
            ),
            mock.patch.object(
                engine.committer, 'commit', side_effect=[True, False]
            ),
            mock.patch.object(
                engine,
                '_create_pull_request',
                new_callable=mock.AsyncMock,
                return_value=(self.pr, 'imbi-automations/test'),
            ),
        ):
            mock_context = models.WorkflowContext(
                workflow=workflow,
                imbi_project=self.project,
                working_directory=self.working_directory,
                github_repository=create_mock_github_repository(
                    default_branch='develop'
                ),
            )
            mock_setup.return_value = mock_context

            result = await engine.execute(self.project)

            self.assertEqual(result.state, models.ProjectRunState.succeeded)
            # Followup action should be executed once (no cycling)
            self.assertEqual(engine.actions.execute.call_count, 2)

    async def test_execute_followup_stage_cycles_on_commits(self) -> None:
        """Test followup stage cycles when commits are made."""
        # Create repository directory
        (self.working_directory / 'repository').mkdir(parents=True)

        workflow = models.Workflow(
            path=pathlib.Path('/mock/workflow'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow',
                slug='test-workflow',
                git=models.WorkflowGit(clone=False),
                github=models.WorkflowGitHub(create_pull_request=True),
                max_followup_cycles=3,
                actions=[
                    models.WorkflowShellAction(
                        name='primary-action',
                        type=models.WorkflowActionTypes.shell,
                        command='echo test',
                        stage=models.WorkflowActionStage.primary,
                        committable=True,
                    ),
                    models.WorkflowShellAction(
                        name='followup-action',
                        type=models.WorkflowActionTypes.shell,
                        command='echo followup',
                        stage=models.WorkflowActionStage.followup,
                        committable=True,
                    ),
                ],
            ),
        )

        engine = workflow_engine.WorkflowEngine(self.config, workflow)

        # Simulate committer returning True twice, then False
        commit_results = [True, True, True, False]

        with (
            mock.patch.object(engine, '_setup_workflow_run') as mock_setup,
            mock.patch.object(
                engine.condition_checker, 'check_remote', return_value=True
            ),
            mock.patch.object(
                engine.condition_checker, 'check', return_value=True
            ),
            mock.patch.object(
                engine.actions, 'execute', new_callable=mock.AsyncMock
            ),
            mock.patch.object(
                engine.committer, 'commit', side_effect=commit_results
            ),
            mock.patch.object(
                engine,
                '_create_pull_request',
                new_callable=mock.AsyncMock,
                return_value=(self.pr, 'imbi-automations/test'),
            ),
            mock.patch.object(
                engine,
                '_refresh_pr_status',
                new_callable=mock.AsyncMock,
                return_value=self.pr,
            ) as mock_refresh,
        ):
            mock_context = models.WorkflowContext(
                workflow=workflow,
                imbi_project=self.project,
                working_directory=self.working_directory,
                github_repository=create_mock_github_repository(
                    default_branch='develop'
                ),
            )
            mock_setup.return_value = mock_context

            result = await engine.execute(self.project)

            self.assertEqual(result.state, models.ProjectRunState.succeeded)
            # Primary action (1) + followup action (3 cycles)
            self.assertEqual(engine.actions.execute.call_count, 4)
            # Refresh called after first two cycles (not after final cycle)
            self.assertEqual(mock_refresh.call_count, 2)

    async def test_execute_reports_followup_push(self) -> None:
        """A followup commit pushed to the default branch is the result."""
        (self.working_directory / 'repository').mkdir(parents=True)
        workflow = models.Workflow(
            path=pathlib.Path('/mock/workflow'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow',
                git=models.WorkflowGit(clone=False),
                github=models.WorkflowGitHub(create_pull_request=False),
                actions=[
                    models.WorkflowShellAction(
                        name='primary-action',
                        type=models.WorkflowActionTypes.shell,
                        command='echo test',
                    ),
                    models.WorkflowShellAction(
                        name='followup-action',
                        type=models.WorkflowActionTypes.shell,
                        command='echo followup',
                        stage=models.WorkflowActionStage.followup,
                    ),
                ],
            ),
        )
        engine = workflow_engine.WorkflowEngine(self.config, workflow)
        context = models.WorkflowContext(
            workflow=workflow,
            imbi_project=self.project,
            working_directory=self.working_directory,
            github_repository=create_mock_github_repository(),
        )
        with (
            mock.patch.object(
                engine, '_setup_workflow_run', return_value=context
            ),
            mock.patch.object(
                engine.actions, 'execute', new_callable=mock.AsyncMock
            ),
            mock.patch.object(
                engine.committer, 'commit', side_effect=[False, True, False]
            ),
            mock.patch.object(
                engine,
                '_push',
                new_callable=mock.AsyncMock,
                return_value='abc123',
            ) as mock_push,
        ):
            result = await engine.execute(self.project)

        mock_push.assert_awaited_once_with(context, 'main')
        self.assertEqual(result.outcome, models.ProjectRunOutcome.pushed)
        self.assertEqual(result.pushed_commit, 'abc123')

    async def test_execute_does_not_report_failed_followup_push(self) -> None:
        """A followup commit that the broker refused is not reported."""
        (self.working_directory / 'repository').mkdir(parents=True)
        workflow = models.Workflow(
            path=pathlib.Path('/mock/workflow'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow',
                git=models.WorkflowGit(clone=False),
                github=models.WorkflowGitHub(create_pull_request=False),
                actions=[
                    models.WorkflowShellAction(
                        name='followup-action',
                        type=models.WorkflowActionTypes.shell,
                        command='echo followup',
                        stage=models.WorkflowActionStage.followup,
                        ignore_errors=True,
                    ),
                ],
            ),
        )
        engine = workflow_engine.WorkflowEngine(self.config, workflow)
        context = models.WorkflowContext(
            workflow=workflow,
            imbi_project=self.project,
            working_directory=self.working_directory,
            github_repository=create_mock_github_repository(),
        )
        with (
            mock.patch.object(
                engine, '_setup_workflow_run', return_value=context
            ),
            mock.patch.object(
                engine.actions, 'execute', new_callable=mock.AsyncMock
            ),
            mock.patch.object(
                engine.committer, 'commit', side_effect=[True, False]
            ),
            mock.patch.object(
                engine,
                '_push',
                new_callable=mock.AsyncMock,
                side_effect=RuntimeError('push refused'),
            ),
        ):
            result = await engine.execute(self.project)

        self.assertEqual(result.outcome, models.ProjectRunOutcome.no_change)
        self.assertIsNone(result.pushed_commit)

    async def test_execute_followup_stage_raises_on_max_cycles(self) -> None:
        """Test that followup stage raises RuntimeError when max_cycles reached."""
        # Create repository directory
        (self.working_directory / 'repository').mkdir(parents=True)

        workflow = models.Workflow(
            path=pathlib.Path('/mock/workflow'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow',
                slug='test-workflow',
                git=models.WorkflowGit(clone=False),
                github=models.WorkflowGitHub(create_pull_request=True),
                max_followup_cycles=2,
                actions=[
                    models.WorkflowShellAction(
                        name='primary-action',
                        type=models.WorkflowActionTypes.shell,
                        command='echo test',
                        stage=models.WorkflowActionStage.primary,
                        committable=True,
                    ),
                    models.WorkflowShellAction(
                        name='followup-action',
                        type=models.WorkflowActionTypes.shell,
                        command='echo followup',
                        stage=models.WorkflowActionStage.followup,
                        committable=True,
                    ),
                ],
            ),
        )

        engine = workflow_engine.WorkflowEngine(self.config, workflow)

        with (
            mock.patch.object(engine, '_setup_workflow_run') as mock_setup,
            mock.patch.object(
                engine.condition_checker, 'check_remote', return_value=True
            ),
            mock.patch.object(
                engine.condition_checker, 'check', return_value=True
            ),
            mock.patch.object(
                engine.actions, 'execute', new_callable=mock.AsyncMock
            ),
            mock.patch.object(engine.committer, 'commit', return_value=True),
            mock.patch.object(
                engine,
                '_create_pull_request',
                new_callable=mock.AsyncMock,
                return_value=(self.pr, 'imbi-automations/test'),
            ),
            mock.patch.object(
                engine,
                '_refresh_pr_status',
                new_callable=mock.AsyncMock,
                return_value=self.pr,
            ),
        ):
            mock_context = models.WorkflowContext(
                workflow=workflow,
                imbi_project=self.project,
                working_directory=self.working_directory,
                github_repository=create_mock_github_repository(
                    default_branch='develop'
                ),
            )
            mock_setup.return_value = mock_context

            with self.assertRaisesRegex(
                RuntimeError, 'Followup stage reached max cycles'
            ):
                await engine.execute(self.project)


if __name__ == '__main__':
    unittest.main()
