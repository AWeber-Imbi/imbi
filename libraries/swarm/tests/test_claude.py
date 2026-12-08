"""Comprehensive tests for the claude module."""

import asyncio
import json
import pathlib
import tempfile
import typing
import unittest
from unittest import mock

import anthropic
import claude_agent_sdk
import httpx

from imbi.swarm import claude, hooks, models
from libraries.swarm.tests import base, factories


def _create_mock_result_message_usage() -> dict:
    """Create mock usage dict with all required fields for tracker."""
    return {
        'cache_creation': {},
        'cache_creation_input_tokens': 0,
        'cache_read_input_tokens': 0,
        'input_tokens': 100,
        'output_tokens': 50,
        'service_tier': 'default',
        'server_tool_use': {},
    }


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


class MergePluginConfigsTestCase(unittest.TestCase):
    """Test cases for _merge_plugin_configs function."""

    def test_merge_empty_configs(self) -> None:
        """Test merging two empty configs."""
        main = models.ClaudePluginConfig()
        workflow = models.ClaudePluginConfig()

        result = claude._merge_plugin_configs(main, workflow)

        self.assertEqual(result.enabled_plugins, {})
        self.assertEqual(result.marketplaces, {})
        self.assertEqual(result.local_plugins, [])

    def test_merge_enabled_plugins_workflow_overrides(self) -> None:
        """Test workflow enabled_plugins override main config."""
        main = models.ClaudePluginConfig(
            enabled_plugins={'plugin@market': True, 'other@market': True}
        )
        workflow = models.ClaudePluginConfig(
            enabled_plugins={'plugin@market': False, 'new@market': True}
        )

        result = claude._merge_plugin_configs(main, workflow)

        # Workflow overrides main
        self.assertEqual(result.enabled_plugins['plugin@market'], False)
        # Main value preserved
        self.assertEqual(result.enabled_plugins['other@market'], True)
        # New workflow value added
        self.assertEqual(result.enabled_plugins['new@market'], True)

    def test_merge_marketplaces(self) -> None:
        """Test marketplaces are merged with workflow taking precedence."""
        main_marketplace = models.ClaudeMarketplace(
            source=models.ClaudeMarketplaceSource(
                source=models.ClaudeMarketplaceSourceType.github,
                repo='main-org/plugins',
            )
        )
        workflow_marketplace = models.ClaudeMarketplace(
            source=models.ClaudeMarketplaceSource(
                source=models.ClaudeMarketplaceSourceType.github,
                repo='workflow-org/plugins',
            )
        )
        main = models.ClaudePluginConfig(
            marketplaces={
                'shared': main_marketplace,
                'main-only': main_marketplace,
            }
        )
        workflow = models.ClaudePluginConfig(
            marketplaces={
                'shared': workflow_marketplace,
                'workflow-only': workflow_marketplace,
            }
        )

        result = claude._merge_plugin_configs(main, workflow)

        # Workflow overrides shared key
        self.assertEqual(
            result.marketplaces['shared'].source.repo, 'workflow-org/plugins'
        )
        # Main-only preserved
        self.assertIn('main-only', result.marketplaces)
        # Workflow-only added
        self.assertIn('workflow-only', result.marketplaces)

    def test_merge_local_plugins_concatenated(self) -> None:
        """Test local plugins are concatenated."""
        main = models.ClaudePluginConfig(
            local_plugins=[
                models.ClaudeLocalPlugin(path='/main/plugin1'),
                models.ClaudeLocalPlugin(path='/main/plugin2'),
            ]
        )
        workflow = models.ClaudePluginConfig(
            local_plugins=[models.ClaudeLocalPlugin(path='/workflow/plugin')]
        )

        result = claude._merge_plugin_configs(main, workflow)

        self.assertEqual(len(result.local_plugins), 3)
        paths = [p.path for p in result.local_plugins]
        self.assertIn('/main/plugin1', paths)
        self.assertIn('/main/plugin2', paths)
        self.assertIn('/workflow/plugin', paths)

    def test_merge_local_plugins_deduplicates(self) -> None:
        """Test duplicate local plugin paths are removed."""
        main = models.ClaudePluginConfig(
            local_plugins=[models.ClaudeLocalPlugin(path='/shared/plugin')]
        )
        workflow = models.ClaudePluginConfig(
            local_plugins=[
                models.ClaudeLocalPlugin(path='/shared/plugin'),
                models.ClaudeLocalPlugin(path='/unique/plugin'),
            ]
        )

        result = claude._merge_plugin_configs(main, workflow)

        self.assertEqual(len(result.local_plugins), 2)
        paths = [p.path for p in result.local_plugins]
        self.assertIn('/shared/plugin', paths)
        self.assertIn('/unique/plugin', paths)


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
        self.assertIsNone(claude_instance.session_id)

        # The Anthropic client goes to the model proxy (D17).
        self.assertEqual(
            str(claude_instance.anthropic.base_url).rstrip('/'),
            self.config.model.base_url,
        )
        self.assertEqual(
            claude_instance.anthropic.api_key, claude.PROXY_API_KEY
        )

        # Client is created lazily on first query, not during init
        self.assertIsNone(claude_instance._client)
        mock_client_class.assert_not_called()

    @mock.patch('claude_agent_sdk.ClaudeAgentOptions')
    @mock.patch('claude_agent_sdk.ClaudeSDKClient')
    @mock.patch(
        'builtins.open',
        new_callable=mock.mock_open,
        read_data='Mock system prompt',
    )
    def test_create_client_passes_effort(
        self,
        mock_file: mock.MagicMock,
        mock_client_class: mock.MagicMock,
        mock_options: mock.MagicMock,
    ) -> None:
        """_create_client forwards configured effort to the SDK options."""
        self.config.claude.effort = 'xhigh'
        claude_instance = claude.Claude(
            config=self.config, context=self.context
        )

        claude_instance._create_client()

        kwargs = mock_options.call_args.kwargs
        self.assertEqual(kwargs['effort'], 'xhigh')
        # The model proxy and the pinned model (D17).
        self.assertEqual(kwargs['model'], self.config.model.model)
        self.assertEqual(
            kwargs['env'],
            {
                'ANTHROPIC_BASE_URL': self.config.model.base_url,
                'ANTHROPIC_API_KEY': claude.PROXY_API_KEY,
            },
        )

    @mock.patch('claude_agent_sdk.ClaudeAgentOptions')
    @mock.patch('claude_agent_sdk.ClaudeSDKClient')
    def test_create_client_appends_agent_system_prompt(
        self,
        mock_client_class: mock.MagicMock,
        mock_options: mock.MagicMock,
    ) -> None:
        """The Imbi agent's system prompt follows the engine's own."""
        self.config.claude.system_prompt = 'You map relationships.'
        claude.Claude(
            config=self.config, context=self.context
        )._create_client()

        append = mock_options.call_args.kwargs['system_prompt']['append']
        engine = (claude.BASE_PATH / 'claude-code' / 'CLAUDE.md').read_text()
        self.assertTrue(append.startswith(engine))
        self.assertIn('\n\n---\n\nYou map relationships.', append)

    @mock.patch('claude_agent_sdk.ClaudeSDKClient')
    async def test_runner_runs_the_agent_query(
        self, mock_client_class: mock.MagicMock
    ) -> None:
        """With ``runner``, the runner runs the session and the engine
        gets the calls of its response tool back."""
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
        self.config.claude.runner = True
        self.config.claude.system_prompt = 'You map relationships.'
        result = await claude.Claude(
            config=self.config, context=self.context
        ).agent_query('Fix it', '5m', models.ClaudeAgentType.task)

        assert result is not None
        self.assertEqual(result.message, 'done')
        mock_client_class.assert_not_called()
        request = broker.run_session.await_args.args[0]
        self.assertEqual(request['timeout'], 300)
        self.assertEqual(request['role'], 'agent')
        self.assertEqual(request['tools'][0]['required'], ['message'])
        self.assertEqual(
            request['cwd'], str(self.working_directory / 'repository')
        )
        # The runner adds the system prompt of the agent itself.
        self.assertEqual(
            request['engine_prompt'], claude.ENGINE_PROMPT.read_text()
        )
        self.assertNotIn('You map relationships.', json.dumps(request))

    async def test_runner_session_errors(self) -> None:
        broker = mock.Mock()
        self.config.broker = broker
        self.config.claude.runner = True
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
        self.config.claude.runner = True
        handler = mock.AsyncMock(return_value={'content': []})
        tool = claude_agent_sdk.SdkMcpTool(
            'create', 'Create', {'required': ['summary']}, handler
        )
        await claude.Claude(
            config=self.config, context=self.context
        ).custom_tool_session(
            'Make a ticket',
            mcp_server_name='jira_tools',
            tools=[tool],
            allowed_tools=['mcp__jira_tools__create'],
        )
        handler.assert_awaited_once_with({'summary': 's'})
        request = broker.run_session.await_args.args[0]
        self.assertEqual(request['role'], 'jira')
        self.assertEqual(request['tools'][0]['required'], ['summary'])

    @mock.patch('claude_agent_sdk.ClaudeSDKClient')
    def test_create_client_rejects_oversized_system_prompt(
        self, mock_client_class: mock.MagicMock
    ) -> None:
        """A prompt over the CLI argument limit fails before the CLI runs."""
        self.config.claude.system_prompt = 'x' * claude.PROMPT_BYTES
        with self.assertRaisesRegex(RuntimeError, 'byte limit'):
            claude.Claude(
                config=self.config, context=self.context
            )._create_client()
        mock_client_class.assert_not_called()

    async def test_ensure_plugins_installed_serialized(self) -> None:
        """Concurrent installs are serialized by the module-level lock.

        Multiple Claude instances share one cache directory, so the install
        must not overlap or two projects clone into the same path at once.
        """
        plugin_config = models.ClaudePluginConfig(
            marketplaces={
                'm': models.ClaudeMarketplace(
                    source=models.ClaudeMarketplaceSource(
                        source=models.ClaudeMarketplaceSourceType.directory,
                        path='/marketplace/m',
                    )
                )
            }
        )

        active = 0
        max_active = 0

        async def fake_install(*_args: object, **_kwargs: object) -> list[str]:
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0)
            active -= 1
            return []

        instances = []
        for _ in range(5):
            with (
                mock.patch('claude_agent_sdk.ClaudeSDKClient'),
                mock.patch(
                    'builtins.open',
                    new_callable=mock.mock_open,
                    read_data='Mock system prompt',
                ),
            ):
                instance = claude.Claude(
                    config=self.config, context=self.context
                )
            instance._pending_plugin_config = plugin_config
            instances.append(instance)

        with mock.patch.object(
            claude.Claude,
            '_install_marketplaces_and_plugins',
            side_effect=fake_install,
        ):
            await asyncio.gather(
                *(i._ensure_plugins_installed() for i in instances)
            )

        self.assertEqual(max_active, 1)
        for instance in instances:
            self.assertTrue(instance._plugins_installed)

    def test_plugin_install_lock_is_per_event_loop(self) -> None:
        """Each event loop gets its own lock.

        An asyncio.Lock binds to the loop it first contends on, so a single
        module-level lock would raise RuntimeError when a second loop (for
        example another IsolatedAsyncioTestCase) contends on it.
        """

        async def contend() -> asyncio.Lock:
            lock = claude._plugin_install_lock()

            async def hold() -> None:
                async with claude._plugin_install_lock():
                    await asyncio.sleep(0)

            await asyncio.gather(hold(), hold())
            return lock

        first = asyncio.run(contend())
        second = asyncio.run(contend())
        self.assertIsNot(first, second)

    # Note: Removed obsolete _parse_message tests that tested return values.
    # The _parse_message method was refactored to return None and work via
    # side effects.

    def test_parse_message_assistant_message(self) -> None:
        """Test _parse_message with AssistantMessage."""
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

        message = mock.MagicMock(spec=claude_agent_sdk.AssistantMessage)
        message.content = [mock.MagicMock(spec=claude_agent_sdk.TextBlock)]

        with mock.patch.object(claude_instance, '_log_message') as mock_log:
            result = claude_instance._parse_message(message)

        self.assertIsNone(result)
        mock_log.assert_called_once_with('Claude Assistant', message.content)

    def test_parse_message_goes_to_the_session(self) -> None:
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
        seen: list[typing.Any] = []
        message = mock.MagicMock(spec=claude_agent_sdk.AssistantMessage)
        message.content = []
        token = hooks.session.set(hooks.Session(on_message=seen.append))
        try:
            claude_instance._parse_message(message)
        finally:
            hooks.session.reset(token)
        self.assertEqual(seen, [message])

    def test_parse_message_system_message(self) -> None:
        """Test _parse_message with SystemMessage."""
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

        message = mock.MagicMock(spec=claude_agent_sdk.SystemMessage)
        message.data = 'System message'

        result = claude_instance._parse_message(message)

        self.assertIsNone(result)

    def test_parse_message_user_message(self) -> None:
        """Test _parse_message with UserMessage."""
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

        message = mock.MagicMock(spec=claude_agent_sdk.UserMessage)
        message.content = [mock.MagicMock(spec=claude_agent_sdk.TextBlock)]

        with mock.patch.object(claude_instance, '_log_message') as mock_log:
            result = claude_instance._parse_message(message)

        self.assertIsNone(result)
        mock_log.assert_called_once_with('Claude User', message.content)

    def test_log_message_with_text_list(self) -> None:
        """Test _log_message method with list of text blocks."""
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

        text_block1 = mock.MagicMock(spec=claude_agent_sdk.TextBlock)
        text_block1.text = 'First message'
        text_block2 = mock.MagicMock(spec=claude_agent_sdk.TextBlock)
        text_block2.text = 'Second message'
        tool_block = mock.MagicMock(spec=claude_agent_sdk.ToolUseBlock)

        content = [text_block1, text_block2, tool_block]

        with mock.patch.object(claude_instance.logger, 'debug') as mock_debug:
            claude_instance._log_message('Test Type', content)

        # Verify only text blocks were logged
        self.assertEqual(mock_debug.call_count, 2)
        mock_debug.assert_has_calls(
            [
                mock.call(
                    '[%s] %s: %s', 'test-project', 'Test Type', 'First message'
                ),
                mock.call(
                    '[%s] %s: %s',
                    'test-project',
                    'Test Type',
                    'Second message',
                ),
            ]
        )

    def test_log_message_with_string(self) -> None:
        """Test _log_message method with string content."""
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

        with mock.patch.object(claude_instance.logger, 'debug') as mock_debug:
            claude_instance._log_message('Test Type', 'Simple string message')

        mock_debug.assert_called_once_with(
            '[%s] %s: %s', 'test-project', 'Test Type', 'Simple string message'
        )

    def test_log_message_with_thinking_block(self) -> None:
        """Test _log_message method with ThinkingBlock."""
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

        # Create a mock ThinkingBlock
        thinking_block = claude_agent_sdk.ThinkingBlock(
            thinking='This is some thinking content',
            signature='test-signature',
        )
        content = [thinking_block]

        with mock.patch.object(claude_instance.logger, 'debug') as mock_debug:
            claude_instance._log_message('Test Type', content)

        mock_debug.assert_called_once_with(
            '[%s] %s: [thinking] %s',
            'test-project',
            'Test Type',
            'This is some thinking content',
        )

    def test_log_message_with_long_thinking_block(self) -> None:
        """Test _log_message method with long ThinkingBlock content."""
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

        # Create a mock ThinkingBlock with long content
        long_thinking = 'a' * 150  # More than 100 characters
        thinking_block = claude_agent_sdk.ThinkingBlock(
            thinking=long_thinking, signature='test-signature'
        )
        content = [thinking_block]

        with mock.patch.object(claude_instance.logger, 'debug') as mock_debug:
            claude_instance._log_message('Test Type', content)

        # Should be truncated to 100 chars + '...'
        mock_debug.assert_called_once_with(
            '[%s] %s: [thinking] %s',
            'test-project',
            'Test Type',
            'a' * 100 + '...',
        )

    def test_log_message_with_unknown_block_type(self) -> None:
        """Test _log_message method with unknown block type."""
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

        # Create a mock unknown block type
        unknown_block = mock.MagicMock()
        unknown_block.__class__.__name__ = 'UnknownBlock'
        content = [unknown_block]

        with self.assertRaises(RuntimeError) as exc_context:
            claude_instance._log_message('Test Type', content)

        self.assertIn('Unknown message type', str(exc_context.exception))

    # Note: execute-related tests moved to tests/actions/test_claude.py
    # Note: Removed obsolete session_id update tests - _parse_message now
    # returns None

    def test_parse_message_result_with_success(self) -> None:
        """Test _parse_message handles successful ResultMessage."""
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

        # Create a proper ResultMessage-like object
        message = claude_agent_sdk.ResultMessage(
            subtype='success',
            duration_ms=100,
            duration_api_ms=90,
            is_error=False,
            num_turns=1,
            session_id='test-session',
            total_cost_usd=0.01,
            usage=_create_mock_result_message_usage(),
            result='Success',
            structured_output=None,
        )

        # Parse message should not raise
        claude_instance._parse_message(message)

        # Verify session_id was captured
        self.assertEqual(claude_instance.session_id, 'test-session')

    def test_parse_message_result_with_error(self) -> None:
        """Test _parse_message handles error ResultMessage."""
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

        # Create a proper ResultMessage-like object with error
        message = claude_agent_sdk.ResultMessage(
            subtype='error',
            duration_ms=100,
            duration_api_ms=90,
            is_error=True,
            num_turns=1,
            session_id='test-session',
            total_cost_usd=0.01,
            usage=_create_mock_result_message_usage(),
            result='Error occurred',
            structured_output=None,
        )

        # Parse message should log error but not raise
        claude_instance._parse_message(message)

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
        with mock.patch('claude_agent_sdk.ClaudeSDKClient'):
            return claude.Claude(config=self.config, context=self.context)

    async def _registered_tool(
        self, instance: claude.Claude
    ) -> claude_agent_sdk.SdkMcpTool:
        """Return the submit_agent_response tool that the client registers."""
        with mock.patch.object(
            claude_agent_sdk, 'create_sdk_mcp_server'
        ) as create_server:
            instance._create_client()
        (tool,) = create_server.call_args.args[2]
        return tool

    async def test_response_tool_accepts_role_responses(self) -> None:
        instance = self._claude()
        tool = await self._registered_tool(instance)
        self.assertEqual(tool.name, 'submit_agent_response')
        for agent_type, payload in (
            (models.ClaudeAgentType.planning, {'plan': ['a'], 'analysis': ''}),
            (models.ClaudeAgentType.planning, {'skip_task': True}),
            (models.ClaudeAgentType.task, {'message': 'done'}),
            (models.ClaudeAgentType.validation, {'validated': False}),
        ):
            with self.subTest(agent_type=agent_type, payload=payload):
                instance._agent_type = agent_type
                instance._submitted_response = None
                result = await tool.handler(payload)
                self.assertNotIn('is_error', result)
                self.assertEqual(
                    instance._submitted_response,
                    models.ClaudeAgentResponse(**payload),
                )

    async def test_response_tool_rejects_invalid_responses(self) -> None:
        instance = self._claude()
        tool = await self._registered_tool(instance)
        for agent_type, payload in (
            (None, {'wrong_field': 'x'}),
            (models.ClaudeAgentType.task, {'validated': True}),
            (models.ClaudeAgentType.validation, {'message': 'looks fine'}),
        ):
            with self.subTest(agent_type=agent_type, payload=payload):
                instance._agent_type = agent_type
                instance._submitted_response = None
                result = await tool.handler(payload)
                self.assertTrue(result['is_error'])
                self.assertIsNone(instance._submitted_response)

    def _sdk_client(self, messages: list, raises: Exception | None = None):
        client = mock.MagicMock()
        client.connect = mock.AsyncMock()
        client.query = mock.AsyncMock()
        client.disconnect = mock.AsyncMock()

        async def receive():
            for message in messages:
                yield message
            if raises:
                raise raises

        client.receive_response = receive
        return client

    def _result_message(
        self, is_error: bool
    ) -> claude_agent_sdk.ResultMessage:
        return claude_agent_sdk.ResultMessage(
            subtype='error_during_execution' if is_error else 'success',
            duration_ms=1,
            duration_api_ms=1,
            is_error=is_error,
            num_turns=1,
            session_id='s',
            total_cost_usd=None,
            usage=None,
            result='boom' if is_error else 'ok',
        )

    async def test_execute_sdk_query_disconnects_on_receive_error(
        self,
    ) -> None:
        instance = self._claude()
        instance._client = self._sdk_client([], raises=ValueError('lost'))
        with self.assertRaises(ValueError):
            await instance._execute_sdk_query('prompt')
        instance._client.disconnect.assert_awaited_once()

    async def test_execute_sdk_query_raises_after_error_result(self) -> None:
        instance = self._claude()
        instance._client = self._sdk_client([self._result_message(True)])
        instance._submitted_response = None

        async def submit_then_fail(prompt: str) -> None:
            instance._submitted_response = models.ClaudeAgentResponse(
                message='done'
            )

        instance._client.query = submit_then_fail
        with self.assertRaisesRegex(RuntimeError, 'boom'):
            await instance._execute_sdk_query('prompt')

    async def test_custom_tool_session_timeout_covers_plugin_install(
        self,
    ) -> None:
        instance = self._claude()

        async def slow_install() -> None:
            await asyncio.sleep(10)

        with (
            mock.patch.object(
                instance, '_ensure_plugins_installed', slow_install
            ),
            self.assertRaises(TimeoutError),
        ):
            await instance.custom_tool_session(
                'prompt',
                mcp_server_name='x',
                tools=[],
                allowed_tools=[],
                timeout='1ms',
            )


