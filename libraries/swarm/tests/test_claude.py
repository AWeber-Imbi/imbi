"""Comprehensive tests for the claude module."""

import json
import pathlib
import tempfile
import unittest
from unittest import mock

import anthropic
import claude_agent_sdk
import httpx
import jsonschema

from imbi.swarm import claude, models
from libraries.swarm.tests import base, factories


class ClaudePluginModelTestCase(unittest.TestCase):
    """Test cases for Claude plugin configuration models."""

    def test_marketplace_source_github_valid(self) -> None:
        """Test ClaudeMarketplaceSource with valid github source."""
        source = models.ClaudeMarketplaceSource(
            source=models.ClaudeMarketplaceSourceType.github,
            repo='company/claude-plugins',
        )
        self.assertEqual(
            source.source, models.ClaudeMarketplaceSourceType.github
        )
        self.assertEqual(source.repo, 'company/claude-plugins')
        self.assertIsNone(source.url)
        self.assertIsNone(source.path)

    def test_marketplace_source_github_missing_repo(self) -> None:
        """Test ClaudeMarketplaceSource github requires repo."""
        with self.assertRaises(ValueError) as exc_context:
            models.ClaudeMarketplaceSource(
                source=models.ClaudeMarketplaceSourceType.github
            )
        self.assertIn("'repo' is required", str(exc_context.exception))

    def test_marketplace_source_git_valid(self) -> None:
        """Test ClaudeMarketplaceSource with valid git source."""
        source = models.ClaudeMarketplaceSource(
            source=models.ClaudeMarketplaceSourceType.git,
            url='https://git.example.com/plugins.git',
        )
        self.assertEqual(source.source, models.ClaudeMarketplaceSourceType.git)
        self.assertEqual(source.url, 'https://git.example.com/plugins.git')

    def test_marketplace_source_git_missing_url(self) -> None:
        """Test ClaudeMarketplaceSource git requires url."""
        with self.assertRaises(ValueError) as exc_context:
            models.ClaudeMarketplaceSource(
                source=models.ClaudeMarketplaceSourceType.git
            )
        self.assertIn("'url' is required", str(exc_context.exception))

    def test_marketplace_source_directory_valid(self) -> None:
        """Test ClaudeMarketplaceSource with valid directory source."""
        source = models.ClaudeMarketplaceSource(
            source=models.ClaudeMarketplaceSourceType.directory,
            path='/local/plugins',
        )
        self.assertEqual(
            source.source, models.ClaudeMarketplaceSourceType.directory
        )
        self.assertEqual(source.path, '/local/plugins')

    def test_marketplace_source_directory_missing_path(self) -> None:
        """Test ClaudeMarketplaceSource directory requires path."""
        with self.assertRaises(ValueError) as exc_context:
            models.ClaudeMarketplaceSource(
                source=models.ClaudeMarketplaceSourceType.directory
            )
        self.assertIn("'path' is required", str(exc_context.exception))

    def test_marketplace_shorthand_source_format(self) -> None:
        """Test ClaudeMarketplace accepts shorthand source format."""
        # Shorthand: source and repo at top level
        marketplace = models.ClaudeMarketplace.model_validate(
            {'source': 'github', 'repo': 'org/plugins'}
        )
        self.assertEqual(
            marketplace.source.source,
            models.ClaudeMarketplaceSourceType.github,
        )
        self.assertEqual(marketplace.source.repo, 'org/plugins')

    def test_marketplace_nested_source_format(self) -> None:
        """Test ClaudeMarketplace accepts nested source format."""
        # Nested: source as a dict
        marketplace = models.ClaudeMarketplace.model_validate(
            {
                'source': {
                    'source': 'git',
                    'url': 'https://example.com/plugins.git',
                }
            }
        )
        self.assertEqual(
            marketplace.source.source, models.ClaudeMarketplaceSourceType.git
        )
        self.assertEqual(
            marketplace.source.url, 'https://example.com/plugins.git'
        )

    def test_local_plugin_valid(self) -> None:
        """Test ClaudeLocalPlugin creation."""
        plugin = models.ClaudeLocalPlugin(path='/path/to/plugin')
        self.assertEqual(plugin.path, '/path/to/plugin')

    def test_plugin_config_defaults(self) -> None:
        """Test ClaudePluginConfig default values."""
        config = models.ClaudePluginConfig()
        self.assertEqual(config.enabled_plugins, {})
        self.assertEqual(config.marketplaces, {})
        self.assertEqual(config.local_plugins, [])

    def test_plugin_config_with_values(self) -> None:
        """Test ClaudePluginConfig with actual values."""
        marketplace = models.ClaudeMarketplace(
            source=models.ClaudeMarketplaceSource(
                source=models.ClaudeMarketplaceSourceType.github,
                repo='org/plugins',
            )
        )
        config = models.ClaudePluginConfig(
            enabled_plugins={'plugin@market': True, 'other@market': False},
            marketplaces={'company': marketplace},
            local_plugins=[models.ClaudeLocalPlugin(path='/local/plugin')],
        )
        self.assertEqual(config.enabled_plugins['plugin@market'], True)
        self.assertEqual(config.enabled_plugins['other@market'], False)
        self.assertIn('company', config.marketplaces)
        self.assertEqual(len(config.local_plugins), 1)


