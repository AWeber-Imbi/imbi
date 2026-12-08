# Moved from imbi-automations (ADR 0029): typed for mypy, not yet for
# basedpyright.
# pyright: reportOptionalMemberAccess=false
# ruff: noqa: ASYNC109, PLR0913, PLR2004, TRY004
"""Claude Code sessions and Anthropic API queries of the engine.

The runner runs each Claude Code session of the engine with the whole
configuration of the Imbi agent (#1419). The engine sends the session
through the broker and gets back the calls of its own tools.
"""

import logging
import pathlib
import typing

import anthropic
import claude_agent_sdk
import pydantic
from anthropic import types as anthropic_types
from claude_agent_sdk import types

from imbi.swarm import mixins, models, prompts, utils

LOGGER = logging.getLogger(__name__)
BASE_PATH = pathlib.Path(__file__).parent
# The model proxy authenticates the pod, not this key; the SDKs need one.
PROXY_API_KEY = 'placeholder'
#: The instructions of the engine for its Claude Code sessions.
ENGINE_PROMPT = BASE_PATH / 'claude-code' / 'CLAUDE.md'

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
    return {
        'name': tool.name,
        'description': tool.description,
        'input_schema': tool.input_schema,
    }


def _tool_error(text: str) -> dict[str, typing.Any]:
    return {'content': [{'type': 'text', 'text': text}], 'is_error': True}


class Claude(mixins.WorkflowLoggerMixin):
    """Claude Code sessions and Anthropic API queries of one project."""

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
        self.configuration = config
        self.context = context
        self.logger: logging.Logger = LOGGER
        self.prompt_kwargs = {
            'commit_author': (
                f'{config.git.user_name} <{config.git.user_email}>'
            ),
            'commit_author_name': config.git.user_name,
            'commit_author_address': config.git.user_email,
            'workflow_name': context.workflow.configuration.name,
            'working_directory': self.context.working_directory,
        }
        self._set_workflow_logger(self.context.workflow)
        self._submitted_response: AgentResult | None = None
        self._agent_type: models.ClaudeAgentType | None = None
        self.agents = {
            agent_type.value: self._parse_agent_file(agent_type)
            for agent_type in models.ClaudeAgentType
        }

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
    ) -> AgentResult:
        """Run a session of the runner; return the response that the
        agent gave with the ``submit_agent_response`` tool (its last
        valid call).

        Args:
            prompt: The prompt to send to the agent
            timeout: Maximum execution time in Go duration format (e.g., "30m",
                "1h", "90s")
            agent_type: The agent role. The response tool rejects a
                response without the required field of this role.

        Raises:
            RuntimeError: If agent didn't call submit_agent_response tool
            TimeoutError: If execution exceeds the specified timeout

        """
        self._submitted_response = None
        self._agent_type = agent_type
        schema = models.ClaudeAgentResponse.model_json_schema()
        if field := _REQUIRED_RESPONSE_FIELD.get(agent_type):
            schema['required'] = [*schema.get('required', []), field]
            schema['properties'][field] = {
                'not': {'type': 'null'},
                **schema['properties'][field],
            }
        calls = await self._runner_session(
            prompt,
            'agent',
            [
                {
                    'name': 'submit_agent_response',
                    'description': 'Submit the final agent response '
                    '(required)',
                    'input_schema': schema,
                }
            ],
            self.context.working_directory / 'repository',
            utils.parse_timeout(timeout),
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

    async def custom_tool_session(
        self,
        prompt: str,
        *,
        tools: list[claude_agent_sdk.SdkMcpTool[typing.Any]],
        cwd: pathlib.Path | None = None,
        timeout: str = '5m',
    ) -> None:
        """Run a session of the runner with ``tools`` (the Jira
        ``create_ticket`` action). The runner checks the arguments of
        each call against the schema of its tool and records it. The
        handler of the tool runs here for each call, after the session,
        so a failure of the handler (for example of the Jira request)
        does not go back to the model in that session.
        """
        calls = await self._runner_session(
            prompt,
            'jira',
            [_tool_spec(tool) for tool in tools],
            cwd or self.context.working_directory,
            utils.parse_timeout(timeout),
        )
        handlers = {tool.name: tool.handler for tool in tools}
        for call in calls:
            await handlers[call['name']](call['arguments'])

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

    def _workflow_prompt(self) -> str:
        """The rendered prompt of the workflow, or an empty string."""
        prompt = self.context.workflow.configuration.prompt
        if not prompt:
            return ''
        if not isinstance(prompt, pydantic.AnyUrl):
            raise RuntimeError
        return prompts.render(self.context, prompt, **self.prompt_kwargs)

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
