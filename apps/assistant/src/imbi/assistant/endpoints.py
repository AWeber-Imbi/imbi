"""FastAPI endpoints for the AI assistant."""

import asyncio
import json
import logging
import typing

import anthropic
import fastapi
import fastapi.security
from fastapi import responses

from imbi.assistant import (
    age_ops,
    auth,
    client,
    client_tools,
    mcp,
    models,
    settings,
    system_prompt,
)
from imbi.common import external_mcp, graph
from imbi.common import models as common_models
from imbi.common.llm import resolve as llm_resolve
from imbi.common.prompts import resolve
from imbi.common.prompts import system as prompt_system

if typing.TYPE_CHECKING:
    import collections.abc

LOGGER = logging.getLogger(__name__)

AuthDep = typing.Annotated[
    auth.AuthContext,
    fastapi.Depends(auth.get_current_user),
]

_ORG_MEMBER_QUERY: typing.LiteralString = """
MATCH (o:Organization {{slug: {org_slug}}})
OPTIONAL MATCH (u:User {{email: {email}}})-[:MEMBER_OF]->(o)
RETURN o.id AS id, u IS NOT NULL AS member
"""


async def member_org_id(
    org_slug: str, db: graph.Pool, auth_ctx: AuthDep
) -> str:
    """Return the id of the organization when the user is a member.

    Raises:
        403: The user is not a member of the organization.
        404: No such organization, or it has no id yet.

    """
    records = await db.execute(
        _ORG_MEMBER_QUERY,
        {'org_slug': org_slug, 'email': auth_ctx.require_user.email},
        ['id', 'member'],
    )
    org_id = graph.parse_agtype(records[0]['id']) if records else None
    if not org_id:
        raise fastapi.HTTPException(
            status_code=404, detail='Organization not found'
        )
    if not graph.parse_agtype(records[0]['member']):
        raise fastapi.HTTPException(
            status_code=403, detail='Not a member of the organization'
        )
    return str(org_id)


OrgId = typing.Annotated[str, fastapi.Depends(member_org_id)]

#: Blocks of a server-side tool: the API runs them, and they go back in
#: the assistant turn as they are.
_SERVER_TOOL_BLOCKS = frozenset({'server_tool_use', 'tool_search_tool_result'})

# Every route is in one organization, and checks that the user is a
# member of it. FastAPI caches the dependency, so a route that takes
# ``OrgId`` too does not run the query again.
assistant_router = fastapi.APIRouter(
    prefix='/organizations/{org_slug}',
    tags=['Assistant'],
    dependencies=[fastapi.Depends(member_org_id)],
)


def _require_assistant() -> None:
    """Raise 503 if the assistant is not available."""
    if not client.is_available():
        raise fastapi.HTTPException(
            status_code=503,
            detail='AI assistant is not available',
        )


async def _catalog_model(
    db: graph.Graph, user: common_models.User, org_id: str, model_id: str
) -> prompt_system.ConsumerModel | None:
    """Return the catalog model of the vendor ``model_id`` in the
    organization ``org_id``, with every check of the resolver (enabled,
    provider, teams, spend cap, driver). ``None``: the id is the
    configured model and is not in the catalog.

    Raises:
        imbi.common.prompts.resolve.ModelNotAllowed: Another id that is
            not in the catalog.
        llm_resolve.ModelUnusable: The model cannot be used.

    """
    found = await prompt_system.request_model(
        db, user.email, model_id, admin=user.is_admin, org_id=org_id
    )
    if found is None and model_id != settings.get_assistant_settings().model:
        raise resolve.ModelNotAllowed(
            f'The model {model_id!r} is not in the catalog'
        )
    return found


# --- Conversation CRUD ---


@assistant_router.post(
    '/conversations',
    response_model=models.ConversationResponse,
    status_code=201,
)
async def create_conversation(
    org_id: OrgId,
    db: graph.Pool,
    auth_ctx: AuthDep,
    body: models.CreateConversationRequest | None = None,
) -> models.ConversationResponse:
    """Create a new conversation."""
    _require_assistant()
    assistant_settings = settings.get_assistant_settings()
    user = auth_ctx.require_user
    requested = body.model if body and body.model else None
    # The model in the request, else the model of the prompt version,
    # else the default model of the organization, else the configured
    # model (ADR 0018).
    try:
        if requested is not None:
            chosen = await _catalog_model(db, user, org_id, requested)
        else:
            # An operator override replaces the CMS prompt and its model.
            chosen = None
            if not assistant_settings.system_prompt:
                chosen = await prompt_system.load_model(
                    db,
                    assistant_settings.prompt_ref,
                    user.email,
                    admin=user.is_admin,
                    org_id=org_id,
                )
            chosen = chosen or await prompt_system.default_model(
                db, user.email, admin=user.is_admin, org_id=org_id
            )
            if chosen is None:
                chosen = await _catalog_model(
                    db, user, org_id, assistant_settings.model
                )
    except llm_resolve.ModelUnusable as e:
        raise llm_resolve.http_error(e) from e
    model = (
        chosen.model_id
        if chosen is not None
        else requested or assistant_settings.model
    )
    # Each turn uses this catalog row, not another row with the same
    # vendor id (#1063).
    conv = await age_ops.create_conversation(
        db,
        user_email=user.email,
        org_id=org_id,
        model=model,
        ai_model_id=None if chosen is None else chosen.ai_model_id,
    )
    return models.conversation_to_response(conv)


