"""Tell the slackbot when a ticket goes to a person (handoff messages).

Each commit that changes the assignee of a ticket (``assignee.changed``,
``handed_off``, or a ``reopened`` with a new assignee) calls
:func:`schedule`. When the ticket goes to a person, the handoff waits
in Valkey for :data:`DEBOUNCE_SECONDS`; a later change of the same
ticket replaces it, so only the last person is told. A change to an
agent, to the person who made the change, or with ``notify`` false in
its event drops the waiting handoff. When the service account of an
agent owns the ticket and it goes to nobody, the handoff has no
``recipient``: it goes to the Slack channel of a team.

:func:`run` adds each handoff that is due to
:data:`imbi.common.valkey.TICKET_REQUESTS_STREAM` with ``handoff`` set,
when the ticket is still open and still with that person. The slackbot
sends it as a direct message (``imbi.slackbot.handoffs``).

A nudge (:func:`nudge`) goes to the stream at once, with ``nudge`` set:
the slackbot sends it in the same thread. :func:`claim_nudge` allows one
nudge of a ticket in :data:`NUDGE_SECONDS`.
"""

from __future__ import annotations

import asyncio
import logging
import time
import typing

import orjson

from imbi.api.tickets import owners
from imbi.common import valkey

if typing.TYPE_CHECKING:
    from imbi.api.tickets import store as ticket_store

LOGGER = logging.getLogger(__name__)

type Row = dict[str, typing.Any]

#: Seconds that a handoff waits for a later change of its ticket.
DEBOUNCE_SECONDS = 120
#: How often :func:`run` looks for the handoffs that are due.
POLL_SECONDS = 10
#: The handoffs that wait: ticket id by the time that it is due.
DUE_KEY = 'imbi:ticket-handoffs:due'
#: The stream entry of each waiting handoff, by ticket id.
ENTRIES_KEY = 'imbi:ticket-handoffs:entries'
#: The ``seq`` of the last change of each ticket that was scheduled,
#: so that a commit whose hook runs late cannot undo a later change.
SEQ_PREFIX = 'imbi:ticket-handoffs:seq'
#: Seconds that the last ``seq`` of a ticket is kept.
_SEQ_TTL = 86400
#: Seconds between two nudges of one ticket.
NUDGE_SECONDS = 4 * 3600
#: The key that blocks another nudge of a ticket, by ticket id.
NUDGE_PREFIX = 'imbi:ticket-nudges'
#: The most handoffs that one poll takes.
_BATCH = 100
#: Seconds that a taken handoff is held for the poll that took it.
#: When it is not sent by then (the add failed, or the pod stopped), the
#: next poll takes it again.
LEASE_SECONDS = 60

#: Keep or drop the waiting handoff of a ticket, unless a later change
#: of the ticket (a higher event ``seq``) was scheduled already. The
#: hooks run after the commits, so two changes can arrive out of order.
#: ``ARGV[3]`` is the entry, or empty to drop.
_SCHEDULE = """
local last = tonumber(redis.call('GET', KEYS[3]) or '0')
if tonumber(ARGV[2]) <= last then return 0 end
redis.call('SET', KEYS[3], ARGV[2], 'EX', tonumber(ARGV[5]))
if ARGV[3] == '' then
  redis.call('ZREM', KEYS[1], ARGV[1])
  redis.call('HDEL', KEYS[2], ARGV[1])
else
  redis.call('HSET', KEYS[2], ARGV[1], ARGV[3])
  redis.call('ZADD', KEYS[1], tonumber(ARGV[4]), ARGV[1])
end
return 1
"""

#: Take the handoffs that are due, atomically, so that two imbi-api
#: instances never take the same one. A taken handoff stays until
#: :data:`_DONE` removes it; its due time moves to the end of the lease
#: (``ARGV[3]``), so another poll takes it only when the lease ends.
_TAKE = """
local due = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1],
                       'LIMIT', 0, tonumber(ARGV[2]))
local taken = {}
for _, id in ipairs(due) do
  local value = redis.call('HGET', KEYS[2], id)
  if value then
    redis.call('ZADD', KEYS[1], tonumber(ARGV[3]), id)
    table.insert(taken, value)
  else
    redis.call('ZREM', KEYS[1], id)
  end
end
return taken
"""

