"""The claims of the PM agent (ADR 0040).

imbi-pm claims the work of the PM agent of an organization: a due wake of
one initiative, or the daily pass over all of them. It returns a result
for the claim, and Imbi marks it done. A claim with no result in
:data:`CLAIM_TIMEOUT` opens again.
"""

import datetime
import re
import typing
import uuid

import psycopg
from psycopg import rows

from imbi.api import (
    agent_refs,
    initiative_cadence,
    initiative_targets,
    initiatives,
    pm_chat,
    pm_digest,
    teams,
)
from imbi.api.preferences import availability
from imbi.api.tickets import numbers, stages, wakes
from imbi.api.tickets import store as ticket_store
from imbi.common import graph

Row = dict[str, typing.Any]

#: How often the PM agent passes over all the initiatives.
PASS_INTERVAL = datetime.timedelta(hours=24)

#: A claim with no result after this time opens again.
CLAIM_TIMEOUT = datetime.timedelta(minutes=10)

# The PM agent is on and not paused. A claim takes the reasons; a claim
# that timed out keeps the reasons that it took.
_CLAIM_WAKE: typing.LiteralString = (
    'UPDATE tickets.initiative_wakes AS w'
    ' SET claim = gen_random_uuid(), claimed_at = now(),'
    " claimed = claimed || reasons, reasons = '[]'"
    ' FROM tickets.initiatives AS i'
    ' WHERE i.id = w.initiative_id AND w.initiative_id = ('
    'SELECT x.initiative_id FROM tickets.initiative_wakes AS x'
    ' JOIN tickets.pm_agents AS p ON p.organization_id = x.organization_id'
    # A wake from before its initiative ended waits; the row goes when
    # the initiative is deleted.
    ' JOIN tickets.initiatives AS e ON e.id = x.initiative_id'
    " AND e.status = 'active'"
    ' WHERE x.organization_id = %(org)s AND p.enabled AND NOT p.paused'
    ' AND x.due_at <= now()'
    ' AND (x.claimed_at IS NULL OR x.claimed_at <= now() - %(timeout)s)'
    ' ORDER BY x.due_at LIMIT 1 FOR UPDATE OF x SKIP LOCKED)'
    ' RETURNING w.claim, w.claimed, i.id, i.key, i.name, i.guidance,'
    ' i.notes, i.level, i.target_date, i.target, i.roles, i.assignees,'
    ' i.kind, i.cadence, i.cycle, i.cycle_started_at,'
    ' i.stages, i.record_only'
)

_CLAIM_PASS: typing.LiteralString = (
    'UPDATE tickets.pm_agents'
    ' SET pass_claim = gen_random_uuid(), pass_claimed_at = now()'
    ' WHERE organization_id = %(org)s AND enabled AND NOT paused'
    ' AND (passed_at IS NULL OR passed_at <= now() - %(interval)s)'
    ' AND (pass_claimed_at IS NULL OR pass_claimed_at <= now() - %(timeout)s)'
    ' RETURNING pass_claim'
)

# ponytail: bounded facts for a wake, and no diff of a spec. Page the
# tickets, or send a diff, when these limits cut real work.
#: The most open tickets of the initiative that a wake gives.
MAX_TICKETS = 100
#: The most characters of the text of a changed document that a wake
#: gives.
MAX_DOCUMENT_TEXT = 8000
#: The most characters of the description of each open ticket.
MAX_TICKET_TEXT = 500
#: The most characters of the spec line of each open ticket.
MAX_SPEC = 200
#: The most comments, signals, and open prerequisites of each open ticket.
MAX_COMMENTS = 3
MAX_CHECKS = 10
MAX_REQUIRES = 10
#: The most characters of each comment.
MAX_COMMENT_TEXT = 1000
#: The newest proposals of the initiative that a wake gives.
MAX_PROPOSALS = 20
#: The most open questions of agents that a wake gives.
MAX_QUESTIONS = 20

#: A reason of :func:`initiatives.wake_for_document`: the document id.
_CHANGED = re.compile(r'document\.changed (\S+) v\d+')

# Only an agent can take an analysis ticket (see pm_proposals).
_ANALYSIS: typing.LiteralString = (
    "(origin_kind = '"
    + ticket_store.PM_ANALYSIS_ORIGIN
    + "') IS TRUE AS analysis"
)

