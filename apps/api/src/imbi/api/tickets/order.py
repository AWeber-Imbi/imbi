"""The order of the tickets that have not started (ADR 0038).

A **pool** is the workers that take tickets from the same line: all the
agents of an organization, or the people of one team. The tickets of one
initiative in one pool are a **lane**. :mod:`.shares` decides which lane
goes next, and the rank decides the order in a lane.

The functions take the connection of the caller, so that a start and the
counters that it changes commit together.
"""

import json
import typing
import uuid
from collections import abc

from psycopg import rows, sql
from psycopg.types import json as pg_json

from imbi.api.tickets import shares
from imbi.common import models, settings

#: The pool of all the agents of an organization.
AGENTS = 'agents'

#: The statuses of a ticket that has not started (ADR 0028).
BACKLOG = ('held', 'queued', 'open')

type Row = dict[str, typing.Any]
Level = models.InitiativeLevel

#: The pool of ticket ``t``. A person ticket without a team is in a pool
#: of its own kind.
_POOL: typing.LiteralString = (
    "CASE WHEN t.assignee_kind = 'person'"
    " THEN 'team:' || coalesce(t.team_id, '') ELSE 'agents' END"
)

#: The order of the tickets ``t`` in a lane, when all of them can start:
#: Critical, the rank, the priority (``low`` is not in the array, so it
#: is last), and the age.
IN_LANE: typing.LiteralString = (
    "t.priority IS DISTINCT FROM 'urgent', t.backlog_rank NULLS LAST,"
    " array_position(ARRAY['high', 'normal'], t.priority) NULLS LAST,"
    ' t.created_at, t.id'
)

#: A runner has the chain of ticket ``t``, so the ticket started. It stays
#: ``queued`` until the runner opens its session.
CLAIMED: typing.LiteralString = (
    'EXISTS (SELECT 1 FROM harness.chains AS c'
    ' WHERE c.root_ticket_id = COALESCE(t.chain_id, t.id)'
    " AND c.state <> 'queued')"
)

#: The band of ticket ``t``: claimed tickets are first. Critical tickets
#: go before the lanes take turns, and held tickets go after, because
#: they cannot start.
_BAND: typing.LiteralString = (
    'CASE WHEN ' + CLAIMED + " THEN -1 WHEN t.status = 'held' THEN 2"
    " WHEN t.priority = 'urgent' THEN 0 ELSE 1 END"
)


class Lane(typing.NamedTuple):
    """The tickets of an initiative in a pool that can start."""

    pool: str
    initiative_id: uuid.UUID | None
    level: Level | None

    @property
    def key(self) -> str:
        return lane_key(self.initiative_id)


class Place(typing.NamedTuple):
    """Why a ticket is where it is in its pool (PRD D6)."""

    pool: str
    #: The place in the pool, from 1.
    position: int
    #: The place among the tickets of the same initiative, from 1.
    place: int
    critical: bool
    level: Level
    weight: float
    due_share: float | None
    actual_share: float | None


def lane_key(initiative_id: uuid.UUID | None) -> str:
    return str(initiative_id) if initiative_id else shares.NO_INITIATIVE


def weight(weights: models.InitiativeWeights, level: Level | None) -> float:
    """The weight of an initiative at ``level``; ``None``: the tickets
    with no initiative."""
    return float(getattr(weights, level or weights.no_initiative))


async def organization_weights(
    conn: typing.Any, organization_ids: abc.Collection[str]
) -> dict[str, models.InitiativeWeights]:
    """The weights of each organization, from its graph node.

    Plain SQL, so that it runs on a connection that has no AGE search
    path, in the transaction of the caller.
    """
    if not organization_ids:
        return {}
    statement = sql.SQL(
        'SELECT {id}, {weights} FROM {table} WHERE {id} = ANY(%s)'
    ).format(
        id=_property('id'),
        weights=_property('initiative_weights'),
        table=sql.Identifier(settings.Postgres().graph_name, 'Organization'),
    )
    cursor = await conn.execute(
        statement, ([json.dumps(id_) for id_ in organization_ids],)
    )
    found = {
        str(json.loads(id_)): json.loads(stored) if stored else None
        for id_, stored in await cursor.fetchall()
    }
    return {
        id_: models.InitiativeWeights.model_validate(found.get(id_) or {})
        for id_ in organization_ids
    }


