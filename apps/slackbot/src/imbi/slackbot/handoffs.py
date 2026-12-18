"""Tell a person in Slack that a ticket was handed to them.

imbi-api adds a handoff entry (``handoff`` set) to
:data:`imbi.common.valkey.TICKET_REQUESTS_STREAM` two minutes after the
assignee of a ticket changes to a person (``imbi.api.tickets.handoffs``)
and :mod:`imbi.slackbot.ticket_requests` passes it to :func:`post`.

Each person has one direct message thread for each ticket
(:mod:`imbi.common.slack_threads`). The first handoff starts it; a
later handoff of the same ticket to the same person is a reply in it.
:func:`reply` makes a message in the thread a comment on the ticket,
as the person who wrote it, with the ``slack`` channel.
"""

from __future__ import annotations

import collections.abc
import logging
import typing

import httpx
from slack_sdk import errors
from slackwright import render

from imbi.common import slack_threads, valkey
from imbi.slackbot import identity, links

SlackClient = typing.Any
type Entry = dict[str, typing.Any]

LOGGER = logging.getLogger(__name__)

UNAVAILABLE = 'Imbi is not available. Try again.'
#: The reaction on a reply that became a comment.
COMMENTED = 'white_check_mark'
#: Slack errors of a post in a stored thread that mean the thread is
#: gone, so the message starts a new one.
_GONE = frozenset(
    {'channel_not_found', 'is_archived', 'message_not_found', 'not_in_channel'}
)

_HTTP_TOO_MANY_REQUESTS = 429
_HTTP_SERVER_ERROR = 500


class NotSent(Exception):
    """Slack sent nothing for a reason that can pass: a rate limit, or
    a failed lookup of the person. The entry is tried again."""


class _ThreadGone(Exception):
    """Slack refused the first part in a stored thread because the
    thread is gone. Nothing is sent, so the handoff starts a new one."""


def _rate_limited(err: errors.SlackApiError) -> bool:
    response: typing.Any = err.response
    return (
        getattr(response, 'status_code', None) == _HTTP_TOO_MANY_REQUESTS
        or response.get('error') == 'ratelimited'
    )


def passing(err: BaseException) -> bool:
    """Whether ``err`` is a failure that can pass: a rate limit, a
    Slack server error, or a network error. Then a request that sent
    nothing can be tried again."""
    if isinstance(err, (OSError, TimeoutError)):
        return True
    if not isinstance(err, errors.SlackApiError):
        return False
    response: typing.Any = typing.cast(typing.Any, err).response
    return _rate_limited(err) or getattr(response, 'status_code', 200) >= (
        _HTTP_SERVER_ERROR
    )


def gone(err: errors.SlackApiError) -> bool:
    response: typing.Any = err.response
    return response.get('error') in _GONE


async def post(slack: SlackClient, entry: Entry, org_slug: str) -> None:
    """Send the handoff of ``entry`` to its person, in the thread of the
    ticket. Nothing is sent to the person who made the change, or to a
    person with no Slack account or whose account is a bot.

    Raises:
        NotSent: Slack sent nothing and the entry can be tried again.
            Another failure of a post is raised as it is, and the entry
            is not tried again: Slack can have sent the message, and a
            second one would repeat it.

    """
    email: str = entry['recipient']
    if (entry.get('by') or '').lower() == email.lower():
        return
    channel = await _direct_channel(slack, email)
    if channel is None:
        LOGGER.info('No Slack user for %s of %s', email, entry['short_id'])
        return
    client: typing.Any = valkey.get_client()
    thread = await _thread(client, entry, email)
    if thread is not None and thread.channel == channel:
        try:
            await _post(slack, channel, thread.ts, message(entry, org_slug))
        except _ThreadGone:
            pass
        else:
            # Keep the thread in use for another TTL.
            await _keep(client, entry, email, thread)
            return

    async def keep_root(ts: str) -> None:
        await _keep(client, entry, email, slack_threads.Thread(channel, ts))

    await _post(
        slack,
        channel,
        None,
        message(entry, org_slug, first=True),
        on_root=keep_root,
    )