# The spec of a ticket of the PM agent is a line of its description.
_OPEN_TICKETS: typing.LiteralString = (
    'SELECT short_id, title, status, assignee, agent_id, '  # noqa: S608
    "custom_fields->>'" + stages.FIELD + "' AS stage,"
    " coalesce(facts, '[]') AS facts, "
    + _ANALYSIS
    + ", left(substring(description FROM 'Spec: [^\\n]*'), %s) AS spec,"
    ' left(description, %s) AS description'
    ' FROM tickets.tickets WHERE organization_id = %s'
    " AND initiative_id = %s AND status <> 'closed'"
    ' ORDER BY created_at, id LIMIT %s'
)

# What says that a ticket is in the wrong stage: its newest comments
# that are not from agents, the last report of each of its checks, and
# the open tickets that it waits on, such as a bug.
_SIGNALS: typing.LiteralString = (
    'WITH ticket AS (SELECT id, organization_id, short_id'  # noqa: S608
    ' FROM tickets.tickets WHERE organization_id = %(org)s'
    ' AND short_id = ANY(%(tickets)s)),'
    + ticket_store.LATEST_CHECKS
    + 'SELECT t.short_id,'
    " ARRAY(SELECT jsonb_build_object('at', e.at, 'by', e.actor_id,"
    " 'from', e.payload->'from'->>%(field)s,"
    " 'to', e.payload->'to'->>%(field)s) FROM tickets.events AS e"
    " WHERE e.ticket_id = t.id AND e.type = 'custom_fields.changed'"
    " AND e.payload->'from'->>%(field)s"
    " IS DISTINCT FROM e.payload->'to'->>%(field)s ORDER BY e.seq)"
    ' AS moves,'
    " ARRAY(SELECT jsonb_build_object('at', p.created_at,"
    " 'by', p.proposed_by) FROM tickets.initiative_proposals AS p"
    ' WHERE p.organization_id = t.organization_id'
    ' AND p.initiative_id = %(initiative)s'
    " AND p.actions @> jsonb_build_array(jsonb_build_object('state',"
    " 'applied', 'ticket', t.short_id, 'action',"
    " jsonb_build_object('action', 'move_ticket')))"
    ' ORDER BY p.created_at DESC) AS proposed,'
    " ARRAY(SELECT jsonb_build_object('by', c.actor_id, 'at', c.at,"
    " 'body', left(c.payload->>'body', %(text)s)) FROM (SELECT e.*"
    ' FROM tickets.events AS e WHERE e.ticket_id = t.id'
    " AND e.type = 'turn' AND e.actor_kind NOT IN ('agent', 'subagent')"
    ' ORDER BY e.seq DESC LIMIT %(comments)s) AS c ORDER BY c.seq)'
    ' AS comments,'
    " ARRAY(SELECT jsonb_strip_nulls(jsonb_build_object('name',"
    " l.payload->'name', 'verdict', l.payload->'verdict',"
    " 'value', l.payload->'value', 'baseline', l.payload->'baseline',"
    " 'source', l.payload->'source', 'sha', l.payload->'sha',"
    " 'environment', l.payload->'environment',"
    " 'timed_out', l.payload->'timed_out', 'at', l.at))"
    ' FROM latest AS l WHERE l.ticket_id = t.id'
    ' ORDER BY l.seq DESC LIMIT %(checks)s) AS checks,'
    " ARRAY(SELECT jsonb_build_object('ticket', p.short_id,"
    " 'title', p.title, 'at', d.created_at)"
    ' FROM tickets.ticket_dependencies AS d'
    ' JOIN tickets.tickets AS p ON p.organization_id = d.organization_id'
    ' AND p.id = d.prerequisite_ticket_id'
    ' WHERE d.organization_id = t.organization_id'
    " AND d.dependent_ticket_id = t.id AND p.status <> 'closed'"
    ' ORDER BY d.created_at DESC, p.id LIMIT %(requires)s) AS requires'
    ' FROM ticket AS t'
)

_PROPOSALS: typing.LiteralString = (
    'SELECT created_at, proposed_by, actions'
    ' FROM tickets.initiative_proposals WHERE organization_id = %s'
    ' AND initiative_id = %s ORDER BY created_at DESC, id DESC LIMIT %s'
)

