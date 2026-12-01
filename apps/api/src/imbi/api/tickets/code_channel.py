"""Send the conversation of a ticket to its Slack code channel.

A ticket with ``slack_channel_id`` has a Slack code channel (one Slack
agent session). After each commit, :func:`publish` adds the events of
the commit that the channel uses to
:data:`imbi.common.valkey.TICKET_CONVERSATIONS_STREAM`. The slackbot
posts the turns and changes, and sets the session status and the
context bar of the channel. The slackbot skips the turns that it wrote
itself.

:func:`start` asks the slackbot, on
:data:`imbi.common.valkey.TICKET_REQUESTS_STREAM`, to make the code
channel of a ticket, for the "Start in Slack" action of the UI.

Best effort: when Valkey is not set up or the add fails, the ticket is
still correct in the UI.
"""

import logging
import time
import typing

import orjson

from imbi.api.tickets import announce
from imbi.common import slack_threads, valkey

LOGGER = logging.getLogger(__name__)

type Row = dict[str, typing.Any]

#: The event types that the code channel shows or that change its
#: session status.
EVENTS = frozenset(
    {
        'turn',
        'tool.called',
        'session.opened',
        'session.closed',
        'request.opened',
        'request.resolved',
        'request.withdrawn',
        'state.changed',
        'handed_off',
        'owner.changed',
        'assignee.changed',
        'reopened',
        'link.added',
        'link.removed',
        'slack_channel.connected',
        'slack_channel.disconnected',
    }
)

#: The ticket columns that the slackbot shows in the context bar.
TICKET_FIELDS = (
    'title',
    'status',
    'priority',
    'assignee_kind',
    'assignee',
    'agent_id',
    'owner',
)

#: Seconds between two entries of one ticket that have only
#: ``tool.called`` events. A tool call only keeps the session status at
#: ``processing``, and Slack resets that status after one hour.
TOOL_CALL_INTERVAL = 300

# ponytail: per process, so each API pod sends at most one tool call
# entry per ticket per interval; a shared Valkey key if that is too many.
_tool_calls: dict[str, float] = {}


def _event(event: Row) -> Row:
    """Return the part of ``event`` that the slackbot uses."""
    payload: Row = event['payload'] or {}
    if event['type'] == 'turn':
        payload = {
            k: payload[k] for k in ('body', 'slack_channel_id') if k in payload
        }
    elif event['type'] == 'tool.called':
        payload = {}
    return {
        'seq': event['seq'],
        'type': event['type'],
        'actor_kind': event['actor_kind'],
        'actor_id': event['actor_id'],
        'channel': event['channel'],
        'at': event['at'],
        'payload': payload,
    }


def _shown(ticket: Row, events: list[Row]) -> list[Row]:
    """Return the events of ``events`` that the code channel gets. Tool
    calls only go alone, as one event, at most each
    :data:`TOOL_CALL_INTERVAL`."""
    shown = [e for e in events if e['type'] in EVENTS]
    other = [e for e in shown if e['type'] != 'tool.called']
    if other or not shown:
        return other
    now = time.monotonic()
    key = str(ticket['id'])
    if now - _tool_calls.get(key, -TOOL_CALL_INTERVAL) < TOOL_CALL_INTERVAL:
        return []
    _tool_calls[key] = now
    return shown[-1:]


async def publish(ticket: Row, events: list[Row]) -> None:
    """Add the events of ``ticket`` that its code channel gets to the
    stream. Nothing happens for a ticket without a code channel."""
    try:
        await _drop(valkey.get_client(), ticket, events)
    except RuntimeError:
        return  # Valkey is not set up
    except Exception:
        LOGGER.exception(
            'Could not drop the code channel of %s', ticket['short_id']
        )
    if not ticket.get('slack_channel_id'):
        return
    shown = _shown(ticket, events)
    if not shown:
        return
    try:
        await valkey.get_client().xadd(
            valkey.TICKET_CONVERSATIONS_STREAM,
            {
                'entry': orjson.dumps(
                    {
                        'channel_id': ticket['slack_channel_id'],
                        'organization_id': ticket['organization_id'],
                        'short_id': ticket['short_id'],
                        'ticket': {k: ticket.get(k) for k in TICKET_FIELDS},
                        'events': [_event(e) for e in shown],
                    }
                )
            },
            maxlen=valkey.TICKET_CONVERSATIONS_MAXLEN,
            approximate=True,
        )
    except RuntimeError:
        return  # Valkey is not set up
    except Exception:
        LOGGER.exception(
            'Could not send the events of %s to its code channel',
            ticket['short_id'],
        )


async def connect(ticket: Row) -> None:
    """Keep the ticket of its code channel in Valkey, so that a message
    in the channel is a reply to the ticket. The connect request calls
    it each time, so a repeat repairs a lost key.

    Raises:
        RuntimeError: Valkey is not set up.

    """
    await slack_threads.put_channel(
        valkey.get_client(),
        ticket['slack_channel_id'],
        slack_threads.TicketChannel(
            ticket_id=str(ticket['id']),
            short_id=ticket['short_id'],
            org_id=ticket['organization_id'],
        ),
    )


async def _drop(client: typing.Any, ticket: Row, events: list[Row]) -> None:
    """Drop the ticket of the channel when the ticket closes or the
    channel is disconnected."""
    for event in events:
        if event['type'] == 'slack_channel.disconnected':
            await slack_threads.drop_channel(
                client, event['payload']['channel_id']
            )
        elif (
            event['type'] == 'state.changed'
            and event['payload'].get('to') == 'closed'
            and ticket.get('slack_channel_id')
        ):
            await slack_threads.drop_channel(
                client, ticket['slack_channel_id']
            )


async def start(org_slug: str, short_id: str, email: str) -> bool:
    """Ask the slackbot of the workspace of ``org_slug`` to make the code
    channel of a ticket for the person ``email``. Return ``False`` when
    the entry was not added."""
    try:
        client = valkey.get_client()
    except RuntimeError:
        return False
    return await announce.publish(
        client,
        {
            'code_channel': True,
            'org_slug': org_slug,
            'short_id': short_id,
            'email': email,
        },
    )