@assistant_router.get(
    '/conversations',
    response_model=list[models.ConversationResponse],
)
async def list_conversations(
    org_id: OrgId,
    db: graph.Pool,
    auth_ctx: AuthDep,
    limit: int = 20,
    offset: int = 0,
    include_archived: bool = False,
) -> list[models.ConversationResponse]:
    """List the current user's conversations."""
    limit = max(1, min(limit, 100))
    offset = max(0, offset)
    convs = await age_ops.list_conversations(
        db,
        user_email=auth_ctx.require_user.email,
        org_id=org_id,
        limit=limit,
        offset=offset,
        include_archived=include_archived,
    )
    return [models.conversation_to_response(c) for c in convs]


@assistant_router.get(
    '/conversations/{conversation_id}',
    response_model=models.ConversationWithMessagesResponse,
)
async def get_conversation(
    conversation_id: str,
    org_id: OrgId,
    db: graph.Pool,
    auth_ctx: AuthDep,
) -> models.ConversationWithMessagesResponse:
    """Get a conversation with its messages."""
    conv = await age_ops.get_conversation(
        db, conversation_id, auth_ctx.require_user.email, org_id
    )
    if not conv:
        raise fastapi.HTTPException(
            status_code=404,
            detail='Conversation not found',
        )
    msgs = await age_ops.get_messages(db, conversation_id)
    resp = models.conversation_to_response(conv)
    return models.ConversationWithMessagesResponse(
        **resp.model_dump(),
        messages=[models.message_to_response(m) for m in msgs],
    )


@assistant_router.delete(
    '/conversations/{conversation_id}',
    status_code=204,
)
async def delete_conversation(
    conversation_id: str,
    org_id: OrgId,
    db: graph.Pool,
    auth_ctx: AuthDep,
) -> None:
    """Delete a conversation and its messages."""
    deleted = await age_ops.delete_conversation(
        db, conversation_id, auth_ctx.require_user.email, org_id
    )
    if not deleted:
        raise fastapi.HTTPException(
            status_code=404,
            detail='Conversation not found',
        )


@assistant_router.patch(
    '/conversations/{conversation_id}',
    response_model=models.ConversationResponse,
)
async def update_conversation(
    conversation_id: str,
    org_id: OrgId,
    body: models.UpdateConversationRequest,
    db: graph.Pool,
    auth_ctx: AuthDep,
) -> models.ConversationResponse:
    """Update a conversation's title or archive status."""
    if body.title is not None:
        await age_ops.update_conversation_title(
            db,
            conversation_id,
            auth_ctx.require_user.email,
            org_id,
            body.title,
        )
    if body.is_archived is True:
        await age_ops.archive_conversation(
            db,
            conversation_id,
            auth_ctx.require_user.email,
            org_id,
        )

    conv = await age_ops.get_conversation(
        db, conversation_id, auth_ctx.require_user.email, org_id
    )
    if not conv:
        raise fastapi.HTTPException(
            status_code=404,
            detail='Conversation not found',
        )
    return models.conversation_to_response(conv)


# --- Current conversation (shared by every browser) ---


@assistant_router.get(
    '/current-conversation',
    response_model=models.ConversationResponse | None,
)
async def get_current_conversation(
    org_id: OrgId,
    db: graph.Pool,
    auth_ctx: AuthDep,
) -> models.ConversationResponse | None:
    """Get the user's current conversation, or null for a new one."""
    conv = await age_ops.get_current_conversation(
        db, auth_ctx.require_user.email, org_id
    )
    return models.conversation_to_response(conv) if conv else None