# The open ticket of the initiative that the most open tickets wait on
# (PRD G6), and who holds it. The count is the one that To do shows.
_BLOCKS_MOST: typing.LiteralString = (
    'SELECT short_id, title, status, assignee, agent_id, analysis,'  # noqa: S608
    ' waiting FROM (SELECT t.short_id, t.title, t.status, t.assignee,'
    ' t.agent_id, ' + _ANALYSIS + ','
    ' t.created_at, t.id, '
    + ticket_store.DEPENDENTS
    + ' AS waiting FROM tickets.tickets AS t WHERE t.organization_id = %s'
    " AND t.initiative_id = %s AND t.status <> 'closed') AS b"
    ' WHERE waiting > 0 ORDER BY waiting DESC, created_at, id LIMIT 1'
)

# The other active initiatives, for a conflict (PRD G8), each with the
# people who hold its open tickets. The ticket counts are as in
# :func:`initiatives.list_all`.
_OTHERS: typing.LiteralString = (
    'SELECT i.key, i.name, i.level, i.target_date, c.tickets,'
    ' c.open_tickets, c.people FROM tickets.initiatives AS i'
    ' CROSS JOIN LATERAL (SELECT count(*) FILTER (WHERE NOT t.hidden)'
    ' AS tickets, count(*) FILTER'
    " (WHERE t.status <> 'closed' AND NOT t.hidden) AS open_tickets,"
    ' coalesce(array_agg(DISTINCT t.assignee) FILTER (WHERE t.status'
    " <> 'closed' AND t.assignee_kind = 'person'"
    " AND t.assignee IS NOT NULL), '{}') AS people"
    ' FROM tickets.tickets AS t WHERE t.organization_id = i.organization_id'
    ' AND t.initiative_id = i.id) AS c'
    " WHERE i.organization_id = %s AND i.status = 'active' AND i.id <> %s"
    ' ORDER BY i.name, i.key'
)

# The open questions of agents that go to the PM agent (PRD H3).
_QUESTIONS: typing.LiteralString = (
    'SELECT t.short_id AS ticket, r.id, r.title, r.why, r.options'
    ' FROM tickets.requests AS r JOIN tickets.tickets AS t'
    ' ON t.id = r.ticket_id WHERE t.organization_id = %s'
    " AND t.initiative_id = %s AND r.status = 'open'"
    " AND r.kind = 'feedback' AND r.answerer_kind = 'pm'"
    ' AND (r.expires_at IS NULL OR r.expires_at > NOW())'
    ' ORDER BY r.opened_at, r.id LIMIT %s'
)

# The projects of the new tickets that a proposal still waits to make.
_WAITING_PROJECTS: typing.LiteralString = (
    "SELECT a->'action'->>'projects' AS projects"
    ' FROM tickets.initiative_proposals AS p'
    ' CROSS JOIN LATERAL jsonb_array_elements(p.actions) AS a'
    ' WHERE p.organization_id = %s AND p.initiative_id = %s'
    " AND a->>'state' = 'pending'"
    " AND a->'action'->>'action' = 'create_ticket'"
)

_NEXT_CYCLE: typing.LiteralString = (
    'UPDATE tickets.initiatives'
    ' SET cycle = cycle + 1, cycle_started_at = now()'
    ' WHERE id = %s AND cycle = %s RETURNING cycle_started_at'
)

#: The fields of the initiative of a wake from the claim.
_WAKE_KEYS = ('key', 'name', 'guidance', 'notes', 'level', 'target_date')

_CONTENT: typing.LiteralString = (
    'MATCH (d:Document {{id: {id}}}) RETURN d.content AS content'
)

# A run that commits while ``_WAKE_DONE`` waits for this row lock is not in
# the snapshot of that statement. Lock first, so its snapshot has the run.
_WAKE_LOCK: typing.LiteralString = (
    'SELECT 1 FROM tickets.initiative_wakes'
    ' WHERE organization_id = %(org)s AND claim = %(claim)s FOR UPDATE'
)

# The reasons that came after the claim stay, due again later.
_WAKE_DONE: typing.LiteralString = (
    'UPDATE tickets.initiative_wakes AS w'
    " SET claim = NULL, claimed_at = NULL, claimed = '[]',"
    # Due now when a run came during the claim.
    ' due_at = CASE WHEN EXISTS (SELECT 1 FROM tickets.pm_messages AS m'
    ' WHERE m.organization_id = w.organization_id'
    ' AND m.initiative_id = w.initiative_id'
    " AND m.kind = 'person' AND NOT m.answered"
    ' AND m.claim IS DISTINCT FROM %(claim)s)'
    ' THEN now() ELSE now() + %(delay)s END'
    ' WHERE organization_id = %(org)s AND claim = %(claim)s'
    ' RETURNING initiative_id'
)

