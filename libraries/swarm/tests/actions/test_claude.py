"""Comprehensive tests for the ClaudeAction class."""

import pathlib
import tempfile
import unittest
from unittest import mock

from imbi.swarm import models
from imbi.swarm.actions import claude
from libraries.swarm.tests import base, factories


class ClaudeActionTestCase(base.AsyncTestCase):
    """Test cases for the ClaudeAction class."""

    def setUp(self) -> None:
        super().setUp()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.working_directory = pathlib.Path(self.temp_dir.name)
        self.config = base.configuration(
            claude=models.ClaudeAgentConfiguration(),
            git=models.GitConfiguration(
                user_name='Test Author', user_email='test@example.com'
            ),
            imbi=models.ImbiConfiguration(
                organization='test-org',
            ),
        )

        # Create required directory structure
        (self.working_directory / 'workflow').mkdir()
        (self.working_directory / 'extracted').mkdir()
        (self.working_directory / 'repository').mkdir()

        # Create mock workflow and context
        self.workflow = models.Workflow(
            path=pathlib.Path('/mock/workflow'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow', actions=[]
            ),
        )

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
            working_directory=self.working_directory,
        )

    def tearDown(self) -> None:
        super().tearDown()
        self.temp_dir.cleanup()

    def test_get_prompt_task_with_jinja2(self) -> None:
        """Test _get_prompt method for task agent with Jinja2 template."""
        with (
            mock.patch('claude_agent_sdk.ClaudeSDKClient'),
            mock.patch(
                'builtins.open',
                new_callable=mock.mock_open,
                read_data='Mock system prompt',
            ),
        ):
            claude_action = claude.ClaudeAction(
                self.config, self.context, verbose=True
            )

        action = models.WorkflowClaudeAction(
            name='test-action', type='claude', task_prompt='test-prompt.j2'
        )

        # Create Jinja2 template file
        template_content = 'Hello {{ imbi_project.name }}!'
        (self.working_directory / 'workflow' / 'test-prompt.j2').write_text(
            template_content
        )

        with (
            mock.patch(
                'imbi.swarm.prompts.render',
                return_value='Hello test-project!',
            ) as mock_render,
            mock.patch.object(
                claude_action.claude,
                'get_agent_prompt',
                return_value='# TASK AGENT\n\nExecute the task.',
            ),
        ):
            prompt = claude_action._get_prompt(
                action, models.ClaudeAgentType.task
            )

        self.assertIn('TASK AGENT', prompt)
        self.assertIn('Hello test-project!', prompt)
        mock_render.assert_called_once()

    def test_get_prompt_validator_with_plain_text(self) -> None:
        """Test _get_prompt method for validator agent with plain text."""
        with (
            mock.patch('claude_agent_sdk.ClaudeSDKClient'),
            mock.patch(
                'builtins.open',
                new_callable=mock.mock_open,
                read_data='Mock system prompt',
            ),
        ):
            claude_action = claude.ClaudeAction(
                self.config, self.context, verbose=True
            )

        action = models.WorkflowClaudeAction(
            name='test-action',
            type='claude',
            task_prompt='test-prompt.md',
            validation_prompt='test-validation.md',
        )

        # Create plain text prompt file
        validation_content = 'Validate the generated code'
        (
            self.working_directory / 'workflow' / 'test-validation.md'
        ).write_text(validation_content)

        with mock.patch.object(
            claude_action.claude,
            'get_agent_prompt',
            return_value='# VALIDATION AGENT\n\nValidate the work.',
        ):
            prompt = claude_action._get_prompt(
                action, models.ClaudeAgentType.validation
            )

        self.assertIn('VALIDATION AGENT', prompt)
        self.assertIn('Validate the generated code', prompt)

    @mock.patch('imbi.swarm.claude.Claude.agent_query')
    @mock.patch('imbi.swarm.claude.Claude.get_agent_prompt')
    async def test_execute_cycle_success(
        self,
        mock_get_agent_prompt: mock.Mock,
        mock_agent_query: mock.AsyncMock,
    ) -> None:
        """Test successful execution cycle."""
        # Mock successful agent responses - task returns response,
        # validation returns response
        mock_agent_query.side_effect = [
            models.ClaudeAgentResponse(message='Success'),
            models.ClaudeAgentResponse(validated=True, errors=[]),
        ]
        mock_get_agent_prompt.return_value = '# AGENT\n\nDo the work.'

        with (
            mock.patch('claude_agent_sdk.ClaudeSDKClient'),
            mock.patch(
                'builtins.open',
                new_callable=mock.mock_open,
                read_data='Mock system prompt',
            ),
        ):
            claude_action = claude.ClaudeAction(
                self.config, self.context, verbose=True
            )

        action = models.WorkflowClaudeAction(
            name='test-action',
            type='claude',
            task_prompt='test-prompt.md',
            validation_prompt='test-validation.md',
        )

        # Create prompt files
        (self.working_directory / 'workflow' / 'test-prompt.md').write_text(
            'Task prompt'
        )
        (
            self.working_directory / 'workflow' / 'test-validation.md'
        ).write_text('Validation prompt')

        result = await claude_action._execute_cycle(action, cycle=1)

        self.assertTrue(result)
        self.assertEqual(mock_agent_query.call_count, 2)  # task + validator

    @mock.patch('imbi.swarm.claude.Claude.agent_query')
    @mock.patch('imbi.swarm.claude.Claude.get_agent_prompt')
    async def test_execute_cycle_skip_task_without_plan(
        self,
        mock_get_agent_prompt: mock.Mock,
        mock_agent_query: mock.AsyncMock,
    ) -> None:
        """A planning skip with no plan stops before the task agent."""
        mock_agent_query.side_effect = [
            models.ClaudeAgentResponse(skip_task=True),
        ]
        mock_get_agent_prompt.return_value = '# AGENT\n\nDo the work.'

        with (
            mock.patch('claude_agent_sdk.ClaudeSDKClient'),
            mock.patch(
                'builtins.open',
                new_callable=mock.mock_open,
                read_data='Mock system prompt',
            ),
        ):
            claude_action = claude.ClaudeAction(
                self.config, self.context, verbose=True
            )

        action = models.WorkflowClaudeAction(
            name='test-action',
            type='claude',
            planning_prompt='test-planning.md',
            task_prompt='test-prompt.md',
        )
        for name in ('test-planning.md', 'test-prompt.md'):
            (self.working_directory / 'workflow' / name).write_text('Prompt')

        result = await claude_action._execute_cycle(action, cycle=1)

        self.assertTrue(result)
        self.assertEqual(mock_agent_query.call_count, 1)  # planner only

    def _three_agent_action(self) -> models.WorkflowClaudeAction:
        for name in ('plan.md', 'task.md', 'validate.md'):
            (self.working_directory / 'workflow' / name).write_text('Prompt')
        return models.WorkflowClaudeAction(
            name='test-action',
            type='claude',
            planning_prompt='plan.md',
            task_prompt='task.md',
            validation_prompt='validate.md',
        )

    def _action_with_agents(self) -> claude.ClaudeAction:
        with mock.patch('claude_agent_sdk.ClaudeSDKClient'):
            return claude.ClaudeAction(self.config, self.context, verbose=True)

    @mock.patch('imbi.swarm.claude.Claude.agent_query')
    @mock.patch('imbi.swarm.claude.Claude.get_agent_prompt')
    async def test_skip_after_failed_validation_still_validates(
        self,
        mock_get_agent_prompt: mock.Mock,
        mock_agent_query: mock.AsyncMock,
    ) -> None:
        """A planning skip after a rejection does not skip validation."""
        mock_get_agent_prompt.return_value = '# AGENT'
        mock_agent_query.side_effect = [
            models.ClaudeAgentResponse(skip_task=True),
            models.ClaudeAgentResponse(validated=False, errors=['still bad']),
        ]
        claude_action = self._action_with_agents()
        claude_action.last_error = models.ClaudeAgentResponse(
            validated=False, errors=['bad']
        )

        result = await claude_action._execute_cycle(
            self._three_agent_action(), cycle=2
        )

        self.assertFalse(result)
        roles = [
            c.kwargs['agent_type'] for c in mock_agent_query.call_args_list
        ]
        self.assertEqual(
            roles,
            [
                models.ClaudeAgentType.planning,
                models.ClaudeAgentType.validation,
            ],
        )

    @mock.patch('imbi.swarm.claude.Claude.agent_query')
    @mock.patch('imbi.swarm.claude.Claude.get_agent_prompt')
    async def test_validation_without_verdict_is_not_success(
        self,
        mock_get_agent_prompt: mock.Mock,
        mock_agent_query: mock.AsyncMock,
    ) -> None:
        """A validation response that only has a message fails the cycle."""
        mock_get_agent_prompt.return_value = '# AGENT'
        mock_agent_query.side_effect = [
            models.ClaudeAgentResponse(plan=['step']),
            models.ClaudeAgentResponse(message='done'),
            models.ClaudeAgentResponse(message='looks fine'),
        ]
        claude_action = self._action_with_agents()

        result = await claude_action._execute_cycle(
            self._three_agent_action(), cycle=1
        )

        self.assertFalse(result)
        self.assertEqual(claude_action.task_message, 'done')

    @mock.patch('imbi.swarm.claude.Claude.agent_query')
    @mock.patch('imbi.swarm.claude.Claude.get_agent_prompt')
    async def test_successful_plan_is_kept_for_committer(
        self,
        mock_get_agent_prompt: mock.Mock,
        mock_agent_query: mock.AsyncMock,
    ) -> None:
        """The plan of a validated cycle reaches the commit context."""
        mock_get_agent_prompt.return_value = '# AGENT'
        mock_agent_query.side_effect = [
            models.ClaudeAgentResponse(plan=['step'], analysis='why'),
            models.ClaudeAgentResponse(message='done'),
            models.ClaudeAgentResponse(validated=True),
        ]
        claude_action = self._action_with_agents()

        await claude_action.execute(self._three_agent_action())

        commit_context = self.context.variables['_commit_context']
        self.assertEqual(commit_context['plan'], ['step'])
        self.assertEqual(commit_context['analysis'], 'why')

    @mock.patch('imbi.swarm.claude.Claude.agent_query')
    @mock.patch('imbi.swarm.claude.Claude.get_agent_prompt')
    async def test_execute_cycle_validation_failure(
        self,
        mock_get_agent_prompt: mock.Mock,
        mock_agent_query: mock.AsyncMock,
    ) -> None:
        """Test execution cycle with validation failure."""
        # Mock task agent completing, then validation failing
        mock_agent_query.side_effect = [
            models.ClaudeAgentResponse(message='Task completed'),
            models.ClaudeAgentResponse(validated=False, errors=['Error 1']),
        ]
        mock_get_agent_prompt.return_value = '# AGENT\n\nDo the work.'

        with (
            mock.patch('claude_agent_sdk.ClaudeSDKClient'),
            mock.patch(
                'builtins.open',
                new_callable=mock.mock_open,
                read_data='Mock system prompt',
            ),
        ):
            claude_action = claude.ClaudeAction(
                self.config, self.context, verbose=True
            )

        action = models.WorkflowClaudeAction(
            name='test-action',
            type='claude',
            task_prompt='test-prompt.md',
            validation_prompt='test-validation.md',
        )

        (self.working_directory / 'workflow' / 'test-prompt.md').write_text(
            'Task prompt'
        )
        (
            self.working_directory / 'workflow' / 'test-validation.md'
        ).write_text('Validation prompt')

        result = await claude_action._execute_cycle(action, cycle=1)

        self.assertFalse(result)
        self.assertEqual(mock_agent_query.call_count, 2)  # task + validation

    @mock.patch('imbi.swarm.claude.Claude.agent_query')
    @mock.patch('imbi.swarm.claude.Claude.get_agent_prompt')
    async def test_execute_all_cycles_success(
        self,
        mock_get_agent_prompt: mock.Mock,
        mock_agent_query: mock.AsyncMock,
    ) -> None:
        """Test execute with successful first cycle."""
        # Task agent without validation returns True (success)
        mock_agent_query.return_value = models.ClaudeAgentResponse(
            message='Success'
        )
        mock_get_agent_prompt.return_value = '# AGENT\n\nDo the work.'

        with (
            mock.patch('claude_agent_sdk.ClaudeSDKClient'),
            mock.patch(
                'builtins.open',
                new_callable=mock.mock_open,
                read_data='Mock system prompt',
            ),
        ):
            claude_action = claude.ClaudeAction(
                self.config, self.context, verbose=True
            )

        action = models.WorkflowClaudeAction(
            name='test-action',
            type='claude',
            task_prompt='test-prompt.md',
            max_cycles=3,
        )

        (self.working_directory / 'workflow' / 'test-prompt.md').write_text(
            'Task prompt'
        )

        await claude_action.execute(action)

        # Should only call once since first cycle succeeds
        mock_agent_query.assert_called_once()

    @mock.patch('imbi.swarm.claude.Claude.agent_query')
    @mock.patch('imbi.swarm.claude.Claude.get_agent_prompt')
    async def test_execute_all_cycles_fail(
        self,
        mock_get_agent_prompt: mock.Mock,
        mock_agent_query: mock.AsyncMock,
    ) -> None:
        """Test execute with all cycles failing."""
        # Task agent returns response (always succeeds at execution level).
        # Without validation, cycles succeed, so test needs validation
        mock_agent_query.side_effect = [
            # Cycle 1: task + validation fail
            models.ClaudeAgentResponse(message='Task completed'),
            models.ClaudeAgentResponse(validated=False, errors=['Error']),
            # Cycle 2: task + validation fail again
            models.ClaudeAgentResponse(message='Task completed'),
            models.ClaudeAgentResponse(validated=False, errors=['Error']),
        ]
        mock_get_agent_prompt.return_value = '# AGENT\n\nDo the work.'

        with (
            mock.patch('claude_agent_sdk.ClaudeSDKClient'),
            mock.patch(
                'builtins.open',
                new_callable=mock.mock_open,
                read_data='Mock system prompt',
            ),
        ):
            claude_action = claude.ClaudeAction(
                self.config, self.context, verbose=True
            )

        action = models.WorkflowClaudeAction(
            name='test-action',
            type='claude',
            task_prompt='test-prompt.md',
            validation_prompt='test-validation.md',
            max_cycles=2,
        )

        (self.working_directory / 'workflow' / 'test-prompt.md').write_text(
            'Task prompt'
        )
        (
            self.working_directory / 'workflow' / 'test-validation.md'
        ).write_text('Validation prompt')

        with self.assertRaises(RuntimeError) as exc_context:
            await claude_action.execute(action)

        self.assertIn('failed after 2 cycles', str(exc_context.exception))
        self.assertEqual(
            mock_agent_query.call_count, 4
        )  # 2 cycles * (task + validation)

    @mock.patch('imbi.swarm.claude.Claude.agent_query')
    @mock.patch('imbi.swarm.claude.Claude.get_agent_prompt')
    async def test_execute_multiple_cycles_eventual_success(
        self,
        mock_get_agent_prompt: mock.Mock,
        mock_agent_query: mock.AsyncMock,
    ) -> None:
        """Test execute with success on second cycle."""
        # First cycle: task + validation fails,
        # Second cycle: task + validation succeeds
        mock_agent_query.side_effect = [
            # Cycle 1
            models.ClaudeAgentResponse(message='Task completed'),
            models.ClaudeAgentResponse(validated=False, errors=['Error']),
            # Cycle 2
            models.ClaudeAgentResponse(message='Task completed'),
            models.ClaudeAgentResponse(validated=True, errors=[]),
        ]
        mock_get_agent_prompt.return_value = '# AGENT\n\nDo the work.'

        with (
            mock.patch('claude_agent_sdk.ClaudeSDKClient'),
            mock.patch(
                'builtins.open',
                new_callable=mock.mock_open,
                read_data='Mock system prompt',
            ),
        ):
            claude_action = claude.ClaudeAction(
                self.config, self.context, verbose=True
            )

        action = models.WorkflowClaudeAction(
            name='test-action',
            type='claude',
            task_prompt='test-prompt.md',
            validation_prompt='test-validation.md',
            max_cycles=3,
        )

        (self.working_directory / 'workflow' / 'test-prompt.md').write_text(
            'Task prompt'
        )
        (
            self.working_directory / 'workflow' / 'test-validation.md'
        ).write_text('Validation prompt')

        await claude_action.execute(action)

        self.assertEqual(
            mock_agent_query.call_count, 4
        )  # 2 cycles * (task + validation)


