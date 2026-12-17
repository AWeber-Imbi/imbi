"""The order of the tickets that have not started (ADR 0038).

A **pool** is the workers that take tickets from the same line: all the
agents of an organization, or the people of one team. The tickets of one
initiative in one pool are a **lane**. :mod:`.shares` decides which lane
goes next, and the rank decides the order in a lane.

The functions take the connection of the caller, so that a start and the
counters that it changes commit together.
"""

import datetime
import json
import typing
import uuid
from collections import abc

from psycopg import rows, sql
from psycopg.types import json as pg_json

from imbi.api.tickets import shares
from imbi.common import graph, models, settings

#: The pool of all the agents of an organization.
AGENTS = 'agents'

#: The statuses of a ticket that has not started (ADR 0028).
BACKLOG: tuple[typing.Literal['held', 'queued', 'open'], ...] = (
    'held',
    'queued',
    'open',
)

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
#: ``queued`` until the runner opens its session. A person ticket can have
#: the chain of an agent that worked it before.
CLAIMED: typing.LiteralString = (
    "t.assignee_kind = 'agent' AND"
    ' EXISTS (SELECT 1 FROM harness.chains AS c'
    ' WHERE c.root_ticket_id = COALESCE(t.chain_id, t.id)'
    " AND c.state <> 'queued')"
)

#: The band of ticket ``t``: claimed tickets are first. Critical tickets
#: go before the lanes take turns. Held tickets, and those whose agent
#: is in ``{disabled}``, go after, because they cannot start.
_BAND: typing.LiteralString = (
    'CASE WHEN '
    + CLAIMED
    + " THEN -1 WHEN t.status = 'held' OR t.agent_id = ANY({disabled})"
    ' THEN 2'
    " WHEN t.priority = 'urgent' THEN 0 ELSE 1 END"
)


#: Put the counters of the agents back to zero where nothing waits, as
#: :class:`.shares.Turns` does.
RESET: typing.LiteralString = (
    "UPDATE tickets.share_pools SET state = '{}'"  # noqa: S608
    " WHERE pool = 'agents' AND state->'waiting' <> '{}'"
    ' AND NOT EXISTS (SELECT 1 FROM tickets.tickets AS t'
    ' WHERE t.organization_id = share_pools.organization_id'
    " AND t.status = 'queued' AND NOT (" + CLAIMED + '))'
)

#: The days that the actual share covers, when nothing else is asked.
SHARE_DAYS = 30

#: The weight of each lane that has a ready ticket, by its key.
type Lanes = dict[str, float]


class Place(typing.NamedTuple):
    """Why a ticket is where it is in its pool (PRD D6)."""

    pool: str
    #: The place in the pool, from 1, of the tickets that still wait: a
    #: ticket that a runner has does not count, but the list shows it.
    position: int
    #: The place among the tickets of the same initiative, from 1.
    place: int
    critical: bool
    level: Level
    weight: float
    due_share: float | None
    actual_share: float | None


def team_pool(team_id: str | None) -> str:
    """The pool of the people of a team, as :data:`_POOL` gives it."""
    return f'team:{team_id or ""}'


def team_of(pool: str) -> str | None:
    """The id of the team of ``pool``, if it has one."""
    return pool.removeprefix('team:') or None if pool != AGENTS else None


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
        str(graph.parse_agtype(id_)): graph.parse_agtype(stored)
        for id_, stored in await cursor.fetchall()
    }
    return {
        id_: models.InitiativeWeights.model_validate(found.get(id_) or {})
        for id_ in organization_ids
    }


async def _disabled_agents(
    conn: typing.Any, organization_id: str
) -> list[str]:
    """The agents of the organization that take no work now."""
    cursor = await conn.execute(
        sql.SQL(
            "SELECT {id} FROM {table} WHERE {org} = %s AND {enabled} = 'false'"
        ).format(
            id=_property('id'),
            org=_property('org_id'),
            enabled=_property('enabled'),
            table=sql.Identifier(settings.Postgres().graph_name, 'Agent'),
        ),
        (json.dumps(organization_id),),
    )
    return [str(graph.parse_agtype(row[0])) for row in await cursor.fetchall()]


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


async def record(conn: typing.Any, pool: str, ticket: Row) -> None:
    """Keep a start that :meth:`.shares.Turns.start` counted, for the
    share over time."""
    await conn.execute(
        'INSERT INTO tickets.starts'
        ' (ticket_id, organization_id, pool, initiative_id)'
        ' VALUES (%s, %s, %s, %s)',
        (
            ticket['id'],
            ticket['organization_id'],
            pool,
            ticket['initiative_id'],
        ),
    )