_PASS_DONE: typing.LiteralString = (
    'UPDATE tickets.pm_agents'
    ' SET passed_at = now(), pass_claim = NULL, pass_claimed_at = NULL'
    ' WHERE organization_id = %(org)s AND pass_claim = %(claim)s'
)


async def claim(db: graph.Graph, org_id: str) -> Row | None:
    """Claim the next work of the PM agent of the organization: the
    oldest due wake, else the daily pass. None: no work, or the PM agent
    is off or paused."""
    params = {
        'org': org_id,
        'timeout': CLAIM_TIMEOUT,
        'interval': PASS_INTERVAL,
    }
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(_CLAIM_WAKE, params)
        wake = await cursor.fetchone()
        claimed = None
        if wake is None:
            await cursor.execute(_CLAIM_PASS, params)
            claimed = await cursor.fetchone()
    # Read the documents after the claim commits and gives its connection
    # back to the pool.
    if wake is not None:
        return await _wake(db, org_id, wake)
    if claimed is None:
        return None
    return {
        'id': claimed['pass_claim'],
        'kind': 'pass',
        'initiative': None,
        'reasons': [],
        'initiatives': [
            i
            for i in await initiatives.list_all(db, org_id)
            if i['status'] == 'active'
        ],
    }


def name_agents(holders: list[Row], slugs: dict[str, str]) -> None:
    """Set the ``assignee`` of each agent ticket in ``holders`` to the
    slug of its agent, as the actions name an agent. ``agent_id`` stays.
    An agent that is not in ``slugs`` keeps its id."""
    for row in holders:
        if row['agent_id']:
            row['assignee'] = slugs.get(row['agent_id'], row['agent_id'])


async def _documents(db: graph.Graph, wake: Row) -> list[Row]:
    """The documents of the initiative. A document that a reason of the
    wake names as changed also has its text."""
    found = await initiatives.documents(db, wake['id'])
    changed = {
        match[1]
        for reason in wake['claimed']
        if (match := _CHANGED.match(reason))
    }
    for document in found:
        if document['id'] in changed:
            records = await db.execute(
                _CONTENT, {'id': document['id']}, ['content']
            )
            content = (
                graph.parse_agtype(records[0]['content']) if records else None
            )
            document['text'] = str(content or '')[:MAX_DOCUMENT_TEXT]
    return found


async def _wake(db: graph.Graph, org_id: str, wake: Row) -> Row:
    """The facts of a wake. The SQL reads share one connection; the graph
    reads come after it goes back to the pool."""
    initiative_id = wake['id']
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(
            _OPEN_TICKETS,
            (MAX_SPEC, MAX_TICKET_TEXT, org_id, initiative_id, MAX_TICKETS),
        )
        open_tickets = await cursor.fetchall()
        await cursor.execute(
            _PROPOSALS, (org_id, initiative_id, MAX_PROPOSALS)
        )
        proposals = await cursor.fetchall()
        await _add_signals(
            cursor, org_id, initiative_id, open_tickets, wake['stages']
        )
        await cursor.execute(_BLOCKS_MOST, (org_id, initiative_id))
        blocks_most = await cursor.fetchone()
        await cursor.execute(_OTHERS, (org_id, initiative_id))
        others = await cursor.fetchall()
        await cursor.execute(
            _QUESTIONS, (org_id, initiative_id, MAX_QUESTIONS + 1)
        )
        questions = await cursor.fetchall()
        if len(questions) > MAX_QUESTIONS:
            # The claim took the reasons: the questions after these need
            # a wake of their own.
            questions = questions[:MAX_QUESTIONS]
            await wakes.wake(conn, org_id, initiative_id, 'request.opened')
        pools = await numbers.pool_shares(
            conn, org_id, initiative_id, pm_digest.DAYS
        )
        await pm_chat.take(conn, org_id, initiative_id, wake['claim'])
        holders = [*open_tickets, *([blocks_most] if blocks_most else [])]
        people = await availability.of(
            conn,
            [
                *wake['roles'].values(),
                *wake['assignees'].get('people', []),
                *(r['assignee'] for r in holders if not r['agent_id']),
                *(p for other in others for p in other['people']),
            ],
        )
    name_agents(
        holders,
        await agent_refs.slugs_by_id(
            db, org_id, {r['agent_id'] for r in holders if r['agent_id']}
        ),
    )
    await numbers.name_pools(db, org_id, pools)
    return {
        'id': wake['claim'],
        'kind': 'wake',
        'initiative': {
            **{k: wake[k] for k in _WAKE_KEYS},
            'documents': await _documents(db, wake),
            'stages': await _stages(db, org_id, wake),
            'tickets': open_tickets,
            'proposals': [_proposal(p) for p in proposals],
            # A pool is ``agents``, ``team:<slug>``, or ``people`` for
            # person tickets with no team or a deleted team (PRD G4).
            # The prefix keeps a team with the slug ``agents`` apart.
            'shares': [{**p, 'pool': _pool_name(p)} for p in pools],
            'blocks_most': blocks_most,
            'questions': questions,
            'people': people,
            'coverage': await _coverage(db, org_id, wake),
            'messages': [
                {**m, 'waiting': m['claim'] == wake['claim']}
                for m in await pm_chat.recent(
                    db,
                    org_id,
                    initiative_id,
                    pm_chat.MAX_CLAIMED,
                    wake['claim'],
                )
                if m['kind'] != 'error'
            ],
            **await _clock(db, org_id, wake),
        },
        'reasons': wake['claimed'],
        'initiatives': others,
    }