# GetResponseModelTestCase removed - _get_response_model function no longer
# exists with unified ClaudeAgentResponse model


class RecordCommitContextTestCase(base.AsyncTestCase):
    """ClaudeAction._record_commit_context populates context.variables."""

    def setUp(self) -> None:
        super().setUp()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.working_directory = pathlib.Path(self.temp_dir.name)
        (self.working_directory / 'workflow').mkdir()
        (self.working_directory / 'extracted').mkdir()
        (self.working_directory / 'repository').mkdir()

        self.config = base.configuration(
            claude=models.ClaudeAgentConfiguration(),
            git=models.GitConfiguration(
                user_name='Test Author', user_email='test@example.com'
            ),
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
            working_directory=self.working_directory,
        )

    def tearDown(self) -> None:
        super().tearDown()
        self.temp_dir.cleanup()

    def _build_action(self) -> claude.ClaudeAction:
        with (
            mock.patch('claude_agent_sdk.ClaudeSDKClient'),
            mock.patch(
                'builtins.open',
                new_callable=mock.mock_open,
                read_data='Mock system prompt',
            ),
        ):
            return claude.ClaudeAction(
                self.config, self.context, verbose=False
            )

    def test_records_plan_analysis_and_message_on_success(self) -> None:
        """_commit_context includes plan, analysis, and message on success."""
        claude_action = self._build_action()
        claude_action.task_plan = models.ClaudeAgentResponse(
            plan=['step one', 'step two'], analysis='analysis text'
        )
        claude_action.task_message = 'Updated three files'

        action = models.WorkflowClaudeAction(
            name='migrate-code', type='claude', task_prompt='t.md'
        )
        claude_action._record_commit_context(action, skipped=False)

        recorded = self.context.variables['_commit_context']
        self.assertEqual(recorded['action_name'], 'migrate-code')
        self.assertEqual(recorded['action_type'], 'claude')
        self.assertEqual(recorded['plan'], ['step one', 'step two'])
        self.assertEqual(recorded['analysis'], 'analysis text')
        self.assertEqual(recorded['message'], 'Updated three files')
        self.assertFalse(recorded['skipped'])

    def test_records_skipped_true_when_no_task_message(self) -> None:
        """skipped=True with message=None when planning skipped the task."""
        claude_action = self._build_action()
        claude_action.task_plan = models.ClaudeAgentResponse(
            plan=['no-op'], analysis='nothing to do', skip_task=True
        )
        claude_action.task_message = None

        action = models.WorkflowClaudeAction(
            name='migrate-code', type='claude', task_prompt='t.md'
        )
        claude_action._record_commit_context(action, skipped=True)

        recorded = self.context.variables['_commit_context']
        self.assertTrue(recorded['skipped'])
        self.assertIsNone(recorded['message'])
        self.assertEqual(recorded['plan'], ['no-op'])

    def test_records_none_plan_when_no_planning_prompt(self) -> None:
        """plan and analysis are None when action had no planning_prompt."""
        claude_action = self._build_action()
        claude_action.task_plan = None
        claude_action.task_message = 'done'

        action = models.WorkflowClaudeAction(
            name='migrate-code', type='claude', task_prompt='t.md'
        )
        claude_action._record_commit_context(action, skipped=False)

        recorded = self.context.variables['_commit_context']
        self.assertIsNone(recorded['plan'])
        self.assertIsNone(recorded['analysis'])
        self.assertEqual(recorded['message'], 'done')


if __name__ == '__main__':
    unittest.main()