class AgentPlanTestCase(unittest.TestCase):
    """Test cases for ClaudeAgentPlanningResult model."""

    def test_agent_plan_string_analysis(self) -> None:
        """Test ClaudeAgentPlanningResult with string analysis."""
        plan = models.ClaudeAgentPlanningResult(
            plan=['Task 1', 'Task 2'], analysis='Simple string analysis'
        )
        self.assertEqual(plan.analysis, 'Simple string analysis')

    def test_agent_plan_dict_analysis(self) -> None:
        """Test ClaudeAgentPlanningResult with dict analysis as JSON."""
        analysis_dict = {
            'base_image': 'python:3.9',
            'packages': ['gcc', 'musl-dev'],
        }
        plan = models.ClaudeAgentPlanningResult(
            plan=['Task 1'],
            analysis=json.dumps(analysis_dict),  # Must be JSON string
        )
        # Should be a string
        self.assertIsInstance(plan.analysis, str)
        # Should be valid JSON
        parsed = json.loads(plan.analysis)
        self.assertEqual(parsed['base_image'], 'python:3.9')

    def test_agent_plan_empty_analysis(self) -> None:
        """Test ClaudeAgentPlanningResult with empty string analysis."""
        plan = models.ClaudeAgentPlanningResult(plan=['Task 1'], analysis='')
        self.assertEqual(plan.analysis, '')

    def test_agent_plan_multiple_tasks(self) -> None:
        """Test ClaudeAgentPlanningResult with multiple tasks."""
        plan = models.ClaudeAgentPlanningResult(
            plan=['Do first thing', 'Do second thing', 'Do third thing'],
            analysis='Test analysis',
        )
        self.assertEqual(len(plan.plan), 3)
        self.assertEqual(plan.plan[0], 'Do first thing')
        self.assertEqual(plan.plan[1], 'Do second thing')
        self.assertEqual(plan.plan[2], 'Do third thing')

    def test_agent_plan_empty_list(self) -> None:
        """Test ClaudeAgentPlanningResult with empty plan list."""
        plan = models.ClaudeAgentPlanningResult(plan=[], analysis='No tasks')
        self.assertEqual(plan.plan, [])


