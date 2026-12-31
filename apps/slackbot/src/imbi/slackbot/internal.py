"""The internal routes that send Slack messages for imbi-api.

Only imbi-slackbot talks to Slack. The contract of the routes is in
:mod:`imbi.common.slack_messages`. imbi-api calls them with a token
from :func:`imbi.common.auth.core.create_slackbot_token`.
"""

import asyncio
import functools
import logging
import typing

import aiohttp
import fastapi
import jwt
from slack_sdk import errors
from slack_sdk.web import async_client
from slackwright import render

from imbi.common import (
    cache,
    slack_markdown,
    slack_messages,
    slack_threads,
    valkey,
)
from imbi.common.auth import core
from imbi.common.workflows.registry import slack as slack_step
from imbi.slackbot import identity, settings

LOGGER = logging.getLogger(__name__)

# slack_sdk's AsyncWebClient is only loosely typed (``**kwargs`` and
# untyped responses), so it is Any here.
SlackClient = typing.Any

#: Errors of a call to Slack that may come after Slack posted.
_TRANSPORT_ERRORS = (
    errors.SlackClientError,
    aiohttp.ClientError,
    TimeoutError,
)

#: Slack errors that can come after part of the call succeeded, so
#: the message may be posted: treated as a transport error.
_AMBIGUOUS = frozenset(
    {'fatal_error', 'internal_error', 'request_timeout', 'service_unavailable'}
)

#: Seconds that each call to Slack may take, and that all the parts of
#: a post may take together. The parts and the permalink together stay
#: under the 40 seconds that imbi-api waits for a post.
_TIMEOUT = 20
_SEND_TIMEOUT = 30
_PERMALINK_TIMEOUT = 5.0
#: Seconds that a list of the channels may take, under the 15 seconds
#: that imbi-api waits, and seconds that the list is kept:
#: ``conversations.list`` has a low rate limit.
_LIST_TIMEOUT = 12
_LIST_TTL = 300
_LIST_PAGE_SIZE = 1000
_HTTP_SERVER_ERROR = 500
_HTTP_TOO_MANY_REQUESTS = 429


def _authorize(
    authorization: typing.Annotated[str | None, fastapi.Header()] = None,
) -> None:
    """Accept only a slackbot token of imbi-api."""
    scheme, _, token = (authorization or '').partition(' ')
    try:
        # An empty token is not a valid token.
        core.verify_slackbot_token(token if scheme.lower() == 'bearer' else '')
    except jwt.InvalidTokenError:
        raise fastapi.HTTPException(
            status_code=401,
            detail={'error': 'unauthorized'},
            headers={'WWW-Authenticate': 'Bearer'},
        ) from None


router = fastapi.APIRouter(dependencies=[fastapi.Depends(_authorize)])


@functools.cache
def _client(token: str) -> SlackClient:
    # No retries: a retry after a lost response could post two times.
    return async_client.AsyncWebClient(
        token=token, timeout=_TIMEOUT, retry_handlers=[]
    )


def _slack() -> SlackClient:
    service = settings.get_slackbot_settings()
    if not service.enabled or not service.slack_bot_token:
        raise fastapi.HTTPException(
            status_code=503, detail={'error': 'slack_not_configured'}
        )
    return _client(service.slack_bot_token)


def _refusal(error: errors.SlackApiError) -> str | None:
    """Return the code of a refusal that posted nothing, or ``None``.

    A ``429`` is ``ratelimited`` with or without a code. ``None`` when
    Slack may have posted: a 5xx (slack_sdk gives a 5xx with an HTML
    body and no error code), a missing code, or a code in
    :data:`_AMBIGUOUS`. On a body that is not JSON, slack_sdk gives the
    raw HTTP response, which has no ``get``.
    """
    response: SlackClient = error.response
    status = getattr(response, 'status_code', None)
    if status == _HTTP_TOO_MANY_REQUESTS:
        return 'ratelimited'
    if isinstance(status, int) and status >= _HTTP_SERVER_ERROR:
        return None
    get = getattr(response, 'get', None)
    code: typing.Any = get('error') if callable(get) else None
    if not code or code in _AMBIGUOUS:
        return None
    return str(code)


def _ratelimited() -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=429, detail={'error': 'slack_ratelimited'}
    )


def _unreachable() -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=502, detail={'error': 'slack_unreachable'}
    )


def _lookup_failed() -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=503,
        detail={'error': 'slack_lookup_failed', 'retry': True},
    )


def _lookup_error(error: errors.SlackApiError) -> fastapi.HTTPException:
    if _refusal(error) == 'ratelimited':
        return _ratelimited()
    return _lookup_failed()