class InstallPluginsTestCase(base.AsyncTestCase):
    """Test cases for _install_plugins function."""

    def setUp(self) -> None:
        super().setUp()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.plugins_dir = pathlib.Path(self.temp_dir.name)
        self.marketplaces_dir = self.plugins_dir / 'marketplaces'
        self.installed_dir = self.plugins_dir / 'installed'

    def tearDown(self) -> None:
        self.temp_dir.cleanup()
        super().tearDown()

    def _create_marketplace_with_manifest(
        self, name: str, plugins: list[dict]
    ) -> pathlib.Path:
        """Create a mock marketplace directory with manifest."""
        marketplace_path = self.marketplaces_dir / name
        manifest_dir = marketplace_path / '.claude-plugin'
        manifest_dir.mkdir(parents=True, exist_ok=True)

        manifest = {'plugins': plugins}
        manifest_path = manifest_dir / 'marketplace.json'
        manifest_path.write_text(json.dumps(manifest))

        return marketplace_path

    async def test_install_plugins_directory_source(self) -> None:
        """Test installing plugin from directory string source."""
        # Create marketplace with a local plugin subdirectory
        marketplace_path = self._create_marketplace_with_manifest(
            'test-marketplace',
            [{'name': 'local-plugin', 'source': './plugins/local-plugin'}],
        )

        # Create the plugin directory inside marketplace
        plugin_source = marketplace_path / 'plugins' / 'local-plugin'
        plugin_source.mkdir(parents=True)
        (plugin_source / 'plugin.json').write_text('{}')

        result = await claude._install_plugins(
            {'local-plugin@test-marketplace': True}, self.plugins_dir
        )

        # Verify symlink was created under the marketplace-namespaced path
        expected_path = (
            self.installed_dir / 'test-marketplace' / 'local-plugin'
        )
        self.assertTrue(expected_path.is_symlink())
        self.assertEqual(expected_path.resolve(), plugin_source.resolve())
        self.assertEqual(result, [str(expected_path)])

    async def test_install_plugins_reuses_plugin_without_manifest(
        self,
    ) -> None:
        """A linked plugin without plugin.json is reused on a second run."""
        marketplace_path = self._create_marketplace_with_manifest(
            'test-marketplace',
            [{'name': 'local-plugin', 'source': './plugins/local-plugin'}],
        )
        (marketplace_path / 'plugins' / 'local-plugin').mkdir(parents=True)
        expected = [
            str(self.installed_dir / 'test-marketplace' / 'local-plugin')
        ]
        for _ in range(2):
            result = await claude._install_plugins(
                {'local-plugin@test-marketplace': True}, self.plugins_dir
            )
            self.assertEqual(result, expected)

    async def test_install_marketplace_replaces_dangling_link(self) -> None:
        """A directory marketplace link to a removed path is replaced."""
        source = self.plugins_dir / 'source'
        source.mkdir()
        marketplace = models.ClaudeMarketplace(
            source=models.ClaudeMarketplaceSource(
                source=models.ClaudeMarketplaceSourceType.directory,
                path=str(source),
            )
        )
        link = self.marketplaces_dir / claude._marketplace_dir_name(
            'local', marketplace
        )
        self.marketplaces_dir.mkdir(parents=True)
        link.symlink_to(self.plugins_dir / 'gone')
        await claude._install_marketplace(
            'local', marketplace, self.plugins_dir
        )
        self.assertEqual(link.resolve(), source.resolve())

    async def test_install_plugins_directory_source_not_found(self) -> None:
        """Test error when directory source path doesn't exist."""
        self._create_marketplace_with_manifest(
            'test-marketplace',
            [{'name': 'missing-plugin', 'source': './nonexistent'}],
        )

        with self.assertRaises(RuntimeError) as exc:
            await claude._install_plugins(
                {'missing-plugin@test-marketplace': True}, self.plugins_dir
            )

        self.assertIn('does not exist', str(exc.exception))

    async def test_install_plugins_github_source(self) -> None:
        """Test installing plugin from github object source."""
        self._create_marketplace_with_manifest(
            'test-marketplace',
            [
                {
                    'name': 'github-plugin',
                    'source': {'source': 'github', 'repo': 'org/plugin'},
                }
            ],
        )

        with mock.patch(
            'imbi.swarm.claude.git.clone_to_directory'
        ) as mock_clone:
            mock_clone.return_value = 'abc123'

            result = await claude._install_plugins(
                {'github-plugin@test-marketplace': True}, self.plugins_dir
            )

        # Verify clone was called with GitHub URL into the
        # marketplace-namespaced install directory.
        marketplace_install_dir = self.installed_dir / 'test-marketplace'
        mock_clone.assert_called_once_with(
            working_directory=marketplace_install_dir,
            clone_url='https://github.com/org/plugin.git',
            destination=pathlib.Path('github-plugin'),
            depth=None,
        )
        expected_path = marketplace_install_dir / 'github-plugin'
        self.assertEqual(result, [str(expected_path)])

    async def test_install_plugins_github_source_missing_repo(self) -> None:
        """Test error when github source missing repo field."""
        self._create_marketplace_with_manifest(
            'test-marketplace',
            [{'name': 'bad-plugin', 'source': {'source': 'github'}}],
        )

        with self.assertRaises(RuntimeError) as exc:
            await claude._install_plugins(
                {'bad-plugin@test-marketplace': True}, self.plugins_dir
            )

        self.assertIn('has github source but no repo', str(exc.exception))

    async def test_install_plugins_url_source(self) -> None:
        """Test installing plugin from url object source."""
        self._create_marketplace_with_manifest(
            'test-marketplace',
            [
                {
                    'name': 'url-plugin',
                    'source': {
                        'source': 'url',
                        'url': 'https://git.example.com/plugin.git',
                    },
                }
            ],
        )

        with mock.patch(
            'imbi.swarm.claude.git.clone_to_directory'
        ) as mock_clone:
            mock_clone.return_value = 'abc123'

            result = await claude._install_plugins(
                {'url-plugin@test-marketplace': True}, self.plugins_dir
            )

        marketplace_install_dir = self.installed_dir / 'test-marketplace'
        mock_clone.assert_called_once_with(
            working_directory=marketplace_install_dir,
            clone_url='https://git.example.com/plugin.git',
            destination=pathlib.Path('url-plugin'),
            depth=None,
        )
        expected_path = marketplace_install_dir / 'url-plugin'
        self.assertEqual(result, [str(expected_path)])

    async def test_install_plugins_unsupported_source_type(self) -> None:
        """Test error for unsupported source type."""
        self._create_marketplace_with_manifest(
            'test-marketplace',
            [{'name': 'bad-plugin', 'source': {'source': 'unknown'}}],
        )

        with self.assertRaises(RuntimeError) as exc:
            await claude._install_plugins(
                {'bad-plugin@test-marketplace': True}, self.plugins_dir
            )

        self.assertIn('Unsupported plugin source type', str(exc.exception))

    async def test_install_plugins_same_name_different_marketplaces(
        self,
    ) -> None:
        """Same-named plugins from different marketplaces do not collide."""
        # Two marketplaces both expose a plugin named 'shared-plugin' but
        # pointing at different local directories.
        marketplace_a = self._create_marketplace_with_manifest(
            'marketplace-a',
            [{'name': 'shared-plugin', 'source': './plugins/shared-plugin'}],
        )
        marketplace_b = self._create_marketplace_with_manifest(
            'marketplace-b',
            [{'name': 'shared-plugin', 'source': './plugins/shared-plugin'}],
        )
        source_a = marketplace_a / 'plugins' / 'shared-plugin'
        source_a.mkdir(parents=True)
        (source_a / 'plugin.json').write_text('{"variant": "a"}')
        source_b = marketplace_b / 'plugins' / 'shared-plugin'
        source_b.mkdir(parents=True)
        (source_b / 'plugin.json').write_text('{"variant": "b"}')

        result = await claude._install_plugins(
            {
                'shared-plugin@marketplace-a': True,
                'shared-plugin@marketplace-b': True,
            },
            self.plugins_dir,
        )

        path_a = self.installed_dir / 'marketplace-a' / 'shared-plugin'
        path_b = self.installed_dir / 'marketplace-b' / 'shared-plugin'
        self.assertEqual(result, [str(path_a), str(path_b)])
        self.assertEqual(path_a.resolve(), source_a.resolve())
        self.assertEqual(path_b.resolve(), source_b.resolve())


if __name__ == '__main__':
    unittest.main()
