"""Slack code channels of tickets (Slack Code).

A ticket can have one Slack code channel: a private channel that is one
Slack agent session. :func:`create` makes the channel, invites the
person who asked for it, and connects it to the ticket through imbi-api
as that person.

imbi-api adds the events of a ticket with a code channel to
:data:`imbi.common.valkey.TICKET_CONVERSATIONS_STREAM`. :func:`consume`
reads the stream, posts the turns and the changes to the channel, and
sets the session status: ``processing`` while the agent works,
``suspended`` while it waits on a person, ``active`` between turns, and
``closed`` when the ticket closes. A closed ticket archives its channel.

A message in the channel is a reply to the ticket (:func:`reply`), and
the Stop button of the session pauses it (:func:`stopped`), each as the
Slack user who did it.
"""

from __future__ import annotations

import functools
import logging
import re
import typing
from collections import abc

import httpx
from slack_sdk import errors
from slackwright import render

from imbi.common import slack_threads, valkey
from imbi.slackbot import handoffs, identity, links, streams

SlackClient = typing.Any
type Entry = dict[str, typing.Any]

LOGGER = logging.getLogger(__name__)

GROUP = 'imbi-slackbot-code-channels'
#: A connect that imbi-api refused for sure: nothing was connected.
#: ``None`` is an invite that failed before the connect.
_REFUSED = frozenset({None, 403, 404, 409, 422})
#: The longest channel name that Slack takes.
_NAME_LENGTH = 80
_NOT_NAME = re.compile(r'[^a-z0-9]+')
#: The channels that are (``True``) or are not Slack code channels. A
#: channel never changes kind.
_kinds: dict[str, bool] = {}

#: The session status after each event type; the last one of an entry
#: counts.
_STATUS: dict[str, str] = {
    'session.opened': 'processing',
    'tool.called': 'processing',
    'request.opened': 'suspended',
    'request.resolved': 'active',
    'request.withdrawn': 'active',
    'session.closed': 'active',
}
#: The events that change what the context bar shows.
_CONTEXT_EVENTS = frozenset(
    {
        'slack_channel.connected',
        'state.changed',
        'handed_off',
        'assignee.changed',
        'owner.changed',
    }
)
_PULL_REQUEST = re.compile(r'^https://github\.com/[^/]+/[^/]+/pull/\d+')
#: The changes that the channel shows as ``label: from → to``.
_CHANGES = {
    'state.changed': 'Status',
    'owner.changed': 'Owner',
    'assignee.changed': 'Assignee',
}


