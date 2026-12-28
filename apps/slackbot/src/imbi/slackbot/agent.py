"""Non-streaming Claude tool loop for the Slack bot.

Given a reconstructed conversation, run Claude with the Imbi toolset,
executing any tool calls in a loop (up to ``max_rounds``) until Claude
stops requesting tools, and return the final assistant text.

"""

from __future__ import annotations

import collections
import logging
import typing
from collections import abc

import anthropic

from imbi.common import external_mcp
from imbi.common.prompts import skills
from imbi.slackbot import identity, mcp

if typing.TYPE_CHECKING:
    import collections.abc

    import slackwright

LOGGER = logging.getLogger(__name__)

# A status callback receives a short human-readable progress string.
StatusCallback = typing.Callable[[str], 'collections.abc.Awaitable[None]']

# Tool results larger than this (characters, ~4 chars/token) are replaced
# with an error so a single chatty tool cannot blow up the context window
# across rounds.
_DEFAULT_MAX_TOOL_RESULT_CHARS = 200_000

_RATE_LIMIT_MESSAGE = (
    "I'm being rate limited right now. Please try again in a moment."
)
_OVERLOADED_MESSAGE = (
    'The model is overloaded right now. Please try again in a moment.'
)
_TOO_LONG_MESSAGE = (
    'This conversation got too long for me to process. Try starting a '
    'new thread or narrowing your question.'
)
_GENERIC_ERROR_MESSAGE = (
    'Sorry — I hit an error talking to the model. Please try again.'
)
#: The name of the ticket create tool, without the suffix that FastMCP
#: makes from the API's mount path and method.
_CREATE_TICKET_TOOL = 'create_ticket_'
#: Tools that the slackbot runs itself: each takes the tool input and
#: returns the result text and whether it is an error.
type LocalTools = dict[
    str,
    abc.Callable[[dict[str, typing.Any]], abc.Awaitable[tuple[str, bool]]],
]

#: The server-side tool that loads deferred tools on demand, so their
#: definitions reach the context only when the model finds them.
TOOL_SEARCH_NAME = 'tool_search_tool_bm25'
_TOOL_SEARCH = {
    'type': 'tool_search_tool_bm25_20251119',
    'name': TOOL_SEARCH_NAME,
}
#: Blocks of a server-side tool: the API runs them, and they go back in
#: the assistant turn as they are.
_SERVER_TOOL_BLOCKS = frozenset({'server_tool_use', 'tool_search_tool_result'})

_TOOL_RESULT_TOO_LARGE = (
    'ERROR: the tool returned too much data to process. Narrow the '
    'request (filter, paginate, or ask for fewer fields) and try again.'
)


def _map_api_error(exc: anthropic.APIError) -> str:
    """Map an Anthropic API error to a user-facing message."""
    if isinstance(exc, anthropic.RateLimitError):
        return _RATE_LIMIT_MESSAGE
    status = getattr(exc, 'status_code', None)
    if status == 529 or isinstance(exc, anthropic.InternalServerError):
        return _OVERLOADED_MESSAGE
    message = str(getattr(exc, 'message', '') or exc).lower()
    if 'prompt is too long' in message or 'too many tokens' in message:
        return _TOO_LONG_MESSAGE
    return _GENERIC_ERROR_MESSAGE


def _describe_tools(tool_uses: list[dict[str, typing.Any]]) -> str:
    """Build a short status string naming the tools about to run."""
    names = sorted({str(t['name']) for t in tool_uses})
    listed = ', '.join(f'`{name}`' for name in names)
    return f'Looking up data with {listed}…'


def _collect(
    content: list[typing.Any],
) -> tuple[str, list[dict[str, typing.Any]], list[dict[str, typing.Any]]]:
    """Split a response's content into text, assistant blocks, tool uses.

    Returns:
        ``(text, assistant_blocks, tool_uses)`` where ``assistant_blocks``
        is the content to echo back as the assistant turn and ``tool_uses``
        are the ``tool_use`` blocks to execute.

    """
    text_parts: list[str] = []
    assistant_blocks: list[dict[str, typing.Any]] = []
    tool_uses: list[dict[str, typing.Any]] = []
    for block in content:
        if block.type == 'text':
            text_parts.append(block.text)
            assistant_blocks.append({'type': 'text', 'text': block.text})
        elif block.type == 'tool_use':
            tool_block = {
                'type': 'tool_use',
                'id': block.id,
                'name': block.name,
                'input': block.input,
            }
            assistant_blocks.append(tool_block)
            tool_uses.append(tool_block)
        elif block.type in _SERVER_TOOL_BLOCKS:
            assistant_blocks.append(
                block.model_dump(mode='json', exclude_none=True)
            )
    return '\n'.join(text_parts), assistant_blocks, tool_uses