@assistant_router.put('/current-conversation', status_code=204)
async def set_current_conversation(
    org_id: OrgId,
    body: models.SetCurrentConversationRequest,
    db: graph.Pool,
    auth_ctx: AuthDep,
) -> None:
    """Set the user's current conversation; null starts a new one."""
    email = auth_ctx.require_user.email
    if body.conversation_id is not None and not (
        await age_ops.get_conversation(db, body.conversation_id, email, org_id)
    ):
        raise fastapi.HTTPException(
            status_code=404,
            detail='Conversation not found',
        )
    await age_ops.set_current_conversation(
        db, email, org_id, body.conversation_id
    )


# --- SSE Streaming ---


def _build_api_message(
    msg: models.Message,
) -> dict[str, typing.Any]:
    """Reconstruct Anthropic API message format."""
    if msg.role == 'assistant' and (msg.tool_use or msg.server_tool_blocks):
        return _build_assistant_message(
            {
                'text': msg.content,
                'server_blocks': msg.server_tool_blocks or [],
            },
            msg.tool_use or [],
        )
    if msg.role == 'user' and msg.tool_results:
        return {
            'role': 'user',
            'content': msg.tool_results,
        }
    return {'role': msg.role, 'content': msg.content}


def _prune_tool_search(
    messages: list[dict[str, typing.Any]],
    tools: list[dict[str, typing.Any]] | None,
) -> list[dict[str, typing.Any]]:
    """Remove stored tool search data that ``tools`` cannot satisfy.

    The API rejects a reference to a tool that is not in ``tools``, so
    one renamed or removed operation would break a conversation for
    good. Without the search tool, its blocks are removed too.

    A server tool call with no result stays only while its turn runs,
    so that a paused turn can resume. After the next user message, the
    API rejects it.
    """
    names = {tool['name'] for tool in tools or []}
    answered: set[str] = set()
    turn_start = 0
    for index, message in enumerate(messages):
        if isinstance(message['content'], str):
            if message['role'] == 'user':
                turn_start = index
            continue
        answered.update(
            block['tool_use_id']
            for block in message['content']
            if block['type'] == 'tool_search_tool_result'
        )
    pruned: list[dict[str, typing.Any]] = []
    for index, message in enumerate(messages):
        if isinstance(message['content'], str):
            pruned.append(message)
            continue
        content: list[dict[str, typing.Any]] = []
        for block in message['content']:
            if block['type'] in _SERVER_TOOL_BLOCKS:
                if mcp.TOOL_SEARCH_NAME not in names:
                    continue
                if (
                    block['type'] == 'server_tool_use'
                    and index < turn_start
                    and block['id'] not in answered
                ):
                    continue
                result: typing.Any = block.get('content')
                if 'tool_references' in (result or {}):
                    found: list[dict[str, str]] = result['tool_references']
                    references = [
                        reference
                        for reference in found
                        if reference['tool_name'] in names
                    ]
                    pruned_block = {
                        **block,
                        'content': {**result, 'tool_references': references},
                    }
                    content.append(pruned_block)
                    continue
            content.append(block)
        if content:
            pruned.append({**message, 'content': content})
    return pruned


def _parse_tool_input(raw: str) -> dict[str, typing.Any]:
    """Parse the streamed JSON input of a tool call."""
    try:
        parsed: dict[str, typing.Any] = json.loads(raw or '{}')
    except json.JSONDecodeError:
        return {}
    return parsed


def _sse_event(event_type: str, data: typing.Any) -> str:
    """Format an SSE event string."""
    return f'event: {event_type}\ndata: {json.dumps(data)}\n\n'


async def _generate_title(
    api_client: anthropic.AsyncAnthropic,
    user_message: str,
    assistant_response: str,
    model: str,
    tracking: dict[str, typing.Any] | None = None,
) -> str:
    """Generate a short conversation title."""
    try:
        response = await api_client.messages.create(
            **(tracking or {}),
            # Explicit, so the checker picks the non-streaming overload.
            stream=False,
            model=model,
            # Thinking counts against the limit, so leave room for it.
            max_tokens=2048,
            messages=[
                {
                    'role': 'user',
                    'content': (
                        'Generate a short title (max 6 '
                        'words) for this conversation. '
                        'Reply with ONLY the title, no '
                        'quotes or punctuation.'
                        f'\n\nUser: {user_message[:200]}'
                        f'\nAssistant:'
                        f' {assistant_response[:200]}'
                    ),
                },
            ],
        )
        # A thinking block can come before the text.
        title = ''.join(
            b.text for b in response.content if b.type == 'text'
        ).strip()
        return title[:100] or 'New conversation'
    except Exception:
        LOGGER.exception('Failed to generate conversation title')
        return 'New conversation'