class CreateError(Exception):
    """The code channel was not made. The message tells the person why.
    ``status`` is the HTTP status of an imbi-api refusal; ``None`` when
    imbi-api was not called or did not answer."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def channel_name(short_id: str, title: str) -> str:
    """``t-1234-fix-the-login``: the short id and the title, as Slack
    takes a channel name."""
    name = _NOT_NAME.sub('-', f'{short_id} {title}'.lower()).strip('-')
    return name[:_NAME_LENGTH].rstrip('-')


async def create(
    slack: SlackClient,
    user: identity.ImbiUser,
    slack_user_id: str,
    short_id: str,
    *,
    origin: tuple[str, str] | None = None,
) -> str:
    """Make the code channel of ticket ``short_id`` for ``user``, invite
    ``slack_user_id``, and connect it to the ticket. Return the channel
    id. A ticket that has a channel returns it. ``origin`` is the channel
    and the ``ts`` of the Slack message that asked for it.

    Raises:
        CreateError: The channel was not made or not connected.

    """
    path = f'/organizations/{user.org_slug}/tickets/{short_id}'
    async with identity.api_client(user) as client:
        # Check first, so that a person who cannot change the ticket is
        # not invited, and no channel is made that cannot be connected.
        if not user.is_admin and not identity.has_permission(
            await _api(client.get('/users/me'), short_id),
            user.org_slug,
            'ticket:manage',
        ):
            raise CreateError(
                f'You need the ticket:manage permission for {short_id}.'
            )
        ticket = await _api(client.get(path), short_id)
        if ticket.get('slack_channel_id'):
            channel = str(ticket['slack_channel_id'])
            await _invite(slack, channel, slack_user_id)
            return channel
        body: Entry = {
            'name': channel_name(ticket['short_id'], ticket['title']),
            'session_id': f'{user.org_id}:{ticket["short_id"]}',
            'is_private': True,
        }
        if origin:
            body['origin_channel_id'], body['origin_message_ts'] = origin
        try:
            made = await slack.api_call(
                'agents.conversations.create', json=body
            )
        except errors.SlackApiError as err:
            LOGGER.warning(
                'Could not make the channel of %s: %s', short_id, err
            )
            raise CreateError(
                f'Slack did not make the channel: {_error(err)}'
            ) from err
        channel = str(made['channel_id'])
        try:
            await _invite(slack, channel, slack_user_id)
            await _api(
                client.put(
                    f'{path}/slack-channel', json={'channel_id': channel}
                ),
                short_id,
            )
        except CreateError as err:
            # Do not leave a channel that no ticket uses. On a 5xx or no
            # answer the ticket can have the channel already: keep it.
            if err.status in _REFUSED:
                await _optional(
                    slack,
                    'agents.conversations.archive',
                    {'channel_id': channel},
                )
            raise
    return channel


#: The assistant tool that makes the code channel of a ticket.
TOOL_NAME = 'create_code_channel'
TOOL: Entry = {
    'name': TOOL_NAME,
    'description': (
        'Create the Slack code channel of an Imbi ticket: a private Slack '
        'channel where the conversation of the ticket is posted and where '
        'a message is a reply to the ticket. Use it only when the person '
        'asks for a code channel, after the ticket exists (create the '
        'ticket first). Invites the person who asked. A ticket that has '
        'a code channel returns it.'
    ),
    'input_schema': {
        'type': 'object',
        'properties': {
            'short_id': {
                'type': 'string',
                'description': 'The short id of the ticket, e.g. T-123.',
            }
        },
        'required': ['short_id'],
    },
}


async def run_tool(
    slack: SlackClient,
    user: identity.ImbiUser,
    slack_user_id: str,
    origin: tuple[str, str],
    tool_input: Entry,
) -> tuple[str, bool]:
    """Run :data:`TOOL` for ``user``; return the result text and whether
    it is an error."""
    short_id = str(tool_input.get('short_id') or '').upper()
    try:
        channel = await create(
            slack, user, slack_user_id, short_id, origin=origin
        )
    except CreateError as err:
        return str(err), True
    return f'The code channel of {short_id} is <#{channel}>.', False


async def start(slack: SlackClient, entry: Entry) -> None:
    """Make the code channel that a person asked for in the UI. A
    failure goes to that person as a direct message."""
    try:
        found = await slack.users_lookupByEmail(email=entry['email'])
    except errors.SlackApiError:
        LOGGER.info('No Slack user for %s', entry['email'])
        return
    slack_user_id = str(found['user']['id'])
    user = await identity.resolve(slack, slack_user_id)
    short_id = entry['short_id']
    if user is None:
        text = identity.NO_USER_MESSAGE
    else:
        try:
            channel = await create(slack, user, slack_user_id, short_id)
        except CreateError as err:
            text = f'Could not make the code channel of {short_id}: {err}'
        else:
            text = f'The code channel of {short_id} is <#{channel}>.'
    await slack.chat_postMessage(channel=slack_user_id, text=text)


async def _api(request: abc.Awaitable[httpx.Response], short_id: str) -> Entry:
    try:
        response = await request
    except httpx.HTTPError as err:
        raise CreateError(handoffs.UNAVAILABLE) from err
    status = response.status_code
    if status == 403:
        raise CreateError(f'You cannot change {short_id}.', status)
    if status == 404:
        raise CreateError(f'There is no ticket {short_id}.', status)
    if not response.is_success:
        detail: typing.Any = identity.response_detail(response)
        if isinstance(detail, dict):
            detail = typing.cast(Entry, detail).get('message')
        raise CreateError(str(detail or f'Imbi refused: {status}'), status)
    return typing.cast(Entry, response.json())


async def _invite(
    slack: SlackClient, channel: str, slack_user_id: str
) -> None:
    try:
        await slack.conversations_invite(channel=channel, users=slack_user_id)
    except errors.SlackApiError as err:
        if _error(err) != 'already_in_channel':
            raise CreateError(
                f'Could not invite you to the channel: {_error(err)}'
            ) from err


def _error(err: errors.SlackApiError) -> str:
    response: typing.Any = err.response
    return str(response.get('error') or err)


async def consume(slack: SlackClient) -> None:
    """Post the entries of the stream until the task is cancelled."""
    stream = valkey.TICKET_CONVERSATIONS_STREAM
    await streams.consume(
        stream,
        f'{GROUP}:{identity.team_id()}',
        'entry',
        functools.partial(post, slack),
        lambda client, group: streams.create_group(client, stream, group),
    )


async def post(slack: SlackClient, entry: Entry) -> None:
    """Post the events of one entry to its channel and set the session
    status. The bot of the other workspace posts an entry of another
    organization."""
    if entry['organization_id'] != await identity.workspace_org_id():
        return
    channel = entry['channel_id']
    status: str | None = None
    posted = False
    # ponytail: entries post one by one, so a slow channel delays the
    # others; post each channel in its own task if that matters.
    try:
        if not await is_code_channel(slack, channel):
            LOGGER.warning(
                'Not posting %s to %s: not a code channel',
                entry['short_id'],
                channel,
            )
            return
        events: list[Entry] = entry['events']
        for event in events:
            text = await _text(entry, event)
            if text:
                # A long text posts as several messages; after a failed
                # later part a retry would repeat the first ones.
                posted = posted or len(render.split_markdown(text)) > 1
                await render.post_markdown(slack, channel, None, text)
                posted = True
            status = _STATUS.get(event['type']) or status
            if event['type'] == 'link.added':
                await _pr_view(slack, channel, event['payload'])
            if (
                event['type'] == 'state.changed'
                and event['payload'].get('to') == 'closed'
            ):
                await _close(slack, channel)
                return
        if status:
            await _set_status(slack, channel, status)
        if any(e['type'] in _CONTEXT_EVENTS for e in events):
            await _context_bar(slack, entry)
    except (errors.SlackApiError, OSError, TimeoutError) as err:
        if isinstance(err, errors.SlackApiError) and handoffs.gone(err):
            forget(channel)
            LOGGER.info('The code channel of %s is gone', entry['short_id'])
            return
        # A retry after a post would post it again.
        if not posted and handoffs.passing(err):
            raise streams.Retry(f'{entry["short_id"]}: {err}') from err
        raise


async def _set_status(slack: SlackClient, channel: str, status: str) -> None:
    await slack.api_call(
        'agents.sessions.setStatus',
        json={'channel_id': channel, 'status': status},
    )


async def _context_bar(slack: SlackClient, entry: Entry) -> None:
    """Show the ticket link, status, assignee and owner above the
    composer of the channel. An agent ticket shows the name of its
    agent as the assignee."""
    ticket: Entry = entry['ticket']
    org = await identity.workspace_org_slug() or ''
    url = links.ticket_url(org, entry['short_id'])
    assignee = (
        ticket.get('assignee')
        if ticket.get('assignee_kind') == 'person'
        else ticket.get('agent_name') or 'Agent'
    )
    items: list[Entry] = [
        {'key': 'ticket', 'label': entry['short_id'], 'icon': 'link'}
        | ({'url': url} if url else {}),
        {'key': 'status', 'label': f'Status: {ticket.get("status")}'},
        {'key': 'assignee', 'label': f'Assignee: {assignee}'},
        {'key': 'owner', 'label': f'Owner: {ticket.get("owner")}'},
    ]
    await _optional(
        slack,
        'agents.conversations.setProperties',
        {
            'channel_id': entry['channel_id'],
            'code_channel': {'context_bar_items': items},
        },
    )


async def _pr_view(slack: SlackClient, channel: str, link: Entry) -> None:
    """Add a GitHub pull request link of the ticket as a view tab."""
    url = str(link.get('url') or '')
    if _PULL_REQUEST.match(url):
        await _optional(
            slack,
            'agents.conversations.setView',
            {
                'channel_id': channel,
                'type': 'pull_request',
                'view_key': url,
                'pr_url': url,
            },
        )


async def _optional(slack: SlackClient, method: str, body: Entry) -> None:
    """Call ``method``; a refusal is logged, so that the conversation
    still posts."""
    try:
        await slack.api_call(method, json=body)
    except errors.SlackApiError as err:
        LOGGER.warning(
            '%s refused for %s: %s', method, body['channel_id'], err
        )


async def _close(slack: SlackClient, channel: str) -> None:
    await _optional(
        slack,
        'agents.sessions.setStatus',
        {'channel_id': channel, 'status': 'closed'},
    )
    try:
        await slack.api_call(
            'agents.conversations.archive', json={'channel_id': channel}
        )
    except errors.SlackApiError as err:
        if _error(err) != 'already_archived':
            raise


async def _text(entry: Entry, event: Entry) -> str | None:
    """The Markdown that the channel shows for ``event``, or ``None``."""
    kind: str = event['type']
    p: Entry = event['payload']
    if kind == 'turn':
        return _turn(entry['channel_id'], event)
    if kind == 'slack_channel.connected':
        org = await identity.workspace_org_slug() or ''
        return handoffs.heading(
            entry['short_id'], entry['ticket']['title'], org
        )
    if kind in _CHANGES:
        return f'_{_CHANGES[kind]}: {p.get("from")} → {p.get("to")}_'
    if kind == 'handed_off':
        to: Entry = p.get('to') or {}
        who = to.get('assignee') if to.get('kind') == 'person' else 'an agent'
        note = f': {p["note"]}' if p.get('note') else ''
        return f'_Handed off to {who}_{note}'
    if kind in ('link.added', 'link.removed'):
        return f'_Link {kind.split(".")[1]}: {p.get("url")}_'
    return '_Reopened_' if kind == 'reopened' else None


def _turn(channel: str, event: Entry) -> str | None:
    """A turn; ``None`` for a reply that was written in the channel."""
    if event['payload'].get('slack_channel_id') == channel:
        return None
    body = str(event['payload'].get('body') or '').strip()
    if not body or event['actor_kind'] != 'human':
        return body or None
    return f'**{event["actor_id"]}**: {body}'


def forget(channel: str) -> None:
    """Drop what :func:`is_code_channel` keeps of a channel that is
    gone, so that it is not used again."""
    _kinds[channel] = False


async def is_code_channel(slack: SlackClient, channel: str) -> bool:
    """Whether ``channel`` is a Slack code channel (an agent session
    channel). A person can connect any channel id to a ticket, so the
    bot posts to and takes replies from code channels only."""
    if channel not in _kinds:
        info = await slack.conversations_info(channel=channel)
        properties: Entry = info['channel'].get('properties') or {}
        record: Entry = properties.get('record_channel') or {}
        _kinds[channel] = record.get('record_type') == 'agent_channel'
    return _kinds[channel]


async def ticket_of(channel: str) -> slack_threads.TicketChannel | None:
    """Return the ticket of the code channel ``channel``; ``None`` for
    another channel."""
    # ponytail: one Valkey GET for each channel message; cache in the
    # process if that is too many.
    return await slack_threads.find_channel(valkey.get_client(), channel)


async def reply(slack: SlackClient, event: Entry) -> bool:
    """Write the message ``event`` as a reply to the ticket of its code
    channel, as its Slack user. Return ``False`` when the channel is not
    a code channel."""
    body = {
        'body': event.get('text') or '',
        'slack_channel_id': event['channel'],
    }
    return await _act(slack, event, 'reply', body)


async def stopped(slack: SlackClient, event: Entry) -> None:
    """Pause the ticket whose session the Slack user stopped."""
    await _act(slack, event, 'pause', None)


async def _act(
    slack: SlackClient, event: Entry, action: str, body: Entry | None
) -> bool:
    """Do ``action`` on the ticket of the code channel of ``event`` as
    its Slack user. A reply gets a check mark; a refusal goes to the user
    as a message that only they see. Return ``False`` when the channel is
    not a code channel."""
    ticket = await ticket_of(event['channel'])
    if ticket is None:
        return False
    try:
        if not await is_code_channel(slack, event['channel']):
            return False
    except errors.SlackApiError as err:
        if handoffs.gone(err):
            forget(event['channel'])
        else:
            LOGGER.warning('Could not read %s: %s', event['channel'], err)
        return False
    error = await handoffs.act(
        slack, event['user'], ticket.org_id, ticket.short_id, action, body
    )
    if error:
        if 'not the code channel' in error:
            # The route outlived a disconnect: drop it.
            # ponytail: matches the API's text; a code if it changes.
            await slack_threads.drop_channel(
                valkey.get_client(), event['channel'], ticket.ticket_id
            )
        await slack.chat_postEphemeral(
            channel=event['channel'], user=event['user'], text=error
        )
    elif event.get('ts'):
        await handoffs.react(slack, event['channel'], event['ts'])
    return True