def _tool_result_block(
    tool_use_id: str,
    content: str,
    *,
    is_error: bool,
) -> dict[str, typing.Any]:
    """Build an Anthropic ``tool_result`` block, flagged on failure."""
    block: dict[str, typing.Any] = {
        'type': 'tool_result',
        'tool_use_id': tool_use_id,
        'content': content,
    }
    if is_error:
        block['is_error'] = True
    return block


def _tool_list(
    tools: list[dict[str, typing.Any]],
    deferred: list[dict[str, typing.Any]],
) -> list[dict[str, typing.Any]]:
    """Build the tools of a request: ``deferred`` ones load only when
    the tool search tool finds them.

    """
    if not deferred:
        return tools
    return [
        _TOOL_SEARCH,
        *tools,
        *({**tool, 'defer_loading': True} for tool in deferred),
    ]


def _tool_input(
    tool_use: dict[str, typing.Any],
    idempotency_prefix: str | None,
    creates: collections.Counter[str],
) -> dict[str, typing.Any]:
    """The input of ``tool_use``, with the idempotency key of the turn
    when it creates an agent task.

    """
    tool_input: dict[str, typing.Any] = tool_use['input']
    if not idempotency_prefix or not str(tool_use['name']).startswith(
        _CREATE_TICKET_TOOL
    ):
        return tool_input
    agent_slug = str(tool_input.get('agent_slug', ''))
    creates[agent_slug] += 1
    return {
        **tool_input,
        'idempotency_key': (
            f'{idempotency_prefix}:{agent_slug}:{creates[agent_slug]}'
        ),
    }


async def _execute(
    manager: mcp.MCPManager,
    toolkit: slackwright.Toolkit | None,
    external: external_mcp.ExternalMCPManager,
    name: str,
    tool_input: dict[str, typing.Any],
    auth_token: str,
    local_tools: LocalTools,
) -> tuple[str, bool]:
    """Run a tool in ``toolkit`` when it is set, in ``local_tools`` or
    ``external`` when one owns the tool, else in the Imbi MCP manager.

    """
    if name in local_tools:
        return await local_tools[name](tool_input)
    if toolkit is not None:
        result = await toolkit.call(name, tool_input)
        return result.text, result.is_error
    if name == skills.TOOL_NAME:
        return await skills.execute(
            identity.get_graph(), tool_input, org_id=external.org_id
        )
    if external.has_tool(name):
        return await external.execute_tool(name, tool_input)
    return await manager.execute_tool(name, tool_input, auth_token)