async def _post(
    slack: SlackClient,
    channel: str,
    thread_ts: str | None,
    text: str,
    *,
    on_root: collections.abc.Callable[[str], collections.abc.Awaitable[None]]
    | None = None,
) -> list[str]:
    """Post ``text`` in parts, as :func:`render.post_markdown` does, and
    return the ``ts`` of each message.

    With no ``thread_ts``, the first message starts a thread and the
    later parts go in it, so a reply to any of them is a reply in the
    thread of the ticket. ``on_root`` gets the ``ts`` of that first
    message before the later parts are sent, so the thread is kept even
    when a later part fails.

    The client retries a request that Slack rejects with HTTP 429. A
    rate limit that is left on the first part sent nothing, so it is
    :class:`NotSent`. A refusal of the first part in a ``thread_ts``
    that is gone is :class:`_ThreadGone`. On a later part both are
    raised as they are: the earlier parts are sent, and sending the
    handoff again would repeat them.
    """
    timestamps: list[str] = []
    for index, part in enumerate(render.split_markdown(text)):
        try:
            if len(part) > render.MARKDOWN_LIMIT:
                await slack.files_upload_v2(
                    channel=channel,
                    thread_ts=thread_ts,
                    content=part,
                    filename='response.md',
                    title='Response',
                )
                continue
            response = await slack.chat_postMessage(
                channel=channel, thread_ts=thread_ts, markdown_text=part
            )
        except errors.SlackApiError as err:
            if index == 0 and _rate_limited(err):
                raise NotSent(str(err)) from err
            if index == 0 and thread_ts is not None and gone(err):
                raise _ThreadGone(str(err)) from err
            raise
        timestamps.append(response['ts'])
        if thread_ts is None:
            thread_ts = str(response['ts'])
            if on_root is not None:
                await on_root(thread_ts)
    return timestamps


async def _keep(
    client: typing.Any,
    entry: Entry,
    email: str,
    thread: slack_threads.Thread,
) -> None:
    try:
        await slack_threads.put(
            client,
            slack_threads.TicketThread(
                ticket_id=entry['ticket_id'],
                short_id=entry['short_id'],
                email=email,
                org_id=entry['org_id'],
            ),
            thread,
        )
    except Exception:
        LOGGER.exception('Could not keep the thread of %s', entry['short_id'])


def message(entry: Entry, org_slug: str, *, first: bool = False) -> str:
    """Return the Markdown of a handoff. The title and the note are
    text of a person or an agent, so they cannot notify a channel."""
    parts = [
        heading(entry['short_id'], entry['ticket_title'], org_slug),
        _what(entry),
    ]
    if entry.get('note'):
        note = '\n'.join(f'> {line}' for line in entry['note'].splitlines())
        parts.append(note)
    if first:
        parts.append('Reply in this thread to comment on the ticket.')
    return render.neutralize_broadcasts('\n\n'.join(parts))


def _what(entry: Entry) -> str:
    """Return what happened to the ticket."""
    if entry.get('nudge'):
        return f'{_by(entry)} asks how this ticket is going.'
    if entry['recipient'] is not None:
        return f'{_by(entry)} handed this ticket to you.'
    if entry.get('review'):
        what = 'The agent stopped work on this ticket. It needs a review.'
    else:
        what = f'{_by(entry)} handed this ticket to the team.'
    return f'{what} Nobody has it: open the ticket to take it.'


async def reply(slack: SlackClient, event: Entry) -> bool:
    """Make a reply in the thread of a ticket a comment on the ticket.

    Return ``False`` when the message is not a reply in a ticket
    thread, so that the assistant answers it.
    """
    channel = event.get('channel')
    thread_ts = event.get('thread_ts')
    if not channel or not thread_ts or thread_ts == event.get('ts'):
        return False
    try:
        found = await slack_threads.find(
            valkey.get_client(), channel, thread_ts
        )
    except Exception:
        # The thread can be of a ticket: do not answer the reply as a
        # question to the assistant.
        LOGGER.exception('Could not read the thread %s', thread_ts)
        await slack.chat_postMessage(
            channel=channel, thread_ts=thread_ts, text=UNAVAILABLE
        )
        return True
    if found is None:
        return False
    text = (event.get('text') or '').strip()
    if text:
        error = await _comment(slack, event, found, text)
        if error:
            await slack.chat_postMessage(
                channel=channel, thread_ts=thread_ts, text=error
            )
        else:
            await react(slack, channel, str(event['ts']))
    return True