async def undo(conn: typing.Any, ticket: Row, counted: float) -> None:
    """Take back the last start of an agent ticket, which counted with
    the weight ``counted``: the worker did not get it."""
    organization_id = ticket['organization_id']
    turns = (await load(conn, [organization_id], AGENTS))[organization_id]
    turns.undo(lane_key(ticket['initiative_id']), counted)
    await save(conn, organization_id, AGENTS, turns, started=False)
    await conn.execute(
        'DELETE FROM tickets.starts WHERE ticket_id = %s'
        ' AND started_at = (SELECT max(started_at) FROM tickets.starts'
        ' WHERE ticket_id = %s)',
        (ticket['id'], ticket['id']),
    )


def since(days: int) -> datetime.datetime:
    """The start of the first of the last ``days`` days, with today."""
    today = datetime.datetime.now(datetime.UTC).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return today - datetime.timedelta(days=days - 1)


async def starts(
    conn: typing.Any, organization_id: str, pool: str, days: int = SHARE_DAYS
) -> dict[str, int]:
    """The starts of each lane of ``pool``, by its key."""
    cursor = await conn.execute(
        'SELECT initiative_id, count(*) FROM tickets.starts'
        ' WHERE organization_id = %s AND pool = %s AND started_at >= %s'
        ' GROUP BY initiative_id',
        (organization_id, pool, since(days)),
    )
    return {lane_key(id_): count for id_, count in await cursor.fetchall()}


async def _lanes(
    conn: typing.Any,
    organization_id: str,
    weights: models.InitiativeWeights,
    *,
    disabled: abc.Sequence[str] = (),
    without: uuid.UUID | None = None,
    people_only: bool = False,
) -> dict[str, Lanes]:
    """The lanes of each pool that have a ticket that can start and is
    not Critical, the longest wait first: band 1 of :data:`_BAND`. The
    ticket ``without`` does not count."""
    cursor = await conn.execute(
        'SELECT s.pool, s.initiative_id, i.level FROM (SELECT '  # noqa: S608
        + _POOL
        + ' AS pool, t.initiative_id, min(t.created_at) AS since'
        ' FROM tickets.tickets AS t WHERE t.organization_id = %s'
        " AND t.status = ANY('{queued,open}') AND t.priority <> 'urgent'"
        ' AND t.id IS DISTINCT FROM %s'
        " AND (NOT %s OR t.assignee_kind = 'person')"
        ' AND (t.agent_id = ANY(%s)) IS NOT TRUE AND NOT ('
        + CLAIMED
        + ') GROUP BY 1, 2) AS s'
        ' LEFT JOIN tickets.initiatives AS i ON i.id = s.initiative_id'
        ' ORDER BY s.since, s.initiative_id',
        (organization_id, without, people_only, list(disabled)),
    )
    lanes: dict[str, Lanes] = {}
    for pool, initiative_id, level in await cursor.fetchall():
        lanes.setdefault(pool, {})[lane_key(initiative_id)] = weight(
            weights, level
        )
    return lanes


#: The initiative level of a ticket, and whether a person started the
#: ticket before, in its current period.
_PERSON_START: typing.LiteralString = (
    'SELECT i.level, EXISTS (SELECT 1 FROM tickets.events AS e'
    " WHERE e.ticket_id = t.id AND e.type = 'state.changed'"
    " AND e.payload->>'to' = 'in_progress'"
    " AND e.at >= coalesce(t.period_started_at, '-infinity'))"
    ' FROM tickets.tickets AS t'
    ' LEFT JOIN tickets.initiatives AS i ON i.id = t.initiative_id'
    ' WHERE t.id = %s'
)


async def start(conn: typing.Any, ticket: Row) -> None:
    """Count the start of a person ticket, before its status changes. Only
    the first start counts, and a Critical ticket does not use the share
    of its initiative."""
    if ticket['priority'] == 'urgent':
        return
    cursor = await conn.execute(_PERSON_START, (ticket['id'],))
    level, started = await cursor.fetchone()
    if started:
        return
    organization_id = ticket['organization_id']
    pool = team_pool(ticket['team_id'])
    weights = (await organization_weights(conn, [organization_id]))[
        organization_id
    ]
    turns = (await load(conn, [organization_id], pool))[organization_id]
    # The lanes that still wait after the start.
    waiting = (
        await _lanes(conn, organization_id, weights, without=ticket['id'])
    ).get(pool, {})
    key = lane_key(ticket['initiative_id'])
    turns.ready({key: weight(weights, level)} | waiting)
    turns.start(key, weight(weights, level))
    if not waiting:
        turns.ready({})
    await save(conn, organization_id, pool, turns, started=True)
    await record(conn, pool, ticket)