async def _process_stream_events(
    stream: typing.Any,
    tool_use_blocks: list[dict[str, typing.Any]],
    state: dict[str, typing.Any],
) -> collections.abc.AsyncIterator[str]:
    """Process streaming events from the Anthropic API.

    The blocks of server-side tools go to ``state['server_blocks']``,
    to be sent back to the model as they are.
    """
    # The tool call whose input is streaming. A server tool call is a
    # dumped block, so it has a ``type``.
    current: dict[str, typing.Any] | None = None
    current_tool_input = ''

    async for event in stream:
        if event.type == 'content_block_start':
            block = event.content_block
            current_tool_input = ''
            if block.type == 'tool_use':
                current = {'id': block.id, 'name': block.name, 'input': {}}
                tool_use_blocks.append(current)
                yield _sse_event(
                    'tool_use_start',
                    {
                        'id': block.id,
                        'name': block.name,
                    },
                )
            elif block.type in _SERVER_TOOL_BLOCKS:
                kept = block.model_dump(mode='json', exclude_none=True)
                state['server_blocks'].append(kept)
                current = kept if block.type == 'server_tool_use' else None
        elif event.type == 'content_block_delta':
            delta = event.delta
            if delta.type == 'text_delta':
                state['text'] += delta.text
                yield _sse_event('text', {'text': delta.text})
            elif delta.type == 'input_json_delta':
                current_tool_input += delta.partial_json
                if current is None or 'type' not in current:
                    yield _sse_event(
                        'tool_input',
                        {
                            'partial_json': (delta.partial_json),
                        },
                    )
        elif event.type == 'content_block_stop':
            if current is not None:
                current['input'] = _parse_tool_input(current_tool_input)
                current = None
            yield _sse_event('content_block_stop', {})
        elif event.type == 'message_delta':
            state['stop_reason'] = event.delta.stop_reason
            if hasattr(event, 'usage') and event.usage:
                state['usage'] = {
                    'input_tokens': (event.usage.input_tokens),
                    'output_tokens': (event.usage.output_tokens),
                }


def _build_assistant_message(
    state: dict[str, typing.Any],
    tool_use_blocks: list[dict[str, typing.Any]],
) -> dict[str, typing.Any]:
    """Build the ``assistant`` API message for a tool-use round."""
    content: list[dict[str, typing.Any]] = []
    if state['text']:
        content.append({'type': 'text', 'text': state['text']})
    content.extend(state['server_blocks'])
    content.extend(
        {
            'type': 'tool_use',
            'id': tb['id'],
            'name': tb['name'],
            'input': tb['input'],
        }
        for tb in tool_use_blocks
    )
    return {'role': 'assistant', 'content': content}


async def _build_tools_and_system(
    db: graph.Graph,
    mcp_manager: mcp.MCPManager,
    auth_ctx: auth.AuthContext,
    org_id: str,
) -> tuple[list[dict[str, typing.Any]] | None, prompt_system.SystemPrompt]:
    """Build the Anthropic tool payload and system prompt from
    the current MCP, server, and client tool sets. The external MCP
    tools are those of the conversation's organization.

    The Imbi API tools number in the hundreds, so they load only when
    the model finds them with the tool search tool.
    """
    ext_manager = await external_mcp.get_manager(db, org_id)
    await ext_manager.sync_enabled(db)
    deferred = mcp_manager.get_tools()
    all_tools = [
        *([mcp.TOOL_SEARCH] if deferred else []),
        *mcp.get_server_tools(),
        *client_tools.get_tools(),
        *ext_manager.get_tools(),
        *({**tool, 'defer_loading': True} for tool in deferred),
    ]
    system = await system_prompt.build_system_prompt(
        db,
        auth_ctx,
        org_id=org_id,
        tool_names=[
            *([mcp.TOOL_SEARCH_NAME] if deferred else []),
            *mcp_manager.get_tool_names(),
            mcp.REFRESH_TOOL_NAME,
            *client_tools.get_tool_names(),
            *ext_manager.get_tool_names(),
        ],
    )
    return (all_tools or None), system


async def _run_external_tool(
    ext_manager: external_mcp.ExternalMCPManager,
    tb: dict[str, typing.Any],
    tool_results: list[dict[str, typing.Any]],
) -> collections.abc.AsyncIterator[str]:
    """Execute an external MCP tool, appending its result."""
    yield _sse_event(
        'tool_executing',
        {'id': tb['id'], 'name': tb['name']},
    )
    result_text, is_error = await ext_manager.execute_tool(
        tb['name'], tb['input']
    )
    tool_results.append(_tool_result_block(tb['id'], result_text, is_error))
    yield _sse_event(
        'tool_result',
        {'id': tb['id'], 'name': tb['name']},
    )