async def run_turn(
    *,
    messages: list[dict[str, typing.Any]],
    system: str,
    tools: list[dict[str, typing.Any]] | None,
    auth_token: str,
    deferred_tools: list[dict[str, typing.Any]] | None = None,
    model: str,
    max_tokens: int,
    max_rounds: int,
    on_status: StatusCallback | None = None,
    max_tool_result_chars: int = _DEFAULT_MAX_TOOL_RESULT_CHARS,
    temperature: float | None = None,
    idempotency_prefix: str | None = None,
    tracking: dict[str, typing.Any] | None = None,
    toolkit: slackwright.Toolkit | None = None,
    external: external_mcp.ExternalMCPManager,
    api_client: anthropic.AsyncAnthropic,
    local_tools: LocalTools | None = None,
) -> str:
    """Run one user turn through Claude and the tool loop.

    Args:
        messages: Conversation history in Anthropic message format. The
            final message must be the user's latest input.
        system: The system prompt.
        tools: Anthropic tool definitions, or ``None`` for no tools.
        deferred_tools: Tool definitions that load only when the model
            finds them with the tool search tool, which is added when
            there are any.
        auth_token: Per-user bearer token forwarded on every tool call.
        model: Claude model id.
        max_tokens: Max output tokens per response.
        max_rounds: Max tool-use rounds before giving up.
        on_status: Optional async callback invoked with a short progress
            string each time tools are about to run.
        max_tool_result_chars: Tool results larger than this are replaced
            with an error to protect the context window.
        temperature: Sampling temperature, or ``None`` for the model
            default.
        idempotency_prefix: When set, every agent task create gets the
            key ``<prefix>:<agent slug>:<n>``, where ``n`` counts the
            creates for that agent in this turn. The model's own key is
            replaced, so a redelivered event makes no second task.
        tracking: PostHog AI observability keyword arguments from
            :func:`client.tracking`, added to every model call.
        external: The external MCP manager of the user's organization.
        toolkit: Optional slackwright toolkit for the current thread. Its
            tools are added to ``tools``, and calls to them run in the
            toolkit instead of the MCP manager.
        api_client: The client of the call (:func:`client.client_for`).
        local_tools: The slackbot's own tools of this turn, by name. Their
            definitions must be in ``tools``.

    Returns:
        The assistant's final text (concatenated across rounds).

    """
    manager = mcp.get_manager()
    local_tools = local_tools or {}
    accumulated: list[str] = []
    # Work on a copy so appending assistant/tool-result turns does not
    # mutate the caller-supplied list.
    messages = list(messages)
    creates: collections.Counter[str] = collections.Counter()
    slack_tools = toolkit.anthropic() if toolkit else []
    slack_tool_names = {str(tool['name']) for tool in slack_tools}
    tools = _tool_list(
        [*(tools or []), *external.get_tools(), *slack_tools],
        deferred_tools or [],
    )

    for _round in range(max_rounds):
        kwargs: dict[str, typing.Any] = {
            'model': model,
            'max_tokens': max_tokens,
            'system': system,
            'messages': messages,
            # Each round resends the turn so far: cache it for the next.
            'cache_control': {'type': 'ephemeral'},
            **(tracking or {}),
        }
        if tools:
            kwargs['tools'] = tools
        if temperature is not None:
            kwargs['temperature'] = temperature

        try:
            response = typing.cast(
                'anthropic.types.Message',
                await api_client.messages.create(**kwargs),
            )
        except anthropic.APIError as exc:
            LOGGER.exception('Anthropic API error')
            return _map_api_error(exc)

        text, assistant_blocks, tool_uses = _collect(response.content)
        if text:
            accumulated.append(text)

        if response.stop_reason == 'max_tokens':
            accumulated.append(
                f'_(The reply was cut off at the {max_tokens}-token output '
                'limit. Any tool calls in it did not run. Send "continue" '
                'to resume, or ask for smaller steps.)_'
            )
        if response.stop_reason == 'pause_turn':
            # A long server-side tool run: send the turn back to resume.
            messages.append({'role': 'assistant', 'content': assistant_blocks})
            continue
        if response.stop_reason != 'tool_use' or not tool_uses:
            break

        messages.append({'role': 'assistant', 'content': assistant_blocks})

        if on_status is not None:
            await on_status(_describe_tools(tool_uses))

        tool_results: list[dict[str, typing.Any]] = []
        for tool_use in tool_uses:
            tool_input = _tool_input(tool_use, idempotency_prefix, creates)
            result_text, is_error = await _execute(
                manager,
                toolkit if tool_use['name'] in slack_tool_names else None,
                external,
                tool_use['name'],
                tool_input,
                auth_token,
                local_tools,
            )
            if len(result_text) > max_tool_result_chars:
                LOGGER.warning(
                    'Tool %s returned %d chars (> %d); replacing with error',
                    tool_use['name'],
                    len(result_text),
                    max_tool_result_chars,
                )
                result_text, is_error = _TOOL_RESULT_TOO_LARGE, True
            tool_results.append(
                _tool_result_block(
                    tool_use['id'], result_text, is_error=is_error
                )
            )
        messages.append({'role': 'user', 'content': tool_results})
    else:
        accumulated.append('_(Reached the tool-call limit before finishing.)_')

    return '\n\n'.join(part for part in accumulated if part).strip()