def _property(name: typing.LiteralString) -> sql.Composed:
    """A property of a graph row, as JSON text."""
    return sql.SQL(
        'ag_catalog.agtype_out(ag_catalog.agtype_access_operator('
        'properties, {}::ag_catalog.agtype))::text'
    ).format(sql.Literal(json.dumps(name)))


async def load(
    conn: typing.Any, organization_ids: abc.Collection[str], pool: str
) -> dict[str, shares.Turns]:
    """Lock and return the turns of ``pool`` in each organization, the
    one that started a ticket least recently first."""
    ids = sorted(organization_ids)

    async def read() -> list[typing.Any]:
        cursor = await conn.execute(
            'SELECT organization_id, state, started_at'
            ' FROM tickets.share_pools'
            ' WHERE organization_id = ANY(%s) AND pool = %s'
            ' ORDER BY organization_id FOR UPDATE',
            (ids, pool),
        )
        return list(await cursor.fetchall())

    found = await read()
    if len(found) < len(ids):
        await conn.execute(
            'INSERT INTO tickets.share_pools (organization_id, pool)'
            ' SELECT unnest(%s::text[]), %s ON CONFLICT DO NOTHING',
            (ids, pool),
        )
        found = await read()
    found.sort(key=lambda row: (row[2] is not None, row[2]))
    return {row[0]: shares.Turns(row[1]) for row in found}


async def save(
    conn: typing.Any,
    organization_id: str,
    pool: str,
    turns: shares.Turns,
    *,
    started: bool,
) -> None:
    await conn.execute(
        'UPDATE tickets.share_pools SET state = %s, started_at ='
        ' CASE WHEN %s THEN clock_timestamp() ELSE started_at END'
        ' WHERE organization_id = %s AND pool = %s',
        (pg_json.Jsonb(turns.dump()), started, organization_id, pool),
    )


async def _lanes(
    conn: typing.Any, organization_id: str, pool: str | None = None
) -> list[Lane]:
    """The lanes with a ticket that can start and is not Critical, the
    longest wait first."""
    cursor = await conn.execute(
        'SELECT s.pool, s.initiative_id, i.level FROM (SELECT '  # noqa: S608
        + _POOL
        + ' AS pool, t.initiative_id, min(t.created_at) AS since'
        ' FROM tickets.tickets AS t WHERE t.organization_id = %s'
        " AND t.status = ANY('{queued,open}')"
        " AND t.priority <> 'urgent' AND NOT "
        + CLAIMED
        + ' GROUP BY 1, 2) AS s'
        ' LEFT JOIN tickets.initiatives AS i ON i.id = s.initiative_id'
        ' WHERE %s::text IS NULL OR s.pool = %s'
        ' ORDER BY s.since, s.initiative_id',
        (organization_id, pool, pool),
    )
    return [Lane(*row) for row in await cursor.fetchall()]


async def start(conn: typing.Any, ticket: Row) -> None:
    """Count the start of a person ticket, before its status changes. A
    Critical ticket does not use the share of its initiative."""
    if ticket['priority'] == 'urgent' or ticket['status'] != 'open':
        return
    organization_id = ticket['organization_id']
    pool = f'team:{ticket["team_id"] or ""}'
    turns = (await load(conn, [organization_id], pool))[organization_id]
    weights = (await organization_weights(conn, [organization_id]))[
        organization_id
    ]
    ready = {
        lane.key: weight(weights, lane.level)
        for lane in await _lanes(conn, organization_id, pool)
    }
    key = lane_key(ticket['initiative_id'])
    turns.ready(ready)
    turns.start(key, ready[key])
    await save(conn, organization_id, pool, turns, started=True)