async def _run_openapi_tool(
    mcp_manager: mcp.MCPManager,
    tb: dict[str, typing.Any],
    tool_results: list[dict[str, typing.Any]],
    auth_token: str | None,
) -> collections.abc.AsyncIterator[str]:
    """Execute an OpenAPI-backed tool, appending its result."""
    yield _sse_event(
        'tool_executing',
        {'id': tb['id'], 'name': tb['name']},
    )
    result_text, is_error = await mcp_manager.execute_tool(
        tb['name'], tb['input'], auth_token
    )
    tool_results.append(_tool_result_block(tb['id'], result_text, is_error))
    yield _sse_event(
        'tool_result',
        {'id': tb['id'], 'name': tb['name']},
    )


def _truncate_tool_result(content: str) -> str:
    """Bound a tool result to ``max_tool_result_chars``.

    A tool that returns more than the configured limit — e.g. an
    unpaginated ``list_projects`` for a large org, which the API
    documents as "megabytes" — would otherwise be embedded verbatim,
    overflow the model's context window (HTTP 400), and, because the
    round is persisted before the next request runs, permanently brick
    the conversation. Keeping the head of the payload and appending a
    notice lets the model recover by narrowing its next call.
    """
    limit = settings.get_assistant_settings().max_tool_result_chars
    if limit <= 0 or len(content) <= limit:
        return content
    approx_tokens = len(content) // 4
    notice = (
        '\n\n[Tool result truncated: the full result was '
        f'{len(content)} characters (~{approx_tokens} tokens), '
        f'exceeding the {limit}-character limit; only the first '
        f'{limit} characters are shown. Re-run with a narrower query '
        '— pass slim=true, add filter predicates, or request a single '
        'item or page instead of the full collection.]'
    )
    return content[:limit] + notice


def _tool_result_block(
    tool_use_id: str,
    content: str,
    is_error: bool,
) -> dict[str, typing.Any]:
    """Build an Anthropic ``tool_result`` block, flagged on failure.

    Setting ``is_error: true`` is what tells Claude the tool call
    failed so it can react (e.g. correct its inputs) instead of
    consuming the error payload as a successful result.

    Oversized results are truncated (see :func:`_truncate_tool_result`)
    so a single large payload cannot overflow the context window.
    """
    block: dict[str, typing.Any] = {
        'type': 'tool_result',
        'tool_use_id': tool_use_id,
        'content': _truncate_tool_result(content),
    }
    if is_error:
        block['is_error'] = True
    return block


async def _run_server_tool(
    mcp_manager: mcp.MCPManager,
    tb: dict[str, typing.Any],
    tool_results: list[dict[str, typing.Any]],
    auth_ctx: auth.AuthContext,
    rebuild: dict[str, typing.Any],
    db: graph.Graph,
    org_id: str,
) -> collections.abc.AsyncIterator[str]:
    """Handle the refresh-all-tool-sources server tool.

    Refreshes both the Imbi API OpenAPI surface and the external MCP
    server connections, then rebuilds the combined tool list. The two
    refreshes are independent: a failure on one is reported but does
    not abort the other.
    """
    yield _sse_event(
        'tool_executing',
        {'id': tb['id'], 'name': tb['name']},
    )
    # OpenAPI refresh.
    openapi_success: bool
    openapi_count: int
    openapi_error: str | None = None
    try:
        openapi_success, openapi_count = await mcp_manager.reinitialize()
    except Exception as exc:
        LOGGER.exception('OpenAPI tool refresh failed')
        openapi_success, openapi_count = False, 0
        openapi_error = str(exc)
    # External MCP refresh.
    external_success: bool
    external_count: int
    external_error: str | None = None
    try:
        external_success, external_count = await external_mcp.reinitialize(
            db, org_id
        )
    except Exception as exc:
        LOGGER.exception('External MCP refresh failed')
        external_success, external_count = False, 0
        external_error = str(exc)
    # Rebuild the combined tools/system so subsequent rounds see the
    # union of refreshed sources, even if only one source refreshed
    # cleanly.
    if openapi_success or external_success:
        tools, prompt = await _build_tools_and_system(
            db, mcp_manager, auth_ctx, org_id
        )
        rebuild['tools'], rebuild['system'] = tools, prompt.text
    openapi: dict[str, typing.Any] = {
        'success': openapi_success,
        'tool_count': openapi_count,
    }
    external: dict[str, typing.Any] = {
        'success': external_success,
        'tool_count': external_count,
    }
    payload: dict[str, typing.Any] = {
        'success': openapi_success and external_success,
        'tool_count': openapi_count + external_count,
        'openapi': openapi,
        'external_mcp': external,
    }
    if openapi_error is not None:
        openapi['error'] = openapi_error
    if external_error is not None:
        external['error'] = external_error
    is_error = not payload['success']
    tool_results.append(
        _tool_result_block(tb['id'], json.dumps(payload), is_error)
    )
    yield _sse_event(
        'tool_result',
        {'id': tb['id'], 'name': tb['name']},
    )


