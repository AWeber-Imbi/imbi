"""The numbers of initiatives: starts, closes, cost, and time in stage
(PRD O2, O3, N6).

``tickets.starts`` has one row for each start that used the share of an
initiative. :mod:`.order` writes it with the counters. The other numbers
come from the tickets, and from the permanent ticket log in ClickHouse.
"""

import collections
import typing
import uuid
from collections import abc

from psycopg import rows

from imbi.api import teams
from imbi.api.tickets import log, order, store
from imbi.common import graph

type Row = dict[str, typing.Any]

#: The most tickets that :func:`costs` returns.
COST_LIMIT = 100

#: The custom field that holds the stage of a ticket.
STAGE = 'stage'


async def _all(
    conn: typing.Any, query: typing.LiteralString, *params: typing.Any
) -> list[Row]:
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(query, params)
        return list(await cursor.fetchall())


async def starts_by_day(
    conn: typing.Any,
    organization_id: str,
    initiative_id: uuid.UUID,
    days: int,
) -> dict[str, list[Row]]:
    """For each pool, the days with a start: the ``starts`` of the
    initiative, and ``total``, those of the pool."""
    found: dict[str, list[Row]] = {}
    for row in await _all(
        conn,
        "SELECT pool, (started_at AT TIME ZONE 'UTC')::date AS day,"
        ' count(*) AS total,'
        ' count(*) FILTER (WHERE initiative_id = %s) AS starts'
        ' FROM tickets.starts WHERE organization_id = %s'
        ' AND started_at >= %s GROUP BY 1, 2 ORDER BY 1, 2',
        initiative_id,
        organization_id,
        order.since(days),
    ):
        found.setdefault(row.pop('pool'), []).append(row)
    return found


async def starts_by_initiative(
    conn: typing.Any,
    organization_id: str,
    days: int,
    initiative_ids: abc.Iterable[uuid.UUID],
) -> dict[uuid.UUID, dict[str, list[Row]]]:
    """:func:`starts_by_day` for each of ``initiative_ids``, in one
    read. An initiative with no start gets the days of the pools with
    0 starts."""
    totals: dict[str, dict[typing.Any, int]] = {}
    starts: dict[uuid.UUID, dict[tuple[str, typing.Any], int]] = {}
    for row in await _all(
        conn,
        "SELECT pool, (started_at AT TIME ZONE 'UTC')::date AS day,"
        ' initiative_id, count(*) AS starts FROM tickets.starts'
        ' WHERE organization_id = %s AND started_at >= %s'
        ' GROUP BY 1, 2, 3',
        organization_id,
        order.since(days),
    ):
        days_of = totals.setdefault(row['pool'], {})
        days_of[row['day']] = days_of.get(row['day'], 0) + row['starts']
        if row['initiative_id'] is not None:
            starts.setdefault(row['initiative_id'], {})[
                row['pool'], row['day']
            ] = row['starts']
    return {
        initiative: {
            pool: [
                {'day': day, 'total': total, 'starts': got.get((pool, day), 0)}
                for day, total in sorted(days_of.items())
            ]
            for pool, days_of in sorted(totals.items())
        }
        for initiative in initiative_ids
        for got in [starts.get(initiative, {})]
    }


def shares(
    by_day: dict[str, list[Row]], backlog: order.Backlog, lane: str
) -> list[Row]:
    """For each pool where the initiative started work or has a due
    share: its ``starts`` in the days of ``by_day``
    (:func:`starts_by_day`), its ``actual_share`` of the starts of the
    pool, its ``due_share`` now, and ``by_day``."""
    found: list[Row] = []
    for pool in sorted({*by_day, *backlog.pools}):
        days = by_day.get(pool, [])
        starts = sum(day['starts'] for day in days)
        total = sum(day['total'] for day in days)
        due = backlog.due(pool).get(lane)
        if starts or due is not None:
            found.append(
                {
                    'pool': pool,
                    'starts': starts,
                    'actual_share': starts / total if total else None,
                    'due_share': due,
                    'by_day': days,
                }
            )
    return found


