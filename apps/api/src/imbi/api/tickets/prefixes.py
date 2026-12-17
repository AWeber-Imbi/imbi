"""The prefixes of ticket ids (ADR 0041).

A ticket gets its prefix once, when it is made, and keeps its id for
life. ``T`` keeps its counter in ``tickets.ticket_id_sequences``; each
other prefix is a row of ``tickets.ticket_prefixes``, with its owner and
its counter. The row also makes a key unique among the initiatives and
the teams of an organization.

The functions take the connection of the caller, so that a ticket and
its number commit together.
"""

import typing
import uuid

import psycopg
import pydantic

if typing.TYPE_CHECKING:
    from imbi.api.tickets import store

type Conn = psycopg.AsyncConnection[typing.Any]

#: The prefix of the work that Imbi makes for itself, and of the agent
#: tickets with no initiative and no team key.
MACHINE = 'T'
#: The prefix of the tickets of a swarm run.
SWARM = 'SWARM'
#: The prefix of a ticket that a person makes for a person or for
#: nobody yet, with no initiative and no team key.
PEOPLE = 'IMBI'

RESERVED = frozenset({MACHINE, SWARM, PEOPLE})


def _valid(value: str) -> str:
    value = value.upper()
    if value in RESERVED:
        raise ValueError(f'{value} is a reserved key')
    return value


#: The key of an initiative or a team, in upper case.
Key = typing.Annotated[
    str,
    pydantic.Field(
        pattern=r'^[A-Za-z][A-Za-z0-9]{1,9}$',
        description='The short key, for example ``CSLEAD``: 2 to 10 '
        'letters and digits. Unique in the org among the initiatives and '
        'the teams. It is the prefix of the ids of new tickets, and it '
        'cannot change after a ticket uses it. Do not use the key of a '
        'project in another tracker.',
    ),
    pydantic.AfterValidator(_valid),
]


class KeyLocked(ValueError):
    """Tickets use the key. The argument is the key."""


class TeamKey(pydantic.BaseModel):
    """The key of a team, which is the prefix of its ticket ids."""

    key: str | None = None
    #: Tickets use the key, so it cannot change.
    locked: bool = False


async def claim(
    conn: Conn,
    organization_id: str,
    key: str | None,
    *,
    initiative_id: uuid.UUID | None = None,
    team_id: str | None = None,
) -> None:
    """Give ``key`` to the initiative or the team, in place of the key
    that it has. ``None`` gives its key back.

    Raises:
        KeyLocked: Tickets use the key that it has.
        psycopg.errors.UniqueViolation: The key is in use.

    """
    owner = (organization_id, initiative_id, team_id)
    cursor = await conn.execute(
        'SELECT prefix, last_value FROM tickets.ticket_prefixes'
        ' WHERE organization_id = %s'
        ' AND (initiative_id = %s::uuid OR team_id = %s) FOR UPDATE',
        owner,
    )
    row = await cursor.fetchone()
    if row is not None:
        if row[0] == key:
            return
        if row[1]:
            raise KeyLocked(row[0])
        await conn.execute(
            'DELETE FROM tickets.ticket_prefixes'
            ' WHERE organization_id = %s AND prefix = %s',
            (organization_id, row[0]),
        )
    if key is not None:
        # An initiative that is older than this table has no row yet. Its
        # row makes the insert of a team with the same key fail.
        await conn.execute(
            'INSERT INTO tickets.ticket_prefixes'
            ' (organization_id, prefix, initiative_id)'
            ' SELECT organization_id, key, id FROM tickets.initiatives'
            ' WHERE organization_id = %s AND key = %s'
            ' AND id IS DISTINCT FROM %s::uuid'
            ' ON CONFLICT DO NOTHING',
            (organization_id, key, initiative_id),
        )
        await conn.execute(
            'INSERT INTO tickets.ticket_prefixes'
            ' (organization_id, initiative_id, team_id, prefix)'
            ' VALUES (%s, %s, %s, %s)',
            (*owner, key),
        )


async def of_team(conn: Conn, organization_id: str, team_id: str) -> TeamKey:
    """Return the key of the team."""
    cursor = await conn.execute(
        'SELECT prefix, last_value > 0 FROM tickets.ticket_prefixes'
        ' WHERE organization_id = %s AND team_id = %s',
        (organization_id, team_id),
    )
    row = await cursor.fetchone()
    return TeamKey(key=row[0], locked=row[1]) if row else TeamKey()


async def next_short_id(
    conn: Conn,
    task: store.NewTask,
    initiative_id: uuid.UUID | None,
    initiative_key: str | None,
    *,
    child: bool,
) -> str:
    """Take the next id for a new ticket, such as ``CSLEAD-12``.

    The first rule of ADR 0041 that matches gives the prefix. The row
    lock holds until the transaction ends, so a rollback returns the
    number.
    """
    org = task.organization_id
    if task.by_swarm:
        return await _next(conn, org, SWARM)
    if child:
        return await _next_machine(conn, org)
    if initiative_key is not None:
        return await _next(conn, org, initiative_key, initiative_id)
    if team_id := task.team_id or task.project_team_id:
        cursor = await conn.execute(
            'UPDATE tickets.ticket_prefixes SET last_value = last_value + 1'
            ' WHERE organization_id = %s AND team_id = %s'
            ' RETURNING prefix, last_value',
            (org, team_id),
        )
        if row := await cursor.fetchone():
            return f'{row[0]}-{row[1]}'
    if task.for_people:
        return await _next(conn, org, PEOPLE)
    return await _next_machine(conn, org)


async def _next(
    conn: Conn,
    organization_id: str,
    prefix: str,
    initiative_id: uuid.UUID | None = None,
) -> str:
    """Take the next id of a prefix. The row of a reserved prefix starts
    with its first ticket, and so does the row of an initiative that is
    older than this table."""
    cursor = await conn.execute(
        'INSERT INTO tickets.ticket_prefixes AS p'
        ' (organization_id, prefix, initiative_id, last_value)'
        ' VALUES (%s, %s, %s, 1)'
        ' ON CONFLICT (organization_id, prefix) DO UPDATE'
        ' SET last_value = p.last_value + 1 RETURNING last_value',
        (organization_id, prefix, initiative_id),
    )
    return f'{prefix}-{await _value(cursor)}'


async def _next_machine(conn: Conn, organization_id: str) -> str:
    """Take the next ``T-<n>``, from the table that the previous release
    uses too."""
    cursor = await conn.execute(
        'INSERT INTO tickets.ticket_id_sequences'
        ' (organization_id, last_value) VALUES (%s, 1)'
        ' ON CONFLICT (organization_id) DO UPDATE'
        ' SET last_value = ticket_id_sequences.last_value + 1'
        ' RETURNING last_value',
        (organization_id,),
    )
    return f'{MACHINE}-{await _value(cursor)}'


async def _value(cursor: psycopg.AsyncCursor[typing.Any]) -> int:
    row = await cursor.fetchone()
    if row is None:  # pragma: no cover - RETURNING always yields a row
        raise RuntimeError('the ticket counter returned no row')
    return int(row[0])