def _client_tool_event(
    tb: dict[str, typing.Any],
    tool_results: list[dict[str, typing.Any]],
) -> str:
    """Emit a client-action event and record its tool result."""
    tool_results.append(
        {
            'type': 'tool_result',
            'tool_use_id': tb['id'],
            'content': json.dumps({'success': True, 'action': tb['name']}),
        }
    )
    return _sse_event(
        'client_action',
        {'id': tb['id'], 'action': tb['name'], 'params': tb['input']},
    )


async def _dispatch_tool_uses(
    tool_use_blocks: list[dict[str, typing.Any]],
    tool_results: list[dict[str, typing.Any]],
    mcp_manager: mcp.MCPManager,
    ext_manager: external_mcp.ExternalMCPManager,
    auth_ctx: auth.AuthContext,
    auth_token: str | None,
    rebuild: dict[str, typing.Any],
    db: graph.Graph,
    org_id: str,
) -> collections.abc.AsyncIterator[str]:
    """Dispatch each tool_use block to the owning handler.

    Populates ``tool_results`` and, on a refresh, stores the rebuilt
    ``tools``/``system`` in ``rebuild``. ``db`` is forwarded to the
    refresh handler so the external MCP server list can be reread.
    """
    for tb in tool_use_blocks:
        if mcp.is_server_tool(tb['name']):
            async for chunk in _run_server_tool(
                mcp_manager, tb, tool_results, auth_ctx, rebuild, db, org_id
            ):
                yield chunk
            # external_mcp.reinitialize() replaces the organization's
            # manager, so re-read it before routing any later tool_use
            # blocks in this same dispatch.
            ext_manager = await external_mcp.get_manager(db, org_id)
        elif client_tools.is_client_tool(tb['name']):
            yield _client_tool_event(tb, tool_results)
        elif ext_manager.has_tool(tb['name']):
            async for chunk in _run_external_tool(
                ext_manager, tb, tool_results
            ):
                yield chunk
        else:
            async for chunk in _run_openapi_tool(
                mcp_manager, tb, tool_results, auth_token
            ):
                yield chunk


async def _persist_tool_round(
    db: graph.Graph,
    conversation_id: str,
    state: dict[str, typing.Any],
    tool_use_blocks: list[dict[str, typing.Any]],
    tool_results: list[dict[str, typing.Any]],
) -> None:
    """Write the assistant ``tool_use`` message and its matching
    ``tool_result`` user message in order, with no awaitable in
    between that could be cancelled.

    Called inside ``asyncio.shield`` from ``_stream_response`` so a
    client disconnect during the surrounding SSE stream can't leave
    the conversation with an orphan ``tool_use`` — which would make
    every future ``send_message`` 400 with "tool_use ids were found
    without tool_result blocks immediately after".

    A paused turn (``pause_turn``) has no tool results: only the
    assistant message is written.
    """
    await age_ops.add_message(
        db,
        conversation_id=conversation_id,
        role='assistant',
        content=state['text'],
        tool_use=tool_use_blocks,
        server_tool_blocks=state['server_blocks'] or None,
        token_usage=(state['usage'] or None),
    )
    if tool_results:
        await age_ops.add_message(
            db,
            conversation_id=conversation_id,
            role='user',
            content='',
            tool_results=tool_results,
        )