class Backlog:
    """The order of the backlog of an organization now."""

    def __init__(
        self,
        organization_id: str,
        weights: models.InitiativeWeights,
        disabled: list[str],
        lanes: dict[str, Lanes],
        pools: dict[str, shares.Turns],
        people_only: bool = False,
    ) -> None:
        self._organization_id = organization_id
        self._weights = weights
        self._disabled = disabled
        self._lanes = lanes
        self._pools = pools
        self._people_only = people_only

    @classmethod
    async def read(
        cls,
        conn: typing.Any,
        organization_id: str,
        *,
        people_only: bool = False,
    ) -> typing.Self:
        """Read the counters, and let each lane join that has ready work
        since the last start. Nothing is stored. ``people_only`` leaves
        out the agents, which are a pool of their own."""
        weights = (await organization_weights(conn, [organization_id]))[
            organization_id
        ]
        disabled = (
            []
            if people_only
            else await _disabled_agents(conn, organization_id)
        )
        cursor = await conn.execute(
            'SELECT pool, state FROM tickets.share_pools'
            ' WHERE organization_id = %s',
            (organization_id,),
        )
        pools = {
            pool: shares.Turns(state)
            for pool, state in await cursor.fetchall()
        }
        lanes = await _lanes(
            conn,
            organization_id,
            weights,
            disabled=disabled,
            people_only=people_only,
        )
        for pool, ready in lanes.items():
            pools.setdefault(pool, shares.Turns()).ready(ready)
        return cls(
            organization_id, weights, disabled, lanes, pools, people_only
        )

    @property
    def pools(self) -> abc.Iterable[str]:
        """The pools that have ready work."""
        return self._lanes

    def due(self, pool: str) -> dict[str, float]:
        """The part of the starts of ``pool`` that each lane with ready
        work must get, by its key."""
        ready = self._lanes.get(pool, {})
        total = sum(ready.values())
        return {key: w / total for key, w in ready.items()}

    def query(self) -> sql.Composed:
        """A query that gives each backlog ticket its ``turn`` in the
        organization, and its ``pool``, ``initiative_id``, ``band``, and
        ``position`` in the pool.

        Each pool has its own order. ``turn`` merges the pools by rank:
        the pools do not compete, so a list of more than one pool can keep
        the order that people gave it.
        """
        lanes = [
            {
                'pool': pool,
                'initiative_id': key or None,
                'weight': lane_weight,
                'counter': self._pools[pool].counter(key),
                'since': self._pools[pool].since(key),
            }
            for pool, ready in self._lanes.items()
            for key, lane_weight in ready.items()
        ]
        return sql.SQL(
            'SELECT m.*, row_number() OVER (ORDER BY m.merge, m.position)'  # noqa: S608
            ' AS turn FROM (SELECT p.*, max(p.age) OVER (PARTITION BY p.pool'
            ' ORDER BY p.position) AS merge FROM (SELECT l.*,'
            ' row_number() OVER (PARTITION BY l.pool ORDER BY l.band,'
            # Round, because equal sums can differ in the last bit.
            ' round((s.counter + (l.place - 1) / s.weight)::numeric, 9),'
            # Equal: the lane that started least recently goes first.
            ' CASE WHEN l.place > 1 THEN -1 / s.weight END NULLS FIRST,'
            # Of two equal weights, the one with fewer starts before.
            ' CASE WHEN l.band = 1 THEN l.place END,'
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
            ' WHERE t.organization_id = {org} AND t.status = ANY({backlog})'
            " AND (NOT {people_only} OR t.assignee_kind = 'person'))"
            ' AS b) AS l LEFT JOIN jsonb_to_recordset({lanes}) AS s(pool text,'
            ' initiative_id uuid, weight float8, counter float8, since int)'
            # Only these tickets take turns.
            ' ON l.band = 1 AND s.pool = l.pool AND s.initiative_id'
            ' IS NOT DISTINCT FROM l.initiative_id) AS p) AS m'
        ).format(
            org=sql.Literal(self._organization_id),
            backlog=sql.Literal(list(BACKLOG)),
            lanes=sql.Literal(pg_json.Jsonb(lanes)),
            disabled=sql.Literal(self._disabled),
            people_only=sql.Literal(self._people_only),
        )

    async def place(
        self, conn: typing.Any, ticket_id: uuid.UUID
    ) -> Place | None:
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
                    ' WHERE q.ticket_id = %s'
                ).format(self.query()),
                (ticket_id,),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        key = lane_key(row['initiative_id'])
        started = await starts(conn, self._organization_id, row['pool'])
        return Place(
            pool=row['pool'],
            position=row['in_pool'],
            place=row['in_lane'],
            critical=row['band'] == 0,
            level=row['level'] or self._weights.no_initiative,
            weight=weight(self._weights, row['level']),
            due_share=self.due(row['pool']).get(key),
            actual_share=started.get(key, 0) / sum(started.values())
            if started
            else None,
        )
