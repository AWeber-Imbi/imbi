"""Pause a service so that it drains (ADR 0034).

A paused service claims no new work and finishes the work that it
started. Each service reads its row in its own claim query, so a pause
applies at the next claim. A resume sends a ``NOTIFY`` on the channel
that the loop of the service already listens on, so the loop does not
wait for its next poll.

Each store has a ``pause_service`` attribute that names its row. Tests
set a name of their own, so that a pause does not stop the engines of
other tests.
"""

import pathlib
import typing

import psycopg
from psycopg import rows, sql

from imbi.common import relational
from imbi.common.workflows import runtime

SCHEMA = 'platform'

Service = typing.Literal['workflows', 'scheduler', 'harness']
SERVICES: tuple[Service, ...] = typing.get_args(Service)

#: True while the service that the ``%(pause)s`` parameter names is
#: paused, for queries with named parameters.
PAUSED: typing.LiteralString = (
    'EXISTS (SELECT 1 FROM platform.service_pauses WHERE service = %(pause)s)'
)

#: The channel that wakes the loop of each service. The scheduler owns
#: its channel name (``imbi.scheduler.store.tasks.NOTIFY_CHANNEL``);
#: this library does not import the apps.
_WAKE_CHANNELS: dict[str, str] = {
    'workflows': runtime.NOTIFY_CHANNEL,
    'scheduler': 'scheduler_tasks',
}

type Connection = psycopg.AsyncConnection[typing.Any]


async def initialize() -> None:
    """Create the table of paused services."""
    await relational.initialize(
        SCHEMA,
        relational.load_schemata(
            pathlib.Path(__file__).parent / 'pauses_schemata.toml'
        ),
        'imbi.common.initialize.pauses',
    )


def paused_sql(service: str) -> sql.Composed:
    """:data:`PAUSED` for ``service``, for queries without named
    parameters."""
    return sql.SQL(PAUSED.replace('%(pause)s', '{}')).format(
        sql.Literal(service)
    )


async def paused(conn: Connection, service: str) -> bool:
    """Return ``True`` when ``service`` is paused."""
    cursor = await conn.execute('SELECT ' + PAUSED, {'pause': service})
    row = await cursor.fetchone()
    return bool(row and row[0])


async def pauses(conn: Connection) -> list[dict[str, typing.Any]]:
    """Return the row of each paused service."""
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(
            'SELECT * FROM platform.service_pauses ORDER BY service'
        )
        return await cursor.fetchall()


async def pause(
    conn: Connection, service: str, paused_by: str, reason: str | None
) -> None:
    """Pause ``service``. A second pause changes only the reason."""
    await conn.execute(
        'INSERT INTO platform.service_pauses (service, paused_by, reason)'
        ' VALUES (%s, %s, %s) ON CONFLICT (service)'
        ' DO UPDATE SET reason = EXCLUDED.reason',
        (service, paused_by, reason),
    )


async def resume(conn: Connection, service: str) -> bool:
    """Resume ``service``. Return ``False`` when it was not paused."""
    cursor = await conn.execute(
        'DELETE FROM platform.service_pauses WHERE service = %s',
        (service,),
    )
    if cursor.rowcount == 0:
        return False
    channel = _WAKE_CHANNELS.get(service)
    if channel is not None:
        await conn.execute(
            sql.SQL('NOTIFY {}').format(sql.Identifier(channel))
        )
    return True