class Backlog:
    """The order of the backlog of an organization now."""

    def __init__(
        self,
        organization_id: str,
        weights: models.InitiativeWeights,
        lanes: list[Lane],
        pools: dict[str, shares.Turns],
    ) -> None:
        self._organization_id = organization_id
        self._weights = weights
        self._lanes = lanes
        self._pools = pools

    @classmethod
    async def read(cls, conn: typing.Any, organization_id: str) -> typing.Self:
        """Read the counters, and let each lane join that has ready work
        since the last start. Nothing is stored."""
        weights = await organization_weights(conn, [organization_id])
        cursor = await conn.execute(
            'SELECT pool, state FROM tickets.share_pools'
            ' WHERE organization_id = %s',
            (organization_id,),
        )
        pools = {
            pool: shares.Turns(state)
            for pool, state in await cursor.fetchall()
        }
        lanes = await _lanes(conn, organization_id)
        self = cls(organization_id, weights[organization_id], lanes, pools)
        for pool in {lane.pool for lane in lanes}:
            pools.setdefault(pool, shares.Turns()).ready(self._ready(pool))
        return self

    def _ready(self, pool: str) -> dict[str, float]:
        return {
            lane.key: weight(self._weights, lane.level)
            for lane in self._lanes
            if lane.pool == pool
        }

    def query(self) -> sql.Composed:
        """A query that gives each backlog ticket its ``turn`` in the
        organization, and its pool, ``band``, ``place``, and ``position``.

        Each pool has its own order. ``turn`` merges the pools by rank:
        the pools do not compete, so a list of more than one pool can keep
        the order that people gave it.
        """
        lanes = [
            {
                'pool': lane.pool,
                'initiative_id': lane.key or None,
                'weight': weight(self._weights, lane.level),
                'counter': self._pools[lane.pool].counter(lane.key),
                'since': self._pools[lane.pool].since(lane.key),
            }
            for lane in self._lanes
        ]
        return sql.SQL(
            'SELECT m.*, row_number() OVER (ORDER BY m.merge, m.position)'  # noqa: S608
            ' AS turn FROM (SELECT p.*, max(p.age) OVER (PARTITION BY p.pool'
            ' ORDER BY p.position) AS merge FROM (SELECT l.*,'
            ' row_number() OVER (PARTITION BY l.pool ORDER BY l.band,'
            ' CASE WHEN l.band = 1 THEN'
            # Round, because equal sums can differ in the last bit.
            ' round((s.counter + (l.place - 1) / s.weight)::numeric, 9) END,'
            # Equal: the lane that started least recently goes first.
            ' CASE WHEN l.band = 1 AND l.place > 1'
            ' THEN -1 / s.weight END NULLS FIRST,'
            ' s.since, l.age) AS position'
            ' FROM (SELECT b.*, row_number() OVER (PARTITION BY b.pool,'
            ' b.initiative_id, b.band ORDER BY b.age) AS place'
            ' FROM (SELECT t.id AS ticket_id, t.initiative_id, '
            + _POOL
            + ' AS pool, '
            + _BAND
            + ' AS band, row_number() OVER (ORDER BY '
            + _BAND
            + ', '
            + IN_LANE
            + ') AS age FROM tickets.tickets AS t'
            ' WHERE t.organization_id = {org} AND t.status = ANY({backlog}))'
            ' AS b) AS l LEFT JOIN jsonb_to_recordset({lanes}) AS s(pool text,'
            ' initiative_id uuid, weight float8, counter float8, since int)'
            ' ON s.pool = l.pool AND s.initiative_id'
            ' IS NOT DISTINCT FROM l.initiative_id) AS p) AS m'
        ).format(
            org=sql.Literal(self._organization_id),
            backlog=sql.Literal(list(BACKLOG)),
            lanes=sql.Literal(pg_json.Jsonb(lanes)),
        )

    async def place(self, conn: typing.Any, ticket: Row) -> Place | None:
        """Explain the place of a ticket; ``None`` when it is not in the
        backlog, or a runner has it."""
        async with conn.cursor(row_factory=rows.dict_row) as cursor:
            await cursor.execute(
                sql.SQL(
                    'SELECT q.*, i.level FROM (SELECT b.*, count(*) OVER'
                    ' (PARTITION BY b.pool, b.initiative_id'
                    ' ORDER BY b.position) AS in_lane, row_number() OVER'
                    ' (PARTITION BY b.pool ORDER BY b.position) AS in_pool'
                    ' FROM ({}) AS b'
                    ' WHERE b.band >= 0) AS q'
                    ' LEFT JOIN tickets.initiatives AS i'
                    ' ON i.id = q.initiative_id'
                    ' WHERE q.ticket_id = %s AND q.band >= 0'
                ).format(self.query()),
                (ticket['id'],),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        key = lane_key(row['initiative_id'])
        ready = self._ready(row['pool'])
        turns = self._pools.get(row['pool'])
        return Place(
            pool=row['pool'],
            position=row['in_pool'],
            place=row['in_lane'],
            critical=row['band'] == 0,
            level=row['level'] or self._weights.no_initiative,
            weight=weight(self._weights, row['level']),
            due_share=ready[key] / sum(ready.values())
            if key in ready
            else None,
            actual_share=turns.actual(key) if turns else None,
        )
