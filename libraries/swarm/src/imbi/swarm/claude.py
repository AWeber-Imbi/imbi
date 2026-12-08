# Moved from imbi-automations (ADR 0029): typed for mypy, not yet for
# basedpyright.
# pyright: reportOptionalMemberAccess=false, reportRedeclaration=false
# ruff: noqa: ASYNC109, C901, PLR0912, PLR0913, PLR0915, PLR2004, RET504, RET507, TRY004, TRY300
"""Claude Code integration for AI-powered code transformations.

Provides integration with Claude Code SDK for executing complex multi-file
analysis and transformations using Claude AI, supporting both agent-based
workflows and direct Anthropic API queries.
"""

import asyncio
import hashlib
import json
import logging
import pathlib
import typing
import weakref

import anthropic
import claude_agent_sdk
import pydantic
from anthropic import types as anthropic_types
from claude_agent_sdk import types

from imbi.swarm import git, hooks, mixins, models, prompts, tracker, utils

LOGGER = logging.getLogger(__name__)
BASE_PATH = pathlib.Path(__file__).parent
COMMIT = 'commit'
# The model proxy authenticates the pod, not this key; the SDKs need one.
PROXY_API_KEY = 'placeholder'
#: The cap on the UTF-8 bytes of the system prompt. The SDK gives it to
#: the CLI in one argument, and Linux limits one argument to 128 KiB.
PROMPT_BYTES = 120 * 1024
#: The instructions of the engine for its Claude Code sessions.
ENGINE_PROMPT = BASE_PATH / 'claude-code' / 'CLAUDE.md'

# Serializes marketplace/plugin installation across concurrently-running
# Claude instances. They all write to the same shared cache directory, so
# without this two projects can clone into the same path at once (or read a
# marketplace mid-clone before its manifest exists). Keyed by event loop
# because an asyncio.Lock binds to the loop it first contends on and raises
# if a different loop later uses it.
_PLUGIN_INSTALL_LOCKS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Lock
] = weakref.WeakKeyDictionary()


def _plugin_install_lock() -> asyncio.Lock:
    """Return the plugin install lock for the running event loop."""
    loop = asyncio.get_running_loop()
    lock = _PLUGIN_INSTALL_LOCKS.get(loop)
    if lock is None:
        lock = _PLUGIN_INSTALL_LOCKS[loop] = asyncio.Lock()
    return lock


def _marketplace_dir_name(
    name: str, marketplace: models.ClaudeMarketplace
) -> str:
    """Return the cache directory name of a marketplace.

    The name includes a short hash of the source, so two workflows that
    use the same marketplace name with different sources do not share a
    cache directory.
    """
    digest = hashlib.sha256(
        marketplace.source.model_dump_json().encode()
    ).hexdigest()
    return f'{name}-{digest[:12]}'


async def _install_marketplace(
    name: str, marketplace: models.ClaudeMarketplace, plugins_dir: pathlib.Path
) -> str:
    """Install a Claude Code marketplace by cloning its repository.

    Args:
        name: Marketplace identifier (e.g., 'aweber-marketplace')
        marketplace: Marketplace configuration with source details
        plugins_dir: Path to plugins directory (working_dir/.claude/plugins)

    Returns:
        The cache directory name of the marketplace

    Raises:
        RuntimeError: If git clone fails (including authentication errors)

    """
    marketplaces_dir = plugins_dir / 'marketplaces'
    marketplaces_dir.mkdir(parents=True, exist_ok=True)

    dir_name = _marketplace_dir_name(name, marketplace)
    marketplace_path = marketplaces_dir / dir_name

    # Skip if already cloned
    if marketplace_path.exists() and (marketplace_path / '.git').exists():
        LOGGER.debug(
            'Marketplace %s already installed at %s', name, marketplace_path
        )
        return dir_name

    LOGGER.info('Installing Claude marketplace: %s', name)

    source = marketplace.source
    if source.source == models.ClaudeMarketplaceSourceType.git:
        if not source.url:
            raise ValueError(f'Marketplace {name} missing git URL')

        # Clone the repository using git module
        LOGGER.debug(
            'Cloning marketplace from %s to %s', source.url, marketplace_path
        )
        try:
            await git.clone_to_directory(
                working_directory=plugins_dir,
                clone_url=source.url,
                destination=pathlib.Path('marketplaces') / dir_name,
                depth=None,
            )
            LOGGER.info('Successfully installed marketplace: %s', name)

        except RuntimeError as exc:
            raise RuntimeError(
                f'Failed to clone marketplace {name} from {source.url}. '
                f'This may be an authentication error if the repository '
                f'is private. Error: {exc}'
            ) from exc

    elif source.source == models.ClaudeMarketplaceSourceType.github:
        if not source.repo:
            raise ValueError(f'Marketplace {name} missing GitHub repo')

        # Convert GitHub repo to git URL
        git_url = f'https://github.com/{source.repo}.git'
        LOGGER.debug(
            'Cloning marketplace from %s to %s', git_url, marketplace_path
        )

        try:
            await git.clone_to_directory(
                working_directory=plugins_dir,
                clone_url=git_url,
                destination=pathlib.Path('marketplaces') / dir_name,
                depth=None,
            )
            LOGGER.info('Successfully installed marketplace: %s', name)

        except RuntimeError as exc:
            raise RuntimeError(
                f'Failed to clone marketplace {name} from {git_url}. '
                f'Error: {exc}'
            ) from exc

    elif source.source == models.ClaudeMarketplaceSourceType.directory:
        # For directory sources, verify path exists and symlink it
        if not source.path:
            raise ValueError(f'Marketplace {name} missing directory path')

        source_path = pathlib.Path(source.path)
        if not source_path.exists():
            raise RuntimeError(
                f'Marketplace directory does not exist: {source.path}'
            )

        # Create symlink so plugins can be found. Replace an old link,
        # which can dangle or point at a previous source path.
        if marketplace_path.is_symlink():
            marketplace_path.unlink()
        if not marketplace_path.exists():
            marketplace_path.symlink_to(source_path.resolve())
            LOGGER.debug(
                'Created symlink for marketplace %s: %s -> %s',
                name,
                marketplace_path,
                source_path,
            )
        else:
            LOGGER.debug(
                'Marketplace %s already linked at %s', name, marketplace_path
            )
    return dir_name