def _proposal(proposal: Row) -> Row:
    """What the PM agent proposed, and what became of each action."""
    return {
        'at': proposal['created_at'],
        'actions': [
            {
                **{
                    k: item['action'].get(k)
                    for k in ('action', 'title', 'from_stage', 'stage')
                },
                # A new ticket has its id only after Imbi makes it.
                'ticket': item['action'].get('ticket') or item['ticket'],
                'state': item['state'],
                'why': item['reason'],
            }
            for item in proposal['actions']
        ],
    }


def _sent_back(
    moves: list[Row], table: list[Row], proposed: list[Row]
) -> datetime.datetime | None:
    """When the ticket last went back to an earlier stage. For a move of
    the PM agent, the time of its proposal (``proposed``, newest first):
    it did not see a comment that came while the proposal waited for a
    person."""
    back = next(
        (
            m
            for m in reversed(moves)
            if 0
            <= stages.index(table, m['to'])
            < stages.index(table, m['from'])
        ),
        None,
    )
    if back is None:
        return None
    at = datetime.datetime.fromisoformat(back['at'])
    times = (
        datetime.datetime.fromisoformat(p['at'])
        for p in proposed
        if p['by'] == back['by']
    )
    return next((time for time in times if time <= at), at)


async def _add_signals(
    cursor: psycopg.AsyncCursor[Row],
    org_id: str,
    initiative_id: uuid.UUID,
    open_tickets: list[Row],
    table: list[Row],
) -> None:
    """Add when it last went back (``sent_back_at``), the ``comments``,
    the ``checks``, and the open prerequisites (``requires``) to each
    ticket."""
    await cursor.execute(
        _SIGNALS,
        {
            'org': org_id,
            'tickets': [row['short_id'] for row in open_tickets],
            'initiative': initiative_id,
            'field': stages.FIELD,
            'text': MAX_COMMENT_TEXT,
            'comments': MAX_COMMENTS,
            'checks': MAX_CHECKS,
            'requires': MAX_REQUIRES,
        },
    )
    found = {row.pop('short_id'): row for row in await cursor.fetchall()}
    for row in open_tickets:
        signals = found.get(row['short_id'], {})
        moves = signals.pop('moves', [])
        proposed = signals.pop('proposed', [])
        row.update(signals, sent_back_at=_sent_back(moves, table, proposed))