#: Remove a handoff that was sent or dropped, unless a later change of
#: the ticket replaced it while it was taken.
_DONE = """
if redis.call('HGET', KEYS[2], ARGV[1]) ~= ARGV[2] then return 0 end
redis.call('ZREM', KEYS[1], ARGV[1])
redis.call('HDEL', KEYS[2], ARGV[1])
return 1
"""


def change(events: list[Row]) -> tuple[str | None, Row] | None:
    """Return the last change of the assignee in ``events``: the email
    of the new person (``None`` for an agent) and its event. ``None``
    when no event changes the assignee."""
    for event in reversed(events):
        payload: Row = event['payload']
        match event['type']:
            case 'assignee.changed':
                return payload['to'], event
            case 'handed_off':
                return _person(payload['to']), event
            case 'reopened' if 'assignee' in payload:
                return _person(payload['assignee']['to']), event
            case _:
                pass
    return None


def _person(side: Row) -> str | None:
    return side.get('assignee') if side.get('kind') == 'person' else None


def entry(task: Row, email: str | None, event: Row) -> Row:
    """Return the stream entry of the handoff of ``task`` to ``email``
    in ``event``; ``None`` for a team."""
    value: Row = {
        'handoff': True,
        'org_id': task['organization_id'],
        'ticket_id': str(task['id']),
        'short_id': task['short_id'],
        'ticket_title': task['title'],
        'recipient': email,
        'by': event['actor_id'],
        'by_kind': event['actor_kind'],
        'note': event['payload'].get('note'),
        'seq': event['seq'],
    }
    if email is None and event['type'] == 'handed_off':
        # The agent that gave the ticket to a team.
        value['agent_id'] = event['payload']['from'].get('agent_id')
    return value


def _told(task: Row, email: str | None, event: Row) -> bool:
    """Return whether the person of a change gets a message, or a team
    when nobody has the ticket and no person owns it."""
    if event['payload'].get('notify', True) is False:
        return False
    if email is None:
        return (
            task['assignee_kind'] == 'person'
            and task['assignee'] is None
            and not owners.is_person(task['owner'])
        )
    return bool((event['actor_id'] or '').lower() != email.lower())


async def schedule(
    task: Row, events: list[Row], *, now: float | None = None
) -> None:
    """Wait :data:`DEBOUNCE_SECONDS` to tell the new assignee of
    ``task``, or drop the waiting handoff when nobody is told.

    Best effort: nothing happens when Valkey is not set up or fails.
    """
    found = change(events)
    if found is None:
        return
    try:
        client: typing.Any = valkey.get_client()
    except RuntimeError:
        return
    email, event = found
    ticket_id = str(task['id'])
    value = (
        orjson.dumps(entry(task, email, event))
        if _told(task, email, event)
        else b''
    )
    try:
        await client.eval(
            _SCHEDULE,
            3,
            DUE_KEY,
            ENTRIES_KEY,
            f'{SEQ_PREFIX}:{ticket_id}',
            ticket_id,
            event['seq'],
            value,
            (now or time.time()) + DEBOUNCE_SECONDS,
            _SEQ_TTL,
        )
    except Exception:
        LOGGER.exception('Could not keep the handoff of %s', task['short_id'])


async def claim_nudge(ticket_id: str) -> int:
    """Claim the nudge of a ticket; return 0, or the seconds until the
    next nudge is allowed when one was sent in the last
    :data:`NUDGE_SECONDS`.

    Raises:
        RuntimeError: Valkey is not set up.

    """
    client: typing.Any = valkey.get_client()
    key = f'{NUDGE_PREFIX}:{ticket_id}'
    if await client.set(key, b'1', nx=True, ex=NUDGE_SECONDS):
        return 0
    return max(int(await client.ttl(key)), 1)