async def _comment(
    slack: SlackClient,
    event: Entry,
    found: slack_threads.TicketThread,
    text: str,
) -> str | None:
    """Write ``text`` as a comment of the person who wrote it; return
    what went wrong, or ``None``."""
    return await act(
        slack,
        str(event.get('user')),
        found.org_id,
        found.short_id,
        'reply',
        {'body': text},
    )


async def act(
    slack: SlackClient,
    slack_user_id: str,
    org_id: str,
    short_id: str,
    action: str,
    body: Entry | None,
) -> str | None:
    """POST ``action`` of a ticket (``reply``, ``pause``) through
    imbi-api as the Imbi user of the Slack user; return what went wrong,
    or ``None``."""
    user = await identity.resolve(slack, slack_user_id)
    if user is None:
        return identity.NO_USER_MESSAGE
    if user.org_id != org_id:
        # The workspace now belongs to another organization than the
        # ticket: a short id there names another ticket.
        return (
            f'{short_id} is not in the organization of this Slack '
            'workspace. Use Imbi.'
        )
    path = f'/organizations/{user.org_slug}/tickets/{short_id}/{action}'
    try:
        async with identity.api_client(user) as client:
            response = await client.post(path, json=body)
    except httpx.HTTPError:
        LOGGER.exception('Could not %s %s', action, short_id)
        return UNAVAILABLE
    return (
        None if response.is_success else _refusal(response, action, short_id)
    )


def _refusal(response: httpx.Response, action: str, short_id: str) -> str:
    """What to tell the person whose ``action`` imbi-api refused."""
    if response.status_code == 403:
        return f'You need the ticket:manage permission for {short_id}.'
    if response.status_code in (404, 409):
        # The reason of a refusal: closed, a cancel that is not done
        # yet, or a person ticket.
        detail: typing.Any = identity.response_detail(response)
        if isinstance(detail, dict):
            detail = typing.cast('Entry', detail).get('message')
        return f'{detail or f"{short_id} is closed or gone"}. Use Imbi.'
    LOGGER.warning(
        '%s of %s failed: %s %s',
        action,
        short_id,
        response.status_code,
        response.text,
    )
    return 'Imbi did not take it. Try again.'


async def react(slack: SlackClient, channel: str, ts: str) -> None:
    try:
        await slack.reactions_add(
            channel=channel, timestamp=ts, name=COMMENTED
        )
    except errors.SlackApiError:
        LOGGER.debug('Could not add the comment reaction', exc_info=True)


async def _direct_channel(slack: SlackClient, email: str) -> str | None:
    """Return the direct message channel with the Slack user of
    ``email``; ``None`` when there is none or the user is a bot."""
    try:
        found = await slack.users_lookupByEmail(email=email)
        user: typing.Any = found['user']
        if user.get('is_bot') or user.get('deleted'):
            return None
        opened = await slack.conversations_open(users=user['id'])
    except errors.SlackApiError as err:
        response: typing.Any = err.response
        if response.get('error') == 'users_not_found':
            return None
        if _rate_limited(err) or getattr(response, 'status_code', 200) >= (
            _HTTP_SERVER_ERROR
        ):
            raise NotSent(str(err)) from err
        raise
    except (OSError, TimeoutError) as err:
        # Nothing is sent before the post.
        raise NotSent(str(err)) from err
    return str(opened['channel']['id'])


async def _thread(
    client: typing.Any, entry: Entry, email: str
) -> slack_threads.Thread | None:
    try:
        return await slack_threads.get(client, entry['ticket_id'], email)
    except Exception:
        LOGGER.exception('Could not read the thread of %s', entry['short_id'])
        return None


def heading(short_id: str, title: str, org_slug: str) -> str:
    """Return a Markdown line that names and links a ticket, for the
    request and handoff messages."""
    ticket = short_id
    url = links.ticket_url(org_slug, ticket)
    if url:
        ticket = f'[{ticket}]({url})'
    # The title is text of a person or an agent, so it must not notify
    # the channel.
    return f'**{ticket}** · {render.neutralize_broadcasts(title)}'


def _by(entry: Entry) -> str:
    """Return who handed the ticket over."""
    match entry.get('by_kind'):
        case 'human':
            return str(entry.get('by') or 'Someone')
        case 'agent' | 'subagent':
            return 'The agent'
        case _:
            return 'Imbi'
