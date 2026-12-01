"""The Slack direct message thread of each person on a ticket.

The slackbot starts the thread with the handoff message of a ticket,
and the workflow ``slack`` step with a ``user`` and a ``ticket`` posts
in it. A reply in the thread becomes a comment on the ticket.

The threads are kept in Valkey, which both imbi-api and the slackbot
use, and not on the ticket row: the slackbot has no write path to the
ticket store. Two keys hold each thread:

- ``imbi:ticket-threads:<ticket id>:<email>`` is the thread of a person
  on a ticket, so a second message to the person goes in the same
  thread.
- ``imbi:ticket-threads:dm:<channel>:<ts>`` names the ticket and the
  person of a thread, so the slackbot finds the ticket of a reply.

Both keys of a thread are written together and expire together,
:data:`TTL` after the last message that imbi-api or the slackbot posted
in it, so a thread that :func:`get` returns is one that :func:`find`
knows. A lost key starts a new thread at the
next message, and a reply in a thread with no key goes to the assistant
as any other direct message.
"""

import dataclasses
import typing

import orjson

PREFIX = 'imbi:ticket-threads'
#: Seconds that a thread is kept after its last message.
TTL = 180 * 86400


@dataclasses.dataclass(frozen=True)
class Thread:
    """The direct message channel and the first message of a thread."""

    channel: str
    ts: str


@dataclasses.dataclass(frozen=True)
class TicketThread:
    """The ticket, its organization, and the person of a thread."""

    ticket_id: str
    short_id: str
    email: str
    #: The organization of the ticket. A reply is a comment only when
    #: the workspace of the bot belongs to it.
    org_id: str


def _ticket_key(ticket_id: str, email: str) -> str:
    return f'{PREFIX}:{ticket_id}:{email.lower()}'


def _thread_key(channel: str, ts: str) -> str:
    return f'{PREFIX}:dm:{channel}:{ts}'


async def get(client: typing.Any, ticket_id: str, email: str) -> Thread | None:
    """Return the thread of ``email`` on a ticket, or ``None``."""
    raw = await client.get(_ticket_key(ticket_id, email))
    if not raw:
        return None
    value = orjson.loads(raw)
    return Thread(channel=value['channel'], ts=value['ts'])


async def put(
    client: typing.Any,
    ticket: TicketThread,
    thread: Thread,
) -> None:
    """Keep ``thread`` as the thread of ``ticket.email`` on the ticket,
    for :data:`TTL` from now. Call it again after each message in the
    thread, so that a thread in use is kept."""
    email = ticket.email.lower()
    ticket_id = ticket.ticket_id
    thread_key = _thread_key(thread.channel, thread.ts)
    async with client.pipeline(transaction=True) as pipe:
        pipe.set(
            _ticket_key(ticket_id, email),
            orjson.dumps({'channel': thread.channel, 'ts': thread.ts}),
            ex=TTL,
        )
        pipe.set(
            thread_key,
            orjson.dumps(
                {
                    'ticket_id': ticket_id,
                    'short_id': ticket.short_id,
                    'email': email,
                    'org_id': ticket.org_id,
                }
            ),
            ex=TTL,
        )
        await pipe.execute()


async def find(
    client: typing.Any, channel: str, ts: str
) -> TicketThread | None:
    """Return the ticket and person of the thread that starts at ``ts``
    in ``channel``, or ``None`` when it is not a ticket thread."""
    raw = await client.get(_thread_key(channel, ts))
    if not raw:
        return None
    value = orjson.loads(raw)
    return TicketThread(
        ticket_id=value['ticket_id'],
        short_id=value['short_id'],
        email=value['email'],
        org_id=value['org_id'],
    )