async def release_nudge(ticket_id: str) -> None:
    """Give back a claim of :func:`claim_nudge` when nothing was sent."""
    client: typing.Any = valkey.get_client()
    await client.delete(f'{NUDGE_PREFIX}:{ticket_id}')


async def nudge(task: Row, event: Row) -> None:
    """Add the nudge ``event`` of ``task`` to the stream for its person
    assignee, at once.

    Raises:
        RuntimeError: Valkey is not set up.

    """
    client: typing.Any = valkey.get_client()
    value = {**entry(task, task['assignee'], event), 'nudge': True}
    await client.xadd(
        valkey.TICKET_REQUESTS_STREAM,
        {'request': orjson.dumps(value)},
        maxlen=valkey.TICKET_REQUESTS_MAXLEN,
        approximate=True,
    )


async def deliver(
    store: ticket_store.TicketStore, *, now: float | None = None
) -> int:
    """Add each handoff that is due to the stream; return the number.

    A handoff is dropped when its ticket is closed or has another
    assignee now. One that fails stays, and is taken again when its
    lease (:data:`LEASE_SECONDS`) ends.
    """
    client: typing.Any = valkey.get_client()
    now = now or time.time()
    taken: list[bytes] = await client.eval(
        _TAKE, 2, DUE_KEY, ENTRIES_KEY, now, _BATCH, now + LEASE_SECONDS
    )
    sent = 0
    for raw in taken:
        value: Row = orjson.loads(raw)
        try:
            sent += await _send(store, client, value)
        except Exception:
            LOGGER.exception(
                'Could not announce the handoff of %s', value['short_id']
            )
            continue
        await _done(client, value, raw)
    return sent


async def _send(
    store: ticket_store.TicketStore, client: typing.Any, value: Row
) -> int:
    """Add one handoff to the stream; return 1, or 0 when it is
    dropped."""
    task = await store.get(value['org_id'], value['short_id'])
    if (
        task is None
        or task['status'] == 'closed'
        or task['assignee_kind'] != 'person'
        or task['assignee'] != value['recipient']
    ):
        return 0
    if value['recipient'] is None:
        value = {**value, **await _team(task, value)}
    await client.xadd(
        valkey.TICKET_REQUESTS_STREAM,
        {'request': orjson.dumps(value)},
        maxlen=valkey.TICKET_REQUESTS_MAXLEN,
        approximate=True,
    )
    return 1


async def _team(task: Row, value: Row) -> Row:
    """Return where a handoff with no recipient goes, and whether the
    ticket needs a review."""
    # Imported here: imbi.api.lifespans imports this package.
    from imbi.api import lifespans

    db = lifespans.get_graph()
    if db is None:
        raise RuntimeError('The graph is not open')
    _, channel = await owners.route(db, task, value.get('agent_id'))
    return {
        'slack_channel': channel,
        'review': task['status'] == 'needs_review',
    }


async def _done(client: typing.Any, value: Row, raw: bytes) -> None:
    """Remove a handoff that was sent or dropped.

    When this fails, the handoff is taken again when its lease ends and
    the person can get the message twice.
    """
    try:
        await client.eval(
            _DONE, 2, DUE_KEY, ENTRIES_KEY, value['ticket_id'], raw
        )
    except Exception:
        LOGGER.exception(
            'Could not remove the handoff of %s', value['short_id']
        )


async def run(store: ticket_store.TicketStore, *, stop: asyncio.Event) -> None:
    """Deliver the handoffs that are due every :data:`POLL_SECONDS`
    until ``stop`` is set."""
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
        except TimeoutError:
            pass
        else:
            return
        try:
            await deliver(store)
        except RuntimeError:
            # Valkey is not set up yet, or at all.
            LOGGER.debug('No Valkey for handoffs', exc_info=True)
        except Exception:
            LOGGER.exception('Handoff delivery failed')
