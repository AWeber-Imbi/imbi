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

#: The reaction on a reply that became a comment.
COMMENTED = 'white_check_mark'
#: Slack errors of a post in a stored thread that mean the thread is
#: gone, so the message starts a new one.
_GONE = frozenset(
    {'channel_not_found', 'is_archived', 'message_not_found', 'not_in_channel'}
)


async def post(slack: SlackClient, entry: Entry, org_slug: str) -> None:
    """Send the handoff of ``entry`` to its person, in the thread of the
    ticket. Nothing is sent to the person who made the change, or to a
    person with no Slack account or whose account is a bot."""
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
            await render.post_markdown(
                slack, channel, thread.ts, message(entry, org_slug)
            )
        except errors.SlackApiError as err:
            response: typing.Any = err.response
            if response.get('error') not in _GONE:
                raise
        else:
            return
    posted = await render.post_markdown(
        slack, channel, None, message(entry, org_slug, first=True)
    )
    if not posted:
        return
    try:
        await slack_threads.put(
            client,
            entry['ticket_id'],
            entry['short_id'],
            email,
            slack_threads.Thread(channel, posted[0]),
        )
    except Exception:
        LOGGER.exception('Could not keep the thread of %s', entry['short_id'])


def message(entry: Entry, org_slug: str, *, first: bool = False) -> str:
    """Return the Markdown of a handoff. The title and the note are
    text of a person or an agent, so they cannot notify a channel."""
    parts = [
        heading(entry['short_id'], entry['ticket_title'], org_slug),
        f'{_by(entry)} handed this ticket to you.',
    ]
    if entry.get('note'):
        note = '\n'.join(f'> {line}' for line in entry['note'].splitlines())
        parts.append(note)
    if first:
        parts.append('Reply in this thread to comment on the ticket.')
    return render.neutralize_broadcasts('\n\n'.join(parts))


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
        LOGGER.exception('Could not read the thread %s', thread_ts)
        return False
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
            await _react(slack, channel, str(event['ts']))
    return True


async def _comment(
    slack: SlackClient,
    event: Entry,
    found: slack_threads.TicketThread,
    text: str,
) -> str | None:
    """Write ``text`` as a comment of the person who wrote it; return
    what went wrong, or ``None``."""
    user = await identity.resolve(slack, str(event.get('user')))
    if user is None:
        return identity.NO_USER_MESSAGE
    path = f'/organizations/{user.org_slug}/tickets/{found.short_id}/reply'
    try:
        async with identity.api_client(user) as client:
            response = await client.post(path, json={'body': text})
    except httpx.HTTPError:
        LOGGER.exception('Could not comment on %s', found.short_id)
        return 'Imbi is not available. Try again.'
    if response.is_success:
        return None
    if response.status_code == 403:
        return (
            'You need the ticket:manage permission to comment on '
            f'{found.short_id}.'
        )
    if response.status_code in (404, 409):
        return f'{found.short_id} is closed or gone. Comment in Imbi.'
    LOGGER.warning(
        'Comment on %s failed: %s %s',
        found.short_id,
        response.status_code,
        response.text,
    )
    return 'Imbi did not take the comment. Try again.'


async def _react(slack: SlackClient, channel: str, ts: str) -> None:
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
    except errors.SlackApiError as err:
        response: typing.Any = err.response
        if response.get('error') == 'users_not_found':
            return None
        raise
    user: typing.Any = found['user']
    if user.get('is_bot') or user.get('deleted'):
        return None
    opened = await slack.conversations_open(users=user['id'])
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