async def _install_plugins(
    enabled_plugins: dict[str, bool],
    plugins_dir: pathlib.Path,
    marketplace_dirs: dict[str, str] | None = None,
) -> list[str]:
    """Install enabled Claude Code plugins from marketplaces.

    Reads the marketplace manifest at .claude-plugin/marketplace.json to find
    plugin sources, then clones plugins to
    plugins_dir/installed/<marketplace dir>/<plugin>. Namespacing by
    marketplace prevents cache collisions when two marketplaces expose a
    plugin with the same name. Skips a plugin whose install path exists
    already (a plugin does not need a plugin.json manifest).

    Args:
        enabled_plugins: Map of "plugin@marketplace" to enabled state
        plugins_dir: Path to plugins directory (working_dir/.claude/plugins)
        marketplace_dirs: Map of marketplace name to its cache directory
            name (from ``_install_marketplace``). A name that is not in
            the map is its own directory name.

    Returns:
        List of installed plugin paths (for passing to SDK)

    Raises:
        RuntimeError: If plugin installation fails

    """
    installed_paths: list[str] = []
    marketplaces_dir = plugins_dir / 'marketplaces'
    installed_dir = plugins_dir / 'installed'
    installed_dir.mkdir(parents=True, exist_ok=True)

    for plugin_spec, enabled in enabled_plugins.items():
        if not enabled:
            continue

        # Parse plugin@marketplace format
        if '@' not in plugin_spec:
            LOGGER.warning(
                'Invalid plugin spec (missing @marketplace): %s', plugin_spec
            )
            continue

        plugin_name, marketplace_name = plugin_spec.rsplit('@', 1)
        marketplace_dir = (marketplace_dirs or {}).get(
            marketplace_name, marketplace_name
        )

        # Namespace plugin cache by marketplace to avoid collisions when
        # two marketplaces expose plugins with the same name.
        marketplace_install_dir = installed_dir / marketplace_dir
        marketplace_install_dir.mkdir(parents=True, exist_ok=True)

        # Check if plugin already cloned or linked. Plugins installed to
        # installed_dir, not marketplace
        plugin_path = marketplace_install_dir / plugin_name
        if plugin_path.exists():
            LOGGER.debug(
                'Plugin %s already installed at %s', plugin_name, plugin_path
            )
            installed_paths.append(str(plugin_path))
            continue

        # Locate marketplace
        marketplace_path = marketplaces_dir / marketplace_dir
        if not marketplace_path.exists():
            raise RuntimeError(
                f'Marketplace {marketplace_name} not found for plugin '
                f'{plugin_name}. Ensure marketplace is installed first.'
            )

        # Read marketplace manifest
        manifest_path = (
            marketplace_path / '.claude-plugin' / 'marketplace.json'
        )
        if not manifest_path.exists():
            raise RuntimeError(
                f'Marketplace manifest not found at {manifest_path}'
            )

        try:
            manifest = json.loads(manifest_path.read_text())
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f'Invalid marketplace manifest at {manifest_path}: {exc}'
            ) from exc

        # Find plugin in manifest
        plugin_entry = None
        for plugin in manifest.get('plugins', []):
            if plugin.get('name') == plugin_name:
                plugin_entry = plugin
                break

        if not plugin_entry:
            raise RuntimeError(
                f'Plugin {plugin_name} not found in marketplace manifest '
                f'{marketplace_name}'
            )

        # Get plugin source (can be string path or object)
        source = plugin_entry.get('source', {})

        LOGGER.info(
            'Installing plugin: %s from %s', plugin_name, marketplace_name
        )

        # String source = relative directory path from marketplace
        if isinstance(source, str):
            local_path = marketplace_path / source
            if not local_path.exists():
                raise RuntimeError(
                    f'Plugin directory does not exist: {local_path}'
                )
            if plugin_path.is_symlink():  # A dangling link
                plugin_path.unlink()
            plugin_path.symlink_to(local_path.resolve())
            installed_paths.append(str(plugin_path))
            LOGGER.info('Linked local plugin: %s', plugin_name)
            continue

        # Object source - check type
        source_type = source.get('source')

        if source_type == 'url':
            # Clone from git URL
            clone_url = source.get('url')
            if not clone_url:
                raise RuntimeError(
                    f'Plugin {plugin_name} has url source but no url specified'
                )

            LOGGER.debug(
                'Cloning plugin from %s to %s', clone_url, plugin_path
            )
            try:
                await git.clone_to_directory(
                    working_directory=marketplace_install_dir,
                    clone_url=clone_url,
                    destination=pathlib.Path(plugin_name),
                    depth=None,
                )
                LOGGER.info('Successfully installed plugin: %s', plugin_name)
                installed_paths.append(str(plugin_path))
            except RuntimeError as exc:
                raise RuntimeError(
                    f'Failed to clone plugin {plugin_name} from '
                    f'{clone_url}: {exc}'
                ) from exc

        elif source_type == 'github':
            # Clone from GitHub repo
            repo = source.get('repo')
            if not repo:
                raise RuntimeError(
                    f'Plugin {plugin_name} has github source but no repo'
                )
            clone_url = f'https://github.com/{repo}.git'

            LOGGER.debug(
                'Cloning plugin from %s to %s', clone_url, plugin_path
            )
            try:
                await git.clone_to_directory(
                    working_directory=marketplace_install_dir,
                    clone_url=clone_url,
                    destination=pathlib.Path(plugin_name),
                    depth=None,
                )
                LOGGER.info('Successfully installed plugin: %s', plugin_name)
                installed_paths.append(str(plugin_path))
            except RuntimeError as exc:
                raise RuntimeError(
                    f'Failed to clone plugin {plugin_name} from '
                    f'{clone_url}: {exc}'
                ) from exc

        else:
            raise RuntimeError(
                f'Unsupported plugin source type: {source_type} '
                f'for {plugin_name}'
            )

    return installed_paths