async def _stream_response(
    db: graph.Graph,
    conversation_id: str,
    org_id: str,
    auth_ctx: auth.AuthContext,
    api_messages: list[dict[str, typing.Any]],
    system: str,
    model: str,
    max_tokens: int,
    is_first_exchange: bool,
    user_message_content: str,
    api_client: anthropic.AsyncAnthropic,
    trace_id: str,
    tools: list[dict[str, typing.Any]] | None = None,
    auth_token: str | None = None,
    temperature: float | None = None,
) -> collections.abc.AsyncIterator[str]:
    """Stream an SSE response from the Anthropic API. ``api_client`` is
    the client of the turn (:func:`client.client_for`). ``trace_id`` is
    the id of the user message of the turn."""
    tracking = client.tracking(
        auth_ctx.require_user.email, trace_id, conversation_id
    )
    assistant_settings = settings.get_assistant_settings()
    max_rounds = assistant_settings.max_tool_rounds
    mcp_manager = mcp.get_manager()
    accumulated_text = ''

    state: dict[str, typing.Any] = {
        'text': '',
        'stop_reason': None,
        'usage': {},
        'server_blocks': [],
    }

    for _round in range(max_rounds):
        # Re-read each round in case a prior refresh replaced the
        # organization's external MCP manager.
        ext_manager = await external_mcp.get_manager(db, org_id)
        state = {
            'text': '',
            'stop_reason': None,
            'usage': {},
            'server_blocks': [],
        }
        tool_use_blocks: list[dict[str, typing.Any]] = []

        kwargs: dict[str, typing.Any] = {
            **tracking,
            'model': model,
            'max_tokens': max_tokens,
            'system': system,
            'messages': _prune_tool_search(api_messages, tools),
            # Each round resends the turn so far: cache it for the next.
            'cache_control': {'type': 'ephemeral'},
        }
        if tools:
            kwargs['tools'] = tools
        if temperature is not None:
            kwargs['temperature'] = temperature

        try:
            async with api_client.messages.stream(
                **kwargs,
            ) as stream:
                async for chunk in _process_stream_events(
                    stream, tool_use_blocks, state
                ):
                    yield chunk
        except anthropic.APIError as exc:
            LOGGER.exception('Anthropic API error')
            yield _sse_event(
                'error',
                {'message': str(exc)},
            )
            return

        accumulated_text += state['text']

        if state['stop_reason'] == 'pause_turn':
            # A long server-side tool run: send the turn back to resume.
            api_messages.append(_build_assistant_message(state, []))
            await asyncio.shield(
                _persist_tool_round(db, conversation_id, state, [], [])
            )
            continue

        if state['stop_reason'] != 'tool_use' or not tool_use_blocks:
            if state['stop_reason'] == 'max_tokens':
                # The reply was cut off, so its tool calls did not run.
                notice = (
                    f'\n\n[The reply was cut off at the {max_tokens}-token '
                    'output limit. Any tool calls in it did not run. Send '
                    '"continue" to resume, or ask for smaller steps.]'
                )
                state['text'] += notice
                yield _sse_event('text', {'text': notice})
            break

        api_messages.append(
            _build_assistant_message(state, tool_use_blocks),
        )

        tool_results: list[dict[str, typing.Any]] = []
        rebuild: dict[str, typing.Any] = {}
        async for chunk in _dispatch_tool_uses(
            tool_use_blocks,
            tool_results,
            mcp_manager,
            ext_manager,
            auth_ctx,
            auth_token,
            rebuild,
            db,
            org_id,
        ):
            yield chunk
        if 'tools' in rebuild:
            tools, system = rebuild['tools'], rebuild['system']

        api_messages.append(
            {'role': 'user', 'content': tool_results},
        )
        # Persist the assistant tool_use and its matching tool_results
        # as a pair. Anthropic rejects a conversation where a tool_use
        # is not followed by a tool_result in the next message, so a
        # client disconnect between these two writes would permanently
        # break the conversation. ``asyncio.shield`` keeps the pair
        # alive even if our async generator is cancelled at the next
        # ``yield``; running them in a single coroutine keeps the
        # write order intact.
        await asyncio.shield(
            _persist_tool_round(
                db,
                conversation_id,
                state,
                tool_use_blocks,
                tool_results,
            )
        )
    else:
        # The rounds ran out while the model still wanted tools. The
        # last round is already persisted with its results. Tell the
        # user the work is incomplete.
        notice = (
            f'\n\n[Stopped after {max_rounds} tool rounds. The work is '
            'not complete. Send "continue" to resume.]'
        )
        # The last round stored its blocks: do not store them again.
        state.update(text=notice, server_blocks=[])
        accumulated_text += notice
        yield _sse_event('text', {'text': notice})

    # Every tool round that ran is already persisted with its results.
    # Any tool_use left here did not run (e.g. a max_tokens cut-off, where
    # its input can be truncated JSON), so never store it: the UI would
    # show a call that did not run, and an orphan tool_use breaks the
    # next turn.
    msg = await age_ops.add_message(
        db,
        conversation_id=conversation_id,
        role='assistant',
        content=state['text'],
        server_tool_blocks=state['server_blocks'] or None,
        token_usage=(state['usage'] or None),
    )

    yield _sse_event(
        'done',
        {
            'message_id': msg.id,
            'usage': state['usage'],
        },
    )

    if is_first_exchange and accumulated_text:
        title = await _generate_title(
            api_client,
            user_message_content,
            accumulated_text,
            model,
            tracking,
        )
        await age_ops.update_conversation_title(
            db,
            conversation_id,
            auth_ctx.require_user.email,
            org_id,
            title,
        )
        yield _sse_event('title_updated', {'title': title})