async def pool_shares(
    conn: typing.Any,
    organization_id: str,
    initiative_id: uuid.UUID,
    days: int,
) -> list[Row]:
    """:func:`shares` of the initiative in the last ``days`` days."""
    by_day = await starts_by_day(conn, organization_id, initiative_id, days)
    backlog = await order.Backlog.read(conn, organization_id)
    return shares(by_day, backlog, order.lane_key(initiative_id))


async def name_pools(
    db: graph.Graph, organization_id: str, pools: list[Row]
) -> None:
    """Set ``team`` on each pool of :func:`shares`: the ``id``,
    ``slug``, and ``name`` of its team, or None."""
    names = await teams.by_id(
        db,
        organization_id,
        sorted({t for p in pools if (t := order.team_of(p['pool']))}),
    )
    for pool in pools:
        pool['team'] = names.get(order.team_of(pool['pool']) or '')


async def done_by_day(
    conn: typing.Any,
    organization_id: str,
    initiative_id: uuid.UUID,
    days: int,
) -> list[Row]:
    """The days on which a ticket closed as done, with the number that
    agents and that people had."""
    return await _all(
        conn,
        "SELECT (closed_at AT TIME ZONE 'UTC')::date AS day,"
        " count(*) FILTER (WHERE assignee_kind = 'agent') AS agents,"
        " count(*) FILTER (WHERE assignee_kind = 'person') AS people"
        ' FROM tickets.tickets WHERE organization_id = %s'
        " AND initiative_id = %s AND status = 'closed' AND closed_at >= %s"
        ' AND outcome = ANY(%s) GROUP BY 1 ORDER BY 1',
        organization_id,
        initiative_id,
        order.since(days),
        list(store.DONE_OUTCOMES),
    )


async def costs(
    conn: typing.Any, organization_id: str, initiative_id: uuid.UUID
) -> list[Row]:
    """The tickets that cost the most."""
    return await _all(
        conn,
        'SELECT short_id, title, cost_total FROM tickets.tickets'
        ' WHERE organization_id = %s AND initiative_id = %s'
        ' AND cost_total > 0 ORDER BY cost_total DESC, created_at LIMIT %s',
        organization_id,
        initiative_id,
        COST_LIMIT,
    )


async def tickets_in_stages(
    conn: typing.Any, organization_id: str, initiative_id: uuid.UUID
) -> list[Row]:
    """The tickets that :func:`stages` reads."""
    return await _all(
        conn,
        'SELECT id::text AS id, custom_fields->>%s AS stage,'
        ' created_at, coalesce(closed_at, now()) AS until'
        ' FROM tickets.tickets'
        ' WHERE organization_id = %s AND initiative_id = %s',
        STAGE,
        organization_id,
        initiative_id,
    )


async def stages(organization_id: str, tickets: list[Row]) -> list[Row] | None:
    """The tickets that were in each stage, and the average of the hours
    that they spent there. ``None``: the ticket log did not answer. It
    waits for ClickHouse, so call it without a connection."""
    changes = await log.field_changes(
        organization_id, [row['id'] for row in tickets], STAGE
    )
    if changes is None:
        return None
    hours: dict[str, dict[str, float]] = collections.defaultdict(
        lambda: collections.defaultdict(float)
    )
    for row in tickets:
        for stage, spent in _spent(row, changes.get(row['id'], [])):
            hours[stage][row['id']] += spent
    return [
        {
            'stage': stage,
            'tickets': len(by_ticket),
            'hours': sum(by_ticket.values()) / len(by_ticket),
        }
        for stage, by_ticket in sorted(hours.items())
    ]


def _spent(
    ticket: Row, changes: abc.Sequence[log.FieldChange]
) -> abc.Iterator[tuple[str, float]]:
    """Each stay of the ticket in a stage, in hours."""
    stage = changes[0].before if changes else ticket['stage']
    start = ticket['created_at']
    for at, after in [
        *((change.at, change.after) for change in changes),
        (ticket['until'], None),
    ]:
        # A stage that the ticket got after the close has no time.
        end = max(start, min(at, ticket['until']))
        if stage and end > start:
            yield stage, (end - start).total_seconds() / 3600
        stage, start = after, end