class ClaudeTestCase(base.AsyncTestCase):
    """Test cases for the Claude class."""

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

    @mock.patch('claude_agent_sdk.ClaudeSDKClient')
    @mock.patch(
        'builtins.open',
        new_callable=mock.mock_open,
        read_data='Mock system prompt',
    )
    def test_claude_init(
        self, mock_file: mock.MagicMock, mock_client_class: mock.MagicMock
    ) -> None:
        """Test Claude initialization."""
        mock_client_instance = mock.MagicMock()
        mock_client_class.return_value = mock_client_instance

        claude_instance = claude.Claude(
            config=self.config, context=self.context, verbose=True
        )

        # Verify initialization
        self.assertEqual(claude_instance.configuration, self.config)
        self.assertEqual(
            claude_instance.context.working_directory, self.working_directory
        )
        self.assertEqual(claude_instance.context.workflow, self.workflow)
        self.assertTrue(claude_instance.verbose)

        # The Anthropic client goes to the model proxy (D17).
        self.assertEqual(
            str(claude_instance.anthropic.base_url).rstrip('/'),
            self.config.model.base_url,
        )
        self.assertEqual(
            claude_instance.anthropic.api_key, claude.PROXY_API_KEY
        )

    async def test_runner_runs_the_agent_query(self) -> None:
        """The runner runs the session and the engine gets the calls of
        its response tool back."""
        broker = mock.Mock()
        broker.run_session = mock.AsyncMock(
            return_value={
                'calls': [
                    {
                        'name': 'submit_agent_response',
                        'arguments': {'message': 'done'},
                    }
                ]
            }
        )
        self.config.broker = broker
        result = await claude.Claude(
            config=self.config, context=self.context
        ).agent_query('Fix it', '5m', models.ClaudeAgentType.task)

        self.assertEqual(result.message, 'done')
        request = broker.run_session.await_args.args[0]
        self.assertEqual(request['timeout'], 300)
        self.assertEqual(request['role'], 'agent')
        self.assertIn(
            'message', request['tools'][0]['input_schema']['required']
        )
        self.assertEqual(
            request['cwd'], str(self.working_directory / 'repository')
        )
        # The runner adds the system prompt of the agent itself.
        self.assertEqual(
            request['engine_prompt'], claude.ENGINE_PROMPT.read_text()
        )

    async def test_validation_schema_rejects_null_verdict(self) -> None:
        """The response tool of the validation role refuses a null or a
        missing verdict, so the runner can tell the model to correct it."""
        broker = mock.Mock()
        broker.run_session = mock.AsyncMock(
            return_value={
                'calls': [
                    {
                        'name': 'submit_agent_response',
                        'arguments': {'message': 'ok', 'validated': True},
                    }
                ]
            }
        )
        self.config.broker = broker
        await claude.Claude(
            config=self.config, context=self.context
        ).agent_query('Check it', '5m', models.ClaudeAgentType.validation)

        request = broker.run_session.await_args.args[0]
        validator = jsonschema.Draft202012Validator(
            request['tools'][0]['input_schema']
        )
        self.assertTrue(validator.is_valid({'validated': False}))
        self.assertFalse(validator.is_valid({'validated': None}))
        self.assertFalse(validator.is_valid({}))

    async def test_runner_session_errors(self) -> None:
        broker = mock.Mock()
        self.config.broker = broker
        subject = claude.Claude(config=self.config, context=self.context)
        for reply, error in (
            ({'timed_out': True}, TimeoutError),
            ({'error': 'denied'}, RuntimeError),
            ({'calls': []}, RuntimeError),
        ):
            broker.run_session = mock.AsyncMock(return_value=reply)
            with self.assertRaises(error):
                await subject.agent_query('Fix it')

    async def test_runner_tool_session_runs_the_handlers_after(
        self,
    ) -> None:
        """The runner records the calls of the engine's tools; their
        handlers run in the engine after the session."""
        broker = mock.Mock()
        broker.run_session = mock.AsyncMock(
            return_value={
                'calls': [{'name': 'create', 'arguments': {'summary': 's'}}]
            }
        )
        self.config.broker = broker
        handler = mock.AsyncMock(return_value={'content': []})
        tool = claude_agent_sdk.SdkMcpTool(
            'create', 'Create', {'required': ['summary']}, handler
        )
        await claude.Claude(
            config=self.config, context=self.context
        ).custom_tool_session('Make a ticket', tools=[tool])
        handler.assert_awaited_once_with({'summary': 's'})
        request = broker.run_session.await_args.args[0]
        self.assertEqual(request['role'], 'jira')
        self.assertEqual(
            request['tools'][0]['input_schema'], {'required': ['summary']}
        )

    def test_get_agent_prompt_returns_prompt(self) -> None:
        """Test get_agent_prompt returns the agent's prompt content."""
        with (
            mock.patch('claude_agent_sdk.ClaudeSDKClient'),
            mock.patch(
                'builtins.open',
                new_callable=mock.mock_open,
                read_data='Mock system prompt',
            ),
        ):
            claude_instance = claude.Claude(
                config=self.config, context=self.context
            )

        # Set up agents with prompt content using AgentDefinition dataclass
        from claude_agent_sdk import types

        claude_instance.agents['task'] = types.AgentDefinition(
            description='Test agent',
            prompt='# TASK AGENT\n\nExecute the task.',
            tools=['Read', 'Write'],
            model='inherit',
        )

        result = claude_instance.get_agent_prompt(models.ClaudeAgentType.task)

        self.assertEqual(result, '# TASK AGENT\n\nExecute the task.')

    def test_get_agent_prompt_raises_for_missing_agent(self) -> None:
        """Test get_agent_prompt raises ValueError for missing agent."""
        with (
            mock.patch('claude_agent_sdk.ClaudeSDKClient'),
            mock.patch(
                'builtins.open',
                new_callable=mock.mock_open,
                read_data='Mock system prompt',
            ),
        ):
            claude_instance = claude.Claude(
                config=self.config, context=self.context
            )

        # Ensure the agent is None (default from Agents TypedDict)
        claude_instance.agents['planning'] = None

        with self.assertRaises(ValueError) as exc_context:
            claude_instance.get_agent_prompt(models.ClaudeAgentType.planning)

        self.assertIn('No agent definition', str(exc_context.exception))

    def _claude_with_messages_api(
        self, content: list[dict[str, object]], requests: list[dict]
    ) -> claude.Claude:
        """Build a Claude whose Anthropic client talks to a mock API.

        The real SDK client builds and parses the HTTP exchange.
        """

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    'id': 'msg_test',
                    'type': 'message',
                    'role': 'assistant',
                    'model': 'claude-haiku-4-5',
                    'content': content,
                    'stop_reason': 'end_turn',
                    'stop_sequence': None,
                    'usage': {'input_tokens': 1, 'output_tokens': 1},
                },
            )

        with (
            mock.patch('claude_agent_sdk.ClaudeSDKClient'),
            mock.patch(
                'builtins.open',
                new_callable=mock.mock_open,
                read_data='Mock system prompt',
            ),
        ):
            claude_instance = claude.Claude(
                config=self.config, context=self.context
            )
        claude_instance.anthropic = anthropic.AsyncAnthropic(
            api_key='sk-test',
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ),
        )
        return claude_instance

    async def test_anthropic_query_sends_plain_user_message(self) -> None:
        """anthropic_query sends a plain dict message and returns text."""
        requests: list[dict] = []
        claude_instance = self._claude_with_messages_api(
            [{'type': 'text', 'text': 'Generated PR body'}], requests
        )

        result = await claude_instance.anthropic_query('Summarize this')

        self.assertEqual(result, 'Generated PR body')
        self.assertEqual(len(requests), 1)
        self.assertEqual(
            requests[0]['messages'],
            [{'role': 'user', 'content': 'Summarize this'}],
        )
        self.assertEqual(requests[0]['model'], self.config.model.model)

    async def test_anthropic_query_non_text_block_returns_empty(self) -> None:
        """anthropic_query returns '' when the first block is not text."""
        requests: list[dict] = []
        claude_instance = self._claude_with_messages_api(
            [
                {
                    'type': 'tool_use',
                    'id': 'toolu_test',
                    'name': 'noop',
                    'input': {},
                }
            ],
            requests,
        )

        result = await claude_instance.anthropic_query('Summarize this')

        self.assertEqual(result, '')
        self.assertEqual(requests[0]['model'], self.config.model.model)

    def _claude(self) -> claude.Claude:
        return claude.Claude(config=self.config, context=self.context)

    def test_response_tool_accepts_role_responses(self) -> None:
        instance = self._claude()
        for agent_type, payload in (
            (models.ClaudeAgentType.planning, {'plan': ['a'], 'analysis': ''}),
            (models.ClaudeAgentType.planning, {'skip_task': True}),
            (models.ClaudeAgentType.task, {'message': 'done'}),
            (models.ClaudeAgentType.validation, {'validated': False}),
        ):
            with self.subTest(agent_type=agent_type, payload=payload):
                instance._agent_type = agent_type
                instance._submitted_response = None
                result = instance._submit_response(payload)
                self.assertNotIn('is_error', result)
                self.assertEqual(
                    instance._submitted_response,
                    models.ClaudeAgentResponse(**payload),
                )

    def test_response_tool_rejects_invalid_responses(self) -> None:
        instance = self._claude()
        for agent_type, payload in (
            (None, {'wrong_field': 'x'}),
            (models.ClaudeAgentType.task, {'validated': True}),
            (models.ClaudeAgentType.validation, {'message': 'looks fine'}),
        ):
            with self.subTest(agent_type=agent_type, payload=payload):
                instance._agent_type = agent_type
                instance._submitted_response = None
                result = instance._submit_response(payload)
                self.assertTrue(result['is_error'])
                self.assertIsNone(instance._submitted_response)
