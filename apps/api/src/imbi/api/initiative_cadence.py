"""The cadence of an initiative: how many tickets the PM agent creates
in a day or a week.

A period starts at midnight in the time zone of the cadence, a week on
Monday. A ticket counts in the period of the proposal that has its
``create_ticket`` action.
"""

import datetime
import typing
import uuid
import zoneinfo

import psycopg
from psycopg import rows

type Row = dict[str, typing.Any]

#: The reason of the wake at the start of the next period.
REASON = 'cadence.due'

_USED: typing.LiteralString = (
    'SELECT count(*) FROM tickets.initiative_proposals AS p'
    ' CROSS JOIN LATERAL jsonb_array_elements(p.actions) AS a'
    ' WHERE p.organization_id = %s AND p.initiative_id = %s'
    ' AND p.created_at >= %s AND p.created_at < %s'
    " AND a->'action'->>'action' = 'create_ticket'"
    " AND a->>'state' = ANY(%s)"
)


def period(
    cadence: Row, at: datetime.datetime
) -> tuple[datetime.datetime, datetime.datetime]:
    """The start of the period of ``at``, and of the next one."""
    zone = zoneinfo.ZoneInfo(cadence['timezone'])
    day = at.astimezone(zone).date()
    days = 1
    if cadence['per'] == 'week':
        day -= datetime.timedelta(days=day.weekday())
        days = 7
    start, end = (
        datetime.datetime.combine(d, datetime.time(), zone)
        for d in (day, day + datetime.timedelta(days=days))
    )
    return start, end


async def used(
    conn: psycopg.AsyncConnection[typing.Any],
    org_id: str,
    initiative_id: uuid.UUID,
    cadence: Row,
    at: datetime.datetime,
    states: tuple[str, ...] = ('pending', 'applied'),
) -> int:
    """The ``create_ticket`` actions with a state of ``states`` in the
    period of ``at``."""
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(
            _USED,
            (org_id, initiative_id, *period(cadence, at), list(states)),
        )
        row = await cursor.fetchone()
    return int(row['count']) if row else 0