async def _user_id(
    slack: SlackClient, email: str, *, any_refusal: bool = False
) -> str | None:
    """Return the Slack user id of ``email``; ``None`` when there is none,
    or the user is a bot or is deactivated. With ``any_refusal``, a
    refusal from Slack other than a rate limit is ``None`` too.

    Raises:
        429: ``slack_ratelimited``.
        503: ``slack_lookup_failed``.

    """
    try:
        found = await slack.users_lookupByEmail(email=email)
        user: typing.Any = found.get('user') or {}
        user_id = str(user['id'])
    except errors.SlackApiError as error:
        refusal = _refusal(error)
        if refusal == 'users_not_found' or (
            any_refusal and refusal not in (None, 'ratelimited')
        ):
            return None
        raise _lookup_error(error) from None
    except (*_TRANSPORT_ERRORS, KeyError):
        raise _lookup_failed() from None
    if user.get('is_bot') or user.get('deleted'):
        return None
    return user_id


async def _with_mentions(slack: SlackClient, text: str) -> str:
    """Return ``text`` with each ``<@email>`` replaced by a mention of the
    Slack user of the email, or by the bare email when there is no such
    user or Slack refuses the lookup. The email of a template value has
    Markdown escapes (:func:`slack_markdown.escape`); the lookup
    uses the email without them."""
    emails = set(slack_step.MENTION.findall(text))
    if not emails:
        return text
    user_ids = {
        email: await _user_id(
            slack, slack_markdown.unescape(email), any_refusal=True
        )
        for email in emails
    }
    return slack_step.MENTION.sub(
        lambda match: (
            f'<@{user_ids[match[1]]}>' if user_ids[match[1]] else match[1]
        ),
        text,
    )


async def _direct_channel(slack: SlackClient, email: str) -> str | None:
    """Return the direct message channel with the Slack user of
    ``email``; ``None`` when there is none, or the user is a bot or is
    deactivated, so that a message never goes to an agent."""
    user_id = await _user_id(slack, email)
    if user_id is None:
        return None
    try:
        opened = await slack.conversations_open(users=user_id)
        return str(opened['channel']['id'])
    except errors.SlackApiError as error:
        if _refusal(error) == 'users_not_found':
            return None
        raise _lookup_error(error) from None
    except (*_TRANSPORT_ERRORS, KeyError):
        raise _lookup_failed() from None


_listed: cache.LRUCache[str, slack_messages.Channels] = cache.LRUCache(
    1, ttl=_LIST_TTL
)
_list_lock = asyncio.Lock()


@router.post(slack_messages.CHANNELS_PATH)
async def channels(
    request: slack_messages.ChannelsRequest,
) -> slack_messages.Channels:
    """List the public channels that are not archived."""
    slack = _slack()
    if request.organization_id != await identity.workspace_org_id():
        raise fastapi.HTTPException(
            status_code=503, detail={'error': 'slack_not_configured'}
        )
    found: list[slack_messages.Channel] = []
    try:
        # The limit includes the wait for the lock, so that a request
        # does not list after imbi-api stopped waiting.
        # shortcut: a workspace that takes more than _LIST_TIMEOUT to
        # list always fails; refresh in the background if one does.
        async with asyncio.timeout(_LIST_TIMEOUT), _list_lock:
            if cached := _listed.get('public'):
                return cached
            pages = await slack.conversations_list(
                types='public_channel',
                exclude_archived=True,
                limit=_LIST_PAGE_SIZE,
            )
            async for page in pages:
                found.extend(
                    slack_messages.Channel(id=c['id'], name=c['name'])
                    for c in page['channels']
                )
            result = slack_messages.Channels(
                channels=sorted(found, key=lambda c: c.name)
            )
            _listed.set('public', result)
            return result
    except errors.SlackApiError as error:
        raise _lookup_error(error) from None
    except _TRANSPORT_ERRORS:
        raise _lookup_failed() from None


async def _ticket_thread(
    ticket: slack_messages.Ticket, email: str
) -> slack_threads.Thread | None:
    """Return the thread of ``email`` for ``ticket``; ``None`` when there
    is none or Valkey fails, so that the message starts a thread."""
    try:
        return await slack_threads.get(
            valkey.get_client(), ticket.ticket_id, email
        )
    except Exception:
        LOGGER.exception(
            'Could not read the Slack thread of %s', ticket.short_id
        )
        return None


async def _keep_ticket_thread(
    ticket: slack_messages.Ticket, email: str, thread: slack_threads.Thread
) -> None:
    """Keep the thread of a message. Best effort: the message is
    posted, and when the thread is lost, the next one starts another
    thread."""
    try:
        await slack_threads.put(
            valkey.get_client(),
            slack_threads.TicketThread(
                ticket_id=ticket.ticket_id,
                short_id=ticket.short_id,
                email=email,
                org_id=ticket.org_id,
            ),
            thread,
        )
    except Exception:
        LOGGER.exception(
            'Could not keep the Slack thread of %s', ticket.short_id
        )