class Agents(typing.TypedDict):
    """TypedDict for agent configuration."""

    planning: types.AgentDefinition | None
    task: types.AgentDefinition | None
    validation: types.AgentDefinition | None


def _merge_plugin_configs(
    main_config: models.ClaudePluginConfig,
    workflow_config: models.ClaudePluginConfig,
) -> models.ClaudePluginConfig:
    """Merge workflow plugin config with main config.

    Workflow config values take precedence for enabled_plugins.
    Marketplaces are merged with workflow values taking precedence.
    Local plugins are concatenated.

    Args:
        main_config: Plugin config from main Configuration
        workflow_config: Plugin config from WorkflowConfiguration

    Returns:
        Merged ClaudePluginConfig

    """
    # Merge enabled_plugins (workflow overrides main)
    merged_enabled = {**main_config.enabled_plugins}
    merged_enabled.update(workflow_config.enabled_plugins)

    # Merge marketplaces (workflow overrides main for same key)
    merged_marketplaces = {**main_config.marketplaces}
    merged_marketplaces.update(workflow_config.marketplaces)

    # Concatenate local plugins (deduplicate by path)
    seen_paths: set[str] = set()
    merged_local: list[models.ClaudeLocalPlugin] = []
    for plugin in main_config.local_plugins + workflow_config.local_plugins:
        if plugin.path not in seen_paths:
            seen_paths.add(plugin.path)
            merged_local.append(plugin)

    return models.ClaudePluginConfig(
        enabled_plugins=merged_enabled,
        marketplaces=merged_marketplaces,
        local_plugins=merged_local,
    )


AgentResult = models.ClaudeAgentResponse

# The response field that each agent role must set
_REQUIRED_RESPONSE_FIELD: dict[models.ClaudeAgentType | None, str] = {
    models.ClaudeAgentType.task: 'message',
    models.ClaudeAgentType.validation: 'validated',
}


def _tool_spec(
    tool: claude_agent_sdk.SdkMcpTool[typing.Any],
) -> dict[str, typing.Any]:
    """A tool of the engine for a session of the runner."""
    schema = typing.cast('dict[str, typing.Any]', tool.input_schema)
    return {
        'name': tool.name,
        'description': tool.description,
        'input_schema': schema,
        'required': list(schema.get('required') or []),
    }


def _tool_error(text: str) -> dict[str, typing.Any]:
    return {'content': [{'type': 'text', 'text': text}], 'is_error': True}