def _prompt_params(
    prompt: prompt_system.SystemPrompt,
    model: str,
    default_max_tokens: int,
) -> tuple[int, float | None]:
    """Return the ``max_tokens`` and ``temperature`` for a turn.

    The prompt version's settings apply only when the version names no
    model or names the conversation's model. A conversation can use a
    different model (the caller chose one, or the version changed after
    the conversation started), and settings for one model can be
    invalid for another.
    """
    if prompt.model_id is not None and prompt.model_id != model:
        return default_max_tokens, None
    return prompt.max_tokens or default_max_tokens, prompt.temperature


@assistant_router.post(
    '/conversations/{conversation_id}/messages',
)
async def send_message(
    conversation_id: str,
    org_slug: str,
    org_id: OrgId,
    body: models.SendMessageRequest,
    db: graph.Pool,
    auth_ctx: AuthDep,
    credentials: (
        fastapi.security.HTTPAuthorizationCredentials | None
    ) = fastapi.Depends(auth.oauth2_scheme),  # noqa: B008
) -> responses.StreamingResponse:
    """Send a message and stream the response via SSE."""
    _require_assistant()

    conv = await age_ops.get_conversation(
        db, conversation_id, auth_ctx.require_user.email, org_id
    )
    if not conv:
        raise fastapi.HTTPException(
            status_code=404,
            detail='Conversation not found',
        )

    assistant_settings = settings.get_assistant_settings()
    msg_count = await age_ops.count_messages(db, conversation_id)
    max_turns = assistant_settings.max_conversation_turns
    if msg_count >= max_turns:
        raise fastapi.HTTPException(
            status_code=400,
            detail=(
                'Conversation has reached the maximum '
                'number of turns. Start a new'
                ' conversation.'
            ),
        )
    # Each turn checks the model of the conversation again: the teams,
    # the spend cap, and the provider can change after the conversation
    # starts (ADR 0018). imbi-api checks it again on each model call.
    user = auth_ctx.require_user
    found: prompt_system.ConsumerModel | None
    try:
        if conv.ai_model_id is not None:
            # The catalog row of the conversation, and no other (#1063).
            found = await prompt_system.catalog_model(
                db,
                user.email,
                conv.ai_model_id,
                admin=user.is_admin,
                org_id=org_id,
            )
        else:
            # A conversation from before #1063: by the vendor id.
            found = await _catalog_model(db, user, org_id, conv.model)
    except llm_resolve.ModelUnusable as e:
        raise llm_resolve.http_error(e) from e
    api_client = client.client_for(
        user.email, org_slug, None if found is None else found.ai_model_id
    )

    user_msg = await age_ops.add_message(
        db,
        conversation_id=conversation_id,
        role='user',
        content=body.content,
    )

    all_msgs = await age_ops.get_messages(db, conversation_id)
    api_messages: list[dict[str, typing.Any]] = [
        _build_api_message(m) for m in all_msgs
    ]

    mcp_manager = mcp.get_manager()
    try:
        tools, prompt = await _build_tools_and_system(
            db, mcp_manager, auth_ctx, org_id
        )
    except llm_resolve.ModelUnusable as e:
        raise llm_resolve.http_error(e) from e

    is_first_exchange = len(all_msgs) <= 2
    auth_token = credentials.credentials if credentials else None
    # The current vendor id of the catalog row: the row can change it.
    turn_model = conv.model if found is None else found.model_id
    max_tokens, temperature = _prompt_params(
        prompt, turn_model, assistant_settings.max_tokens
    )

    return responses.StreamingResponse(
        _stream_response(
            db=db,
            conversation_id=conversation_id,
            org_id=org_id,
            auth_ctx=auth_ctx,
            api_messages=api_messages,
            system=prompt.text,
            model=turn_model,
            max_tokens=max_tokens,
            is_first_exchange=is_first_exchange,
            user_message_content=body.content,
            tools=tools,
            auth_token=auth_token,
            temperature=temperature,
            api_client=api_client,
            trace_id=user_msg.id,
        ),
        media_type='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'Connection': 'keep-alive',
            'X-Accel-Buffering': 'no',
        },
    )