async def _stages(db: graph.Graph, org_id: str, wake: Row) -> list[Row]:
    """The process of the initiative, with slugs for the agents and the
    teams. Empty when Imbi does not enforce one."""
    if wake['record_only']:
        return []
    table: list[Row] = wake['stages']
    # Only a decision has an approver.
    parts = [s['holder'] for s in table] + [
        s['approver'] for s in table if s.get('approver')
    ]
    agents = await agent_refs.slugs_by_id(
        db, org_id, {p['agent'] for p in parts if p.get('agent')}
    )
    owners = await teams.by_id(
        db, org_id, sorted({p['team'] for p in parts if p.get('team')})
    )

    def _names(part: Row | None) -> Row:
        named = {k: v for k, v in (part or {}).items() if v}
        if agent := named.get('agent'):
            named['agent'] = agents.get(agent, agent)
        if team := named.get('team'):
            named['team'] = owners.get(team, {}).get('slug', team)
        return named

    return [
        {
            'stage': s['stage'],
            'exit': s['exit'],
            'fact': stages.fact_key(s),
            'holder': _names(s['holder']),
            'approver': _names(s.get('approver')),
            'gate': stages.is_gate(s),
            'on_no': s.get('on_no'),
        }
        for s in table
    ]


async def _coverage(db: graph.Graph, org_id: str, wake: Row) -> Row | None:
    """The coverage of the target, with the covered projects that have no
    ticket yet (PRD K3). A stream whose target repeats starts its next
    cycle here when no project waits or has an open ticket. None: no
    target."""
    if not (target := wake['target']):
        return None
    found = await initiative_targets.coverage(
        db, org_id, wake['id'], target, initiative_targets.since(wake)
    )
    if (
        target.get('repeat')
        and wake['kind'] == 'stream'
        and found['projects']
        # A ticket that closed and not as done counts too: else one
        # cancelled ticket stops the repeat.
        and all(p['state'] in ('done', 'closed') for p in found['projects'])
    ):
        async with (
            db.pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(_NEXT_CYCLE, (wake['id'], wake['cycle']))
            started = await cursor.fetchone()
        if started:
            found = await initiative_targets.coverage(
                db,
                org_id,
                wake['id'],
                target,
                started['cycle_started_at'],
            )
    projects = found.pop('projects')
    waiting: set[str] = set()
    if wake['cadence']:
        # Else the next period proposes the same project again.
        async with (
            db.pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(_WAITING_PROJECTS, (org_id, wake['id']))
            waiting = {
                slug.strip()
                for row in await cursor.fetchall()
                for slug in (row['projects'] or '').split(',')
            }
    no_ticket = [
        {key: p[key] for key in ('slug', 'name', 'type')}
        for p in projects
        if p['state'] == 'none' and p['slug'] not in waiting
    ]
    return {**found, 'no_ticket': no_ticket[:MAX_TICKETS]}


async def _clock(db: graph.Graph, org_id: str, wake: Row) -> Row:
    """The time now, and what is left of the cadence."""
    now = datetime.datetime.now(datetime.UTC)
    if not (cadence := wake['cadence']):
        return {'now': now, 'cadence': None}
    async with db.pool.connection() as conn:
        used = await initiative_cadence.used(
            conn, org_id, wake['id'], cadence, now
        )
    _, next_period = initiative_cadence.period(cadence, now)
    return {
        'now': now.astimezone(next_period.tzinfo),
        'cadence': {**cadence, 'used': used, 'next_period': next_period},
    }


class Done(typing.NamedTuple):
    """A claim that is done."""

    #: The initiative of a wake. None: the daily pass.
    initiative_id: uuid.UUID | None


async def done(
    conn: psycopg.AsyncConnection[typing.Any],
    org_id: str,
    claim_id: uuid.UUID,
) -> Done | None:
    """Mark a claim done, in the transaction of ``conn``. None: the
    organization has no such open claim."""
    params = {'org': org_id, 'claim': claim_id, 'delay': wakes.DELAY}
    await conn.execute(_WAKE_LOCK, params)
    cursor = await conn.execute(_WAKE_DONE, params)
    if (row := await cursor.fetchone()) is not None:
        await conn.execute(
            'DELETE FROM tickets.initiative_wakes'
            " WHERE initiative_id = %s AND reasons = '[]'",
            (row[0],),
        )
        return Done(row[0])
    cursor = await conn.execute(_PASS_DONE, params)
    return Done(None) if cursor.rowcount == 1 else None


def _pool_name(share: dict[str, typing.Any]) -> str:
    """The name of the pool of ``share`` in the wake."""
    if share['team']:
        return f'team:{share["team"]["slug"]}'
    return 'agents' if share['pool'] == 'agents' else 'people'
