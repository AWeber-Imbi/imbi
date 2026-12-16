"""Initiatives in Postgres (ADR 0038).

The tables are in the ``tickets`` schema, because the order of work
joins them to the tickets. Each write also records an event, in the
same transaction.
"""

import datetime
import typing
import uuid

import psycopg
from psycopg import rows, sql
from psycopg.types import json as pg_json

from imbi.common import graph, relational

type Row = dict[str, typing.Any]
type Conn = psycopg.AsyncConnection[typing.Any]


class Actor(typing.NamedTuple):
    """Who made a change."""

    #: ``system`` is a service account.
    kind: typing.Literal['human', 'system']
    #: The email of a person, or the slug of a service account.
    name: str


#: The columns that a caller writes.
WRITABLE = (
    'key',
    'name',
    'description',
    'level',
    'kind',
    'start_date',
    'target_date',
    'assignees',
    'roles',
    'guidance',
    'approval',
)

_NODE_QUERY: typing.LiteralString = """
MATCH (o:Organization {{id: {org_id}}})
CREATE (i:Initiative {{id: {id}}})-[:BELONGS_TO]->(o)
RETURN i.id AS id
"""


async def _all(
    db: graph.Graph, query: typing.LiteralString, params: tuple[object, ...]
) -> list[Row]:
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(query, params)
        return await cursor.fetchall()


async def list_all(db: graph.Graph, org_id: str) -> list[Row]:
    """Return the initiatives of the organization, by name."""
    return await _all(
        db,
        'SELECT * FROM tickets.initiatives WHERE organization_id = %s'
        ' ORDER BY name, key',
        (org_id,),
    )


async def get(db: graph.Graph, org_id: str, key: str) -> Row | None:
    found = await _all(
        db,
        'SELECT * FROM tickets.initiatives'
        ' WHERE organization_id = %s AND key = %s',
        (org_id, key),
    )
    return found[0] if found else None


async def create(
    db: graph.Graph,
    org_id: str,
    values: Row,
    actor: Actor,
    changes: Row,
) -> Row:
    """Write an initiative, its graph node, and its first event.

    Raises:
        psycopg.errors.UniqueViolation: The key is in use.
        relational.OrganizationDeleted: The organization is gone.

    """
    initiative_id = uuid.uuid4()
    columns = {
        'id': initiative_id,
        'organization_id': org_id,
        'created_by': actor.name,
        **values,
    }

    async def work(execute: graph.CypherExecute, conn: Conn) -> Row:
        await relational.lock_organization_shared(conn, org_id)
        row = await _write(
            conn,
            sql.SQL(
                'INSERT INTO tickets.initiatives ({}) VALUES ({}) RETURNING *'
            ).format(
                sql.SQL(', ').join(map(sql.Identifier, columns)),
                sql.SQL(', ').join(sql.Placeholder() * len(columns)),
            ),
            list(columns.values()),
        )
        if row is None or not await execute(
            _NODE_QUERY, {'org_id': org_id, 'id': str(initiative_id)}, ['id']
        ):
            raise relational.OrganizationDeleted(
                f'Organization {org_id} was deleted'
            )
        await _event(conn, row, 'created', actor, changes)
        return row

    return await db.locked_with_connection(f'initiative:{org_id}', work)


async def update(
    db: graph.Graph,
    current: Row,
    values: Row,
    actor: Actor,
    changes: Row,
) -> Row | None:
    """Write ``values`` and an event. Return ``None`` when the
    initiative changed since the caller read ``current``: the caller
    checked its permissions against that read.

    Raises:
        psycopg.errors.UniqueViolation: The key is in use.

    """
    async with db.pool.connection() as conn, conn.transaction():
        await relational.lock_organization_shared(
            conn, current['organization_id']
        )
        row = await _write(
            conn,
            sql.SQL(
                'UPDATE tickets.initiatives SET {},'
                ' updated_at = clock_timestamp()'
                ' WHERE id = %s AND updated_at = %s RETURNING *'
            ).format(
                sql.SQL(', ').join(
                    sql.SQL('{} = %s').format(sql.Identifier(column))
                    for column in values
                )
            ),
            [*values.values(), current['id'], current['updated_at']],
        )
        if row is not None:
            await _event(conn, row, 'updated', actor, changes)
        return row


async def events(
    db: graph.Graph,
    initiative: Row,
    limit: int,
    before: tuple[datetime.datetime, uuid.UUID] | None,
) -> list[Row]:
    """Return the events of the initiative, newest first. ``before`` is
    the ``(created_at, id)`` of the last event of the page before."""
    key = (initiative['organization_id'], initiative['id'])
    if before is None:
        return await _all(
            db,
            'SELECT * FROM tickets.initiative_events'
            ' WHERE organization_id = %s AND initiative_id = %s'
            ' ORDER BY created_at DESC, id DESC LIMIT %s',
            (*key, limit),
        )
    return await _all(
        db,
        'SELECT * FROM tickets.initiative_events'
        ' WHERE organization_id = %s AND initiative_id = %s'
        ' AND (created_at, id) < (%s, %s)'
        ' ORDER BY created_at DESC, id DESC LIMIT %s',
        (*key, *before, limit),
    )


async def _write(
    conn: Conn, query: sql.Composed, values: list[typing.Any]
) -> Row | None:
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(
            query,
            [pg_json.Jsonb(v) if isinstance(v, dict) else v for v in values],
        )
        return await cursor.fetchone()


async def _event(
    conn: Conn, row: Row, kind: str, actor: Actor, changes: Row
) -> None:
    await conn.execute(
        'INSERT INTO tickets.initiative_events (organization_id,'
        ' initiative_id, type, actor_kind, actor, changes)'
        ' VALUES (%s, %s, %s, %s, %s, %s)',
        (
            row['organization_id'],
            row['id'],
            kind,
            actor.kind,
            actor.name,
            pg_json.Jsonb(changes),
        ),
    )