class Claude(mixins.WorkflowLoggerMixin):
    """Claude Code client for executing AI-powered code transformations."""

    def __init__(
        self,
        config: models.Configuration,
        context: models.WorkflowContext,
        verbose: bool = False,
    ) -> None:
        super().__init__(verbose)
        # The model proxy of the task holds the model key (D17).
        self.anthropic = anthropic.AsyncAnthropic(
            api_key=PROXY_API_KEY, base_url=config.model.base_url
        )
        self.agents: Agents = Agents(planning=None, task=None, validation=None)
        self.configuration = config
        self.context = context
        self.logger: logging.Logger = LOGGER
        self.session_id: str | None = None
        self.prompt_kwargs = {
            'commit_author': (
                f'{config.git.user_name} <{config.git.user_email}>'
            ),
            'commit_author_name': config.git.user_name,
            'commit_author_address': config.git.user_email,
            'workflow_name': context.workflow.configuration.name,
            'working_directory': self.context.working_directory,
        }
        self.tracker = tracker.Tracker.get_instance()
        self._set_workflow_logger(self.context.workflow)
        self._submitted_response: AgentResult | None = None
        self._merged_local_plugins: list[models.ClaudeLocalPlugin] = []
        self._installed_plugin_paths: list[str] = []
        self._plugins_installed = False
        self._pending_plugin_config: models.ClaudePluginConfig | None = None
        self._client: claude_agent_sdk.ClaudeSDKClient | None = None
        self._agent_type: models.ClaudeAgentType | None = None
        self._result_error: str | None = None
        # Initialize working directory and agents now, defer client creation
        self._settings_path = self._initialize_working_directory()

    def get_agent_prompt(self, agent_type: models.ClaudeAgentType) -> str:
        """Get the prompt content for a specific agent type.

        Args:
            agent_type: The type of agent (planning, task, validation)

        Returns:
            The agent's prompt content

        Raises:
            ValueError: If the agent type has no definition

        """
        agent_def = self.agents.get(agent_type.value)
        if agent_def is None:
            raise ValueError(f'No agent definition for {agent_type.value}')
        return agent_def.prompt

    async def agent_query(
        self,
        prompt: str,
        timeout: str = '1h',
        agent_type: models.ClaudeAgentType | None = None,
    ) -> AgentResult | None:
        """Execute an agent query and return unified response via MCP tool.

        Args:
            prompt: The prompt to send to the agent
            timeout: Maximum execution time in Go duration format (e.g., "30m",
                "1h", "90s")
            agent_type: The agent role. The response tool rejects a
                response without the required field of this role.

        Returns:
            ClaudeAgentResponse with fields populated by the agent

        Raises:
            RuntimeError: If agent didn't call submit_agent_response tool
            TimeoutError: If execution exceeds the specified timeout

        """
        # Parse timeout to seconds
        timeout_seconds = utils.parse_timeout(timeout)
        if self.configuration.claude.runner:
            return await self._runner_query(
                prompt, agent_type, timeout_seconds
            )

        # Execute SDK interaction with timeout wrapper
        try:
            result = await asyncio.wait_for(
                self._execute_sdk_query(prompt, agent_type),
                timeout=timeout_seconds,
            )
            return result
        except TimeoutError:
            # Attempt graceful shutdown
            LOGGER.warning(
                'Claude Code execution timed out after %s (%ds), '
                'attempting graceful shutdown',
                timeout,
                timeout_seconds,
            )
            try:
                await asyncio.wait_for(self._client.disconnect(), timeout=5)
            except TimeoutError:
                LOGGER.warning(
                    'Claude SDK disconnect failed due to timeout '
                    '(process may need forceful termination)'
                )
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning(
                    'Claude SDK disconnect failed: %s '
                    '(process may need forceful termination)',
                    exc,
                )

            raise TimeoutError(
                f'Claude Code execution timed out after {timeout} '
                f'({timeout_seconds}s)'
            ) from None

    async def _ensure_plugins_installed(self) -> None:
        """Install Claude marketplaces and plugins if not already done.

        Installs to the shared cache directory so marketplaces and plugins
        are reused across projects within a single CLI invocation (and
        across invocations) instead of being re-cloned per project.

        This is called lazily before the first agent query to avoid
        running async code from __init__ which may be called from
        an already-running event loop.
        """
        if self._plugins_installed or self._pending_plugin_config is None:
            return

        LOGGER.debug('Installing Claude marketplaces and plugins')
        plugins_dir = self.configuration.cache_dir / 'claude-plugins'
        async with _plugin_install_lock():
            if self._plugins_installed:
                return
            try:
                self._installed_plugin_paths = (
                    await self._install_marketplaces_and_plugins(
                        self._pending_plugin_config, plugins_dir
                    )
                )
                self._plugins_installed = True
            except RuntimeError as exc:
                LOGGER.error(
                    'Failed to install Claude marketplaces/plugins: %s', exc
                )
                raise

    async def _execute_sdk_query(
        self,
        prompt: str,
        agent_type: models.ClaudeAgentType | None = None,
    ) -> AgentResult | None:
        """Execute SDK query and capture tool-based response.

        Args:
            prompt: The prompt to send to the agent
            agent_type: The agent role, for the response tool

        Returns:
            ClaudeAgentResponse populated by the agent via MCP tool

        Raises:
            RuntimeError: If agent didn't call submit_agent_response tool,
                or if the SDK run ended with an error result

        """
        self._submitted_response: AgentResult | None = None
        self._agent_type = agent_type
        self._result_error = None

        # Install plugins before creating client so we know the paths
        await self._ensure_plugins_installed()

        # Create client lazily after plugins are installed
        if self._client is None:
            self._client = self._create_client()

        await self._client.connect()
        try:
            await self._client.query(prompt)
            async for message in self._client.receive_response():
                self._parse_message(message)
        finally:
            try:
                await self._client.disconnect()
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug('SDK disconnect failed: %s', exc)

        if self._result_error is not None:
            raise RuntimeError(
                f'Claude Code run ended with an error: {self._result_error}'
            )
        if self._submitted_response is None:
            raise RuntimeError(
                'No response received from Claude Code - agent must call '
                'submit_agent_response tool'
            )

        return self._submitted_response

    async def custom_tool_session(
        self,
        prompt: str,
        *,
        mcp_server_name: str,
        tools: list[claude_agent_sdk.SdkMcpTool[typing.Any]],
        allowed_tools: list[str],
        cwd: pathlib.Path | None = None,
        timeout: str = '5m',
    ) -> None:
        """Run a one-shot SDK session with custom MCP tools.

        Reuses the initialized working dir, settings, and installed plugin
        paths from this Claude instance. Does not use the planning/task/
        validation agent structure — the prompt is submitted directly.

        When the runner runs the session, it records each call of a
        tool, and the handler of the tool runs here after the session.
        """
        timeout_seconds = utils.parse_timeout(timeout)
        if self.configuration.claude.runner:
            calls = await self._runner_session(
                prompt,
                'jira',
                [_tool_spec(tool) for tool in tools],
                cwd or self.context.working_directory,
                timeout_seconds,
            )
            handlers = {tool.name: tool.handler for tool in tools}
            for call in calls:
                await handlers[call['name']](call['arguments'])
            return
        mcp_servers: dict[str, typing.Any] = {
            mcp_server_name: claude_agent_sdk.create_sdk_mcp_server(
                mcp_server_name, '1.0.0', tools
            )
        }

        async def run() -> None:
            # Inside the timeout: plugin installation can clone repos.
            await self._ensure_plugins_installed()
            sdk_plugins: list[types.SdkPluginConfig] = [
                types.SdkPluginConfig(type='local', path=plugin.path)
                for plugin in self._merged_local_plugins
            ]
            for plugin_path in self._installed_plugin_paths:
                sdk_plugins.append(
                    types.SdkPluginConfig(type='local', path=plugin_path)
                )
            client = claude_agent_sdk.ClaudeSDKClient(
                claude_agent_sdk.ClaudeAgentOptions(
                    allowed_tools=allowed_tools,
                    cwd=cwd or self.context.working_directory,
                    effort=self.configuration.claude.effort,
                    mcp_servers=mcp_servers,
                    model=self.configuration.model.model,
                    env=self._sdk_env(),
                    plugins=sdk_plugins,
                    settings=str(self._settings_path),
                    setting_sources=['local'],
                    permission_mode='bypassPermissions',
                )
            )
            await client.connect()
            try:
                await client.query(prompt)
                async for message in client.receive_response():
                    self._parse_message(message)
            finally:
                try:
                    await client.disconnect()
                except Exception as exc:  # noqa: BLE001
                    LOGGER.debug('SDK disconnect failed: %s', exc)

        await asyncio.wait_for(run(), timeout=timeout_seconds)

    async def anthropic_query(self, prompt: str) -> str:
        """Use the Anthropic API to run one-off tasks.

        Uses the model that the runner pinned for this run (D17).
        """
        message = await self.anthropic.messages.create(
            model=self.configuration.model.model,
            max_tokens=8192,
            messages=[{'role': 'user', 'content': prompt}],
        )
        if isinstance(message.content[0], anthropic_types.TextBlock):
            return message.content[0].text
        LOGGER.warning(
            'Expected TextBlock response, got: %s',
            message.content[0].__class__,
        )
        return ''

    def _submit_response(
        self, args: dict[str, typing.Any]
    ) -> dict[str, typing.Any]:
        """Validate and keep a response from the submit_agent_response tool.

        Rejects a response without the required field of the active agent
        role, so the agent can submit again.
        """
        LOGGER.debug('submit_agent_response tool invoked with: %r', args)
        try:
            response = models.ClaudeAgentResponse.model_validate(args)
        except pydantic.ValidationError as err:
            return _tool_error(f'Error: invalid response - {err}')
        field = _REQUIRED_RESPONSE_FIELD.get(self._agent_type)
        if field and getattr(response, field) is None:
            return _tool_error(
                f'Error: the {self._agent_type.value} agent must set "{field}"'
            )
        self._submitted_response = response
        return {
            'content': [
                {'type': 'text', 'text': 'Response submitted successfully'}
            ]
        }

    def _sdk_env(self) -> dict[str, str]:
        """Send the model calls of Claude Code to the model proxy."""
        return {
            'ANTHROPIC_BASE_URL': self.configuration.model.base_url,
            'ANTHROPIC_API_KEY': PROXY_API_KEY,
        }

    def _workflow_prompt(self) -> str:
        """The rendered prompt of the workflow, or an empty string."""
        prompt = self.context.workflow.configuration.prompt
        if not prompt:
            return ''
        if not isinstance(prompt, pydantic.AnyUrl):
            raise RuntimeError
        return prompts.render(self.context, prompt, **self.prompt_kwargs)

    def _system_prompt(self) -> str:
        """The engine instructions, the system prompt of the Imbi agent,
        and the prompt of the workflow.

        Raises:
            RuntimeError: The prompt is larger than one CLI argument.

        """
        parts = [
            ENGINE_PROMPT.read_text(),
            self.configuration.claude.system_prompt,
            self._workflow_prompt(),
        ]
        system_prompt = '\n\n---\n\n'.join(part for part in parts if part)
        size = len(system_prompt.encode())
        if size > PROMPT_BYTES:
            raise RuntimeError(
                f'System prompt is {size} bytes, more than the '
                f'{PROMPT_BYTES} byte limit of a CLI argument'
            )
        return system_prompt

    async def _runner_session(
        self,
        prompt: str,
        role: str,
        tools: list[dict[str, typing.Any]],
        cwd: pathlib.Path,
        timeout: int,
        engine_prompt: str = '',
        workflow_prompt: str = '',
    ) -> list[dict[str, typing.Any]]:
        """Ask the runner to run a Claude Code session with the
        configuration of the Imbi agent (ADR 0029). The runner records
        the calls of ``tools`` and returns them. ``role`` (``agent`` or
        ``jira``) picks the MCP server of the tools. The runner puts the
        system prompt of the agent between ``engine_prompt`` and
        ``workflow_prompt``.

        Raises:
            TimeoutError: The session took more than ``timeout`` seconds.
            RuntimeError: The session ended with an error.

        """
        reply = await self.configuration.broker.run_session(
            {
                'prompt': prompt,
                'role': role,
                'engine_prompt': engine_prompt,
                'workflow_prompt': workflow_prompt,
                'cwd': str(cwd),
                'timeout': timeout,
                'tools': tools,
            }
        )
        if reply.get('timed_out'):
            raise TimeoutError(
                f'Claude Code execution timed out after {timeout}s'
            )
        if reply.get('error'):
            raise RuntimeError(
                f'Claude Code run ended with an error: {reply["error"]}'
            )
        return list(reply.get('calls') or [])

    async def _runner_query(
        self,
        prompt: str,
        agent_type: models.ClaudeAgentType | None,
        timeout: int,
    ) -> AgentResult:
        """:meth:`agent_query` in a session of the runner. The last
        valid ``submit_agent_response`` call is the response."""
        self._submitted_response = None
        self._agent_type = agent_type
        field = _REQUIRED_RESPONSE_FIELD.get(agent_type)
        calls = await self._runner_session(
            prompt,
            'agent',
            [
                {
                    'name': 'submit_agent_response',
                    'description': 'Submit the final agent response '
                    '(required)',
                    'input_schema': (
                        models.ClaudeAgentResponse.model_json_schema()
                    ),
                    'required': [field] if field else [],
                }
            ],
            self.context.working_directory / 'repository',
            timeout,
            ENGINE_PROMPT.read_text(),
            self._workflow_prompt(),
        )
        for call in calls:
            self._submit_response(call['arguments'])
        if self._submitted_response is None:
            raise RuntimeError(
                'No response received from Claude Code - agent must call '
                'submit_agent_response tool'
            )
        return self._submitted_response

    def _create_client(self) -> claude_agent_sdk.ClaudeSDKClient:
        """Create the Claude SDK client using pre-initialized settings."""
        LOGGER.debug('Claude Code settings: %s', self._settings_path)

        # Create MCP tool for unified agent responses
        @claude_agent_sdk.tool(
            'submit_agent_response',
            'Submit the final agent response (required)',
            models.ClaudeAgentResponse.model_json_schema(),
        )
        async def submit_agent_response(
            args: dict[str, typing.Any],
        ) -> dict[str, typing.Any]:
            """Submit unified agent response via MCP tool."""
            return self._submit_response(args)

        agent_tools = claude_agent_sdk.create_sdk_mcp_server(
            'agent_tools', '1.0.0', [submit_agent_response]
        )

        system_prompt = self._system_prompt()

        mcp_servers: dict[str, typing.Any] = {'agent_tools': agent_tools}

        # Build local plugins list for SDK (includes config local_plugins +
        # installed marketplace plugins)
        sdk_plugins: list[types.SdkPluginConfig] = [
            types.SdkPluginConfig(type='local', path=plugin.path)
            for plugin in self._merged_local_plugins
        ]
        # Add installed marketplace plugins
        for plugin_path in self._installed_plugin_paths:
            sdk_plugins.append(
                types.SdkPluginConfig(type='local', path=plugin_path)
            )

        if sdk_plugins:
            LOGGER.debug(
                'Passing %d plugins to Claude SDK: %s',
                len(sdk_plugins),
                [p['path'] for p in sdk_plugins],
            )

        options = claude_agent_sdk.ClaudeAgentOptions(
            agents=dict(self.agents),
            allowed_tools=[
                'Bash',
                'Bash(git:*)',
                'BashOutput',
                'Edit',
                'Glob',
                'Grep',
                'KillShell',
                'MultiEdit',
                'Read',
                'Skill',
                'Task',
                'Write',
                'WebFetch',
                'WebSearch',
                'SlashCommand',
                'mcp__agent_tools__submit_agent_response',
            ],
            cwd=self.context.working_directory / 'repository',
            effort=self.configuration.claude.effort,
            mcp_servers=mcp_servers,
            model=self.configuration.model.model,
            env=self._sdk_env(),
            plugins=sdk_plugins,
            settings=str(self._settings_path),
            setting_sources=['local'],
            system_prompt=types.SystemPromptPreset(
                type='preset', preset='claude_code', append=system_prompt
            ),
            permission_mode='bypassPermissions',
        )

        return claude_agent_sdk.ClaudeSDKClient(options)

    async def _install_marketplaces_and_plugins(
        self,
        merged_plugins: models.ClaudePluginConfig,
        plugins_dir: pathlib.Path,
    ) -> list[str]:
        """Install Claude marketplaces and plugins to the working directory.

        Args:
            merged_plugins: Merged plugin configuration
            plugins_dir: Path to plugins directory
                (working_dir/.claude/plugins)

        Returns:
            List of installed plugin paths (for passing to SDK)

        Raises:
            RuntimeError: If installation fails

        """
        plugins_dir.mkdir(parents=True, exist_ok=True)

        # Install marketplaces first
        marketplace_dirs = {
            name: await _install_marketplace(name, marketplace, plugins_dir)
            for name, marketplace in merged_plugins.marketplaces.items()
        }

        # Then install plugins from those marketplaces
        if merged_plugins.enabled_plugins:
            return await _install_plugins(
                merged_plugins.enabled_plugins, plugins_dir, marketplace_dirs
            )
        return []

    def _initialize_working_directory(self) -> pathlib.Path:
        """Setup dynamic agents and settings for claude-agents action.

        Returns:
            Path to generated settings.json file

        """
        claude_dir = self.context.working_directory / '.claude'
        commands_dir = claude_dir / 'commands'
        commands_dir.mkdir(parents=True, exist_ok=True)

        for file in (BASE_PATH / 'claude-code' / 'commands').rglob('*'):
            if file.suffix == '.j2':
                content = prompts.render(
                    self.context, file, **self.prompt_kwargs
                )
            else:
                content = file.read_text(encoding='utf-8')
            commands_dir.joinpath(file.name.rstrip('.j2')).write_text(
                content, encoding='utf-8'
            )

        output_styles_dir = claude_dir / 'output-style'
        output_styles_dir.mkdir(parents=True, exist_ok=True)

        for agent_type in models.ClaudeAgentType:
            self.agents[agent_type.value] = self._parse_agent_file(agent_type)

        # Create custom settings.json - disable all global settings
        settings = claude_dir / 'settings.json'
        settings_config: dict[str, typing.Any] = {
            'hooks': {},
            'outputStyle': 'json',
            'settingSources': ['project', 'local'],
        }

        # Add merged plugin configuration
        merged_plugins = _merge_plugin_configs(
            self.configuration.claude.plugins,
            self.context.workflow.configuration.plugins,
        )

        # Store plugin config for async installation later
        # (in _ensure_plugins_installed)
        if merged_plugins.marketplaces or merged_plugins.enabled_plugins:
            self._pending_plugin_config = merged_plugins

        # Add enabled plugins to settings
        if merged_plugins.enabled_plugins:
            settings_config['enabledPlugins'] = merged_plugins.enabled_plugins

        # Add extra marketplaces to settings
        if merged_plugins.marketplaces:
            extra_marketplaces: dict[str, typing.Any] = {}
            for name, marketplace in merged_plugins.marketplaces.items():
                source = marketplace.source
                source_config: dict[str, str] = {'source': source.source.value}
                if source.repo:
                    source_config['repo'] = source.repo
                if source.url:
                    source_config['url'] = source.url
                if source.path:
                    source_config['path'] = source.path
                extra_marketplaces[name] = {'source': source_config}
            settings_config['extraKnownMarketplaces'] = extra_marketplaces

        # Store merged local plugins for use in _create_client
        self._merged_local_plugins = merged_plugins.local_plugins

        settings.write_text(
            json.dumps(settings_config, indent=2), encoding='utf-8'
        )

        with settings.open('r', encoding='utf-8') as f:
            LOGGER.debug('Claude Code settings: %s', f.read())

        return settings

    def _log_message(
        self,
        message_type: str,
        content: str
        | list[
            claude_agent_sdk.TextBlock
            | claude_agent_sdk.ThinkingBlock
            | claude_agent_sdk.ContentBlock
            | claude_agent_sdk.ToolUseBlock
            | claude_agent_sdk.ToolResultBlock
        ],
    ) -> None:
        """Log the message from Claude Code passed in as a dataclass."""
        if isinstance(content, list):
            for entry in content:
                if isinstance(
                    entry,
                    claude_agent_sdk.ToolUseBlock
                    | claude_agent_sdk.ToolResultBlock,
                ):
                    continue
                elif isinstance(entry, claude_agent_sdk.TextBlock):
                    self.logger.debug(
                        '[%s] %s: %s',
                        self.context.imbi_project.slug,
                        message_type,
                        entry.text.rstrip(':'),
                    )
                elif isinstance(entry, claude_agent_sdk.ThinkingBlock):
                    self.logger.debug(
                        '[%s] %s: [thinking] %s',
                        self.context.imbi_project.slug,
                        message_type,
                        entry.thinking[:100] + '...'
                        if len(entry.thinking) > 100
                        else entry.thinking,
                    )
                elif isinstance(
                    entry,
                    claude_agent_sdk.ToolUseBlock
                    | claude_agent_sdk.ToolResultBlock,
                ):
                    self.logger.debug(
                        '[%s] %s: %r',
                        self.context.imbi_project.slug,
                        message_type,
                        entry,
                    )
                else:
                    raise RuntimeError(f'Unknown message type: {type(entry)}')
        else:
            self.logger.debug(
                '[%s] %s: %s',
                self.context.imbi_project.slug,
                message_type,
                content,
            )

    def _parse_agent_file(
        self, agent_type: models.ClaudeAgentType
    ) -> types.AgentDefinition:
        """Parse the agent file and return the agent.

        Expects format:
        ---
        name: agent_name
        description: Agent description
        tools: Tool1, Tool2, Tool3
        model: inherit
        ---
        Prompt content here...
        """
        agent_file = (
            BASE_PATH / 'claude-code' / 'agents' / f'{agent_type.value}.md.j2'
        )
        content = agent_file.read_text(encoding='utf-8')

        # Split frontmatter and prompt content
        parts = content.split('---', 2)
        if len(parts) < 3:
            raise ValueError(
                f'Invalid agent file format for {agent_type.value}'
            )

        # Parse frontmatter manually (simple YAML-like format)
        frontmatter = {}
        for line in parts[1].strip().split('\n'):
            if ':' in line:
                key, value = line.split(':', 1)
                frontmatter[key.strip()] = value.strip()

        # Extract prompt (everything after second ---)
        prompt = parts[2].strip()

        # Parse tools (comma-separated string to list)
        tools_str = frontmatter.get('tools', '')
        tools = [t.strip() for t in tools_str.split(',')] if tools_str else []

        return types.AgentDefinition(
            description=frontmatter.get('description', ''),
            prompt=prompts.render(
                self.context, template=prompt, **self.prompt_kwargs
            ),
            tools=tools,
            model=frontmatter.get('model', 'inherit'),  # type: ignore
        )

    def _parse_message(self, message: claude_agent_sdk.Message) -> None:
        """Parse the response from Claude Code."""
        current = hooks.session.get()
        if current is not None and current.on_message is not None:
            current.on_message(message)
        if isinstance(message, claude_agent_sdk.AssistantMessage):
            self._log_message('Claude Assistant', message.content)
            # Check for tool use blocks
            for content in message.content:
                if isinstance(content, claude_agent_sdk.ToolUseBlock):
                    LOGGER.debug(
                        'Tool use detected: %s with input: %r',
                        content.name,
                        content.input,
                    )
        elif isinstance(message, claude_agent_sdk.SystemMessage):
            self.logger.debug(
                '%s Claude System: %s',
                self.context.imbi_project.slug,
                message.data,
            )
        elif isinstance(message, claude_agent_sdk.UserMessage):
            self._log_message('Claude User', message.content)
        elif isinstance(message, claude_agent_sdk.ResultMessage):
            if self.session_id != message.session_id:
                self.session_id = message.session_id
            self.tracker.add_claude_run(message)
            if message.is_error:
                self._result_error = message.result or message.subtype
                LOGGER.error('Claude Error: %s', message.result)
            else:
                LOGGER.debug(
                    'Result (%s): %r', message.session_id, message.result
                )