async def _keep_thread(
    request: slack_messages.PostRequest, root: str | None
) -> None:
    """Keep ``root`` as the thread of the person for the ticket of
    ``request``. A reply keeps the thread for another TTL; a new message
    starts the thread."""
    if root and request.ticket is not None and request.user is not None:
        await _keep_ticket_thread(
            request.ticket,
            request.user,
            slack_threads.Thread(request.channel, root),
        )


@router.post(slack_messages.RESOLVE_PATH)
async def resolve(
    request: slack_messages.ResolveRequest,
) -> slack_messages.Resolved:
    """Resolve the mentions, the direct message channel, and the thread
    of a message. Only reads from Slack."""
    slack = _slack()
    resolved = slack_messages.Resolved(
        text=await _with_mentions(slack, request.text)
    )
    if request.user is None:
        return resolved
    resolved.channel = await _direct_channel(slack, request.user)
    if resolved.channel is not None and request.ticket is not None:
        thread = await _ticket_thread(request.ticket, request.user)
        if thread is not None and thread.channel == resolved.channel:
            resolved.thread_ts = thread.ts
    return resolved


async def _send(
    slack: SlackClient,
    channel: str,
    thread_ts: str | None,
    text: str,
    timestamps: list[str],
) -> None:
    """Post ``text`` in parts and add the ``ts`` of each message to
    ``timestamps``, so that the caller has them after a failure too. A
    part over the Markdown limit goes as a file, with no ``ts``. With no
    ``thread_ts``, the later parts go in the thread of the first
    message.

    The client does not retry. A refusal of the first part posted
    nothing: a rate limit is a ``429``, another clear refusal is a
    :class:`_Refused`. Any other failure, and a send that takes more
    than :data:`_SEND_TIMEOUT`, is a ``502``: Slack may have posted.
    """
    try:
        async with asyncio.timeout(_SEND_TIMEOUT):
            for index, part in enumerate(render.split_markdown(text)):
                ts = await _send_part(
                    slack, channel, thread_ts, part, first=index == 0
                )
                if ts is not None:
                    timestamps.append(ts)
                    thread_ts = thread_ts or ts
    except TimeoutError:
        raise _unreachable() from None


async def _send_part(
    slack: SlackClient,
    channel: str,
    thread_ts: str | None,
    part: str,
    *,
    first: bool,
) -> str | None:
    """Post one part of a message and return its ``ts``; ``None`` for a
    file. See :func:`_send` for the errors."""
    try:
        if len(part) > render.MARKDOWN_LIMIT:
            await slack.files_upload_v2(
                channel=channel,
                thread_ts=thread_ts,
                content=part,
                filename='message.md',
                title='Message',
            )
            return None
        response = await slack.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            markdown_text=part,
            unfurl_links=False,
            unfurl_media=False,
        )
    except errors.SlackApiError as error:
        refusal = _refusal(error) if first else None
        if refusal == 'ratelimited':
            raise _ratelimited() from None
        if refusal is not None:
            raise _Refused(refusal) from None
        raise _unreachable() from None
    except _TRANSPORT_ERRORS:
        raise _unreachable() from None
    return str(response['ts'])


class _Refused(Exception):
    """Slack refused the first part. Nothing was posted."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


async def _permalink(slack: SlackClient, channel: str, ts: str) -> str | None:
    """Return the permalink of a message, or ``None``: the message is
    posted, so a failure here does not fail the post."""
    try:
        found = await asyncio.wait_for(
            slack.chat_getPermalink(channel=channel, message_ts=ts),
            _PERMALINK_TIMEOUT,
        )
    except _TRANSPORT_ERRORS:
        return None
    permalink: typing.Any = found.get('permalink')
    return str(permalink) if permalink else None


@router.post(slack_messages.POST_PATH)
async def post(request: slack_messages.PostRequest) -> slack_messages.Result:
    """Post a Markdown message. See :mod:`imbi.common.slack_messages`
    for the errors."""
    slack = _slack()
    channel = request.channel
    timestamps: list[str] = []
    try:
        await _send(
            slack, channel, request.thread_ts, request.text, timestamps
        )
    except _Refused as refused:
        return slack_messages.Result(channel=channel, error=refused.code)
    except fastapi.HTTPException:
        # Slack has the parts before the failure: keep their thread.
        if timestamps:
            await _keep_thread(request, request.thread_ts or timestamps[0])
        raise
    # A file-only reply refreshes the thread too.
    await _keep_thread(
        request, request.thread_ts or next(iter(timestamps), None)
    )
    if not timestamps:
        # The text was one block over the limit: Slack has it as a file.
        return slack_messages.Result(channel=channel)
    ts = timestamps[0]
    return slack_messages.Result(
        channel=channel,
        ts=ts,
        permalink=await _permalink(slack, channel, ts),
    )
