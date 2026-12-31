"""The proposals of the PM agent (ADR 0040).

imbi-pm sends the actions of a claim with its done call. Imbi checks each
action against the limits on agents (PRD section H), and stores the
proposal. It applies the proposal at once when the initiative has no
approver and propose only is off, or when the initiative has
auto-approve on. Else the proposal waits for a person,
who can clear single actions before they accept it. The rows are the
decision log of the PM agent (PRD H8, O4).

The PM agent acts under the identity of the service account of imbi-pm,
never as a person (PRD M5). A ticket that a proposal makes does not wake
the PM agent.
"""

import contextlib
import dataclasses
import datetime
import decimal
import hashlib
import json
import logging
import re
import typing
import uuid
from collections import abc

import fastapi
import psycopg
import pydantic
from psycopg import rows
from psycopg.types import json as pg_json

from imbi.api import (
    agent_requests,
    clickhouse_orgs,
    initiative_cadence,
    initiatives,
    pm_chat,
    pm_claims,
    pm_events,
    teams,
    tickets,
)
from imbi.api.endpoints import tickets as tickets_api
from imbi.api.preferences import availability
from imbi.api.tickets import stages, wakes
from imbi.api.tickets import store as ticket_store
from imbi.common import graph, relational

LOGGER = logging.getLogger(__name__)

type Row = dict[str, typing.Any]
type Conn = psycopg.AsyncConnection[typing.Any]

Kind = typing.Literal[
    'create_ticket',
    'create_analysis_ticket',
    'change_ticket',
    'move_ticket',
    'ask_person',
    'close_ticket',
    'rank_ticket',
    'answer_request',
    'state_conflict',
    'recommend_level',
]

#: The actions of the PM agent. Imbi applies each one except
#: ``recommend_level``, which it only records for a person (PRD H1).
KINDS = typing.get_args(Kind)

#: The role of the initiative that owns the tickets of the PM agent (PRD
#: H9). With nobody in it, the person who made the initiative owns them.
OWNER_ROLE = 'product-owner'

#: A prerequisite that is an earlier action of the same proposal: ``#1``
#: is the first action.
_ACTION_REF = re.compile(r'#(\d+)')


class ClaimNotOpen(LookupError):
    """The organization has no such open claim."""


class NotPending(ValueError):
    """A person decided the proposal already."""


class _Failed(Exception):
    """An action that Imbi could not apply. The argument is why."""


#: Why Imbi refuses a ``create_ticket`` action, at record and at apply.
WAITS_ON = 'The initiative waits on another initiative'

#: Why Imbi refuses agent work at the spending cap (PRD H6).
CAP_REACHED = 'The initiative is at its spending cap'

#: Why Imbi refuses a ticket over the ticket limit (PRD H7).
LIMIT_REACHED = 'The PM agent has its limit of open tickets here'


def _split(value: str) -> list[str]:
    return [part for part in (p.strip() for p in value.split(',')) if part]


_NewTicketKind = typing.Literal['create_ticket', 'create_analysis_ticket']
_NEW_TICKET_KINDS = typing.get_args(_NewTicketKind)


class NewTicket(pydantic.BaseModel):
    """A ``create_ticket`` or ``create_analysis_ticket`` action (PRD F5).
    Other fields are refused: the PM agent does not set the owner, an
    approval, or a gate."""

    model_config = pydantic.ConfigDict(extra='forbid')

    action: _NewTicketKind
    title: str = pydantic.Field(min_length=1, max_length=200)
    description: str = pydantic.Field(
        min_length=1, max_length=tickets_api.MAX_TEXT_LENGTH
    )
    #: The email of a person, or the slug of an agent. None: the team
    #: that owns the projects (PRD F8).
    assignee: str | None = None
    #: The slugs of the projects, with commas between them.
    projects: str = ''
    #: The short ids of tickets, or ``#n`` for action n of the proposal,
    #: with commas between them.
    prerequisites: str = ''
    #: The stage of the process that the ticket starts in. None: the
    #: first one. :func:`.stages.check_pm_move` has the limits.
    stage: str | None = pydantic.Field(default=None, max_length=50)
    #: The spec that the ticket serves: the id of a document of the
    #: initiative, its version, and the part of it.
    document: str | None = None
    version: int | None = None
    part: str | None = None
    reason: str = pydantic.Field(min_length=1, max_length=4000)

    @pydantic.field_validator('assignee', 'stage', 'document', 'part')
    @classmethod
    def _blank(cls, value: str | None) -> str | None:
        return (value or '').strip() or None


def _short_id(value: str) -> str:
    return value.strip().upper()


ShortId = typing.Annotated[
    str,
    pydantic.StringConstraints(min_length=1, max_length=50),
    pydantic.AfterValidator(_short_id),
]


class _TicketAction(pydantic.BaseModel):
    """An action on a ticket of the initiative. Other fields are
    refused."""

    model_config = pydantic.ConfigDict(extra='forbid')

    ticket: ShortId
    reason: str = pydantic.Field(min_length=1, max_length=4000)


class TicketChange(_TicketAction):
    """A ``change_ticket`` action (PRD F7): only the fields that a person
    changes through the ticket routes."""

    action: typing.Literal['change_ticket']
    title: str | None = pydantic.Field(
        default=None, min_length=1, max_length=200
    )
    description: str | None = pydantic.Field(
        default=None, min_length=1, max_length=tickets_api.MAX_TEXT_LENGTH
    )
    #: The email of a person, or the slug of an agent.
    assignee: str | None = None
    #: The short ids of the prerequisites to add, with commas between
    #: them. ponytail: the PM agent only adds prerequisites; a remove
    #: is a new field when it needs one.
    prerequisites: typing.Annotated[
        list[ShortId],
        pydantic.BeforeValidator(
            lambda v: _split(v) if isinstance(v, str) else v
        ),
    ] = []

    @pydantic.field_validator('title', 'description')
    @classmethod
    def _text(cls, value: str | None) -> str | None:
        """A sent text is not blank, as in the ticket route. None: no
        change."""
        return None if value is None else tickets_api.not_blank(value)

    @pydantic.model_validator(mode='after')
    def _some(self) -> typing.Self:
        if not (
            self.title
            or self.description
            or self.assignee
            or self.prerequisites
        ):
            raise ValueError('a change needs a field to change')
        return self


class TicketMove(_TicketAction):
    """A ``move_ticket`` action: the ticket goes to another stage of the
    process of the initiative, and to who holds that stage. The reason is
    the note of the hand-off. :func:`.stages.check_pm_move` has the
    limits."""

    action: typing.Literal['move_ticket']
    #: The stage that the PM agent saw. Imbi refuses the move when the
    #: ticket is in another one now.
    from_stage: str = pydantic.Field(min_length=1, max_length=50)
    stage: str = pydantic.Field(min_length=1, max_length=50)


class PersonQuestion(_TicketAction):
    """An ``ask_person`` action: a question to the people on the ticket,
    as a comment. The person who holds the ticket also gets it as the
    note of the ticket, in their To do."""

    action: typing.Literal['ask_person']
    question: str = pydantic.Field(min_length=1, max_length=2000)

    @pydantic.field_validator('question')
    @classmethod
    def _text(cls, value: str) -> str:
        return tickets_api.not_blank(value)


class TicketClose(_TicketAction):
    """A ``close_ticket`` action."""

    action: typing.Literal['close_ticket']


class TicketRank(_TicketAction):
    """A ``rank_ticket`` action (PRD H2): the ticket goes right after
    ``after``, or first."""

    action: typing.Literal['rank_ticket']
    after: ShortId | None = None

    @pydantic.field_validator('after', mode='before')
    @classmethod
    def _blank(cls, value: object) -> object:
        """A blank short id means first. Other types fail."""
        if isinstance(value, str):
            return value.strip() or None
        return value


class RequestAnswer(_TicketAction):
    """An ``answer_request`` action (PRD H3): the answer to a question
    of an agent on a ticket of the initiative that goes to the PM agent.
    The PM agent cannot answer an approval request."""

    action: typing.Literal['answer_request']
    request: uuid.UUID
    answer: str | None = pydantic.Field(
        default=None, min_length=1, max_length=tickets_api.MAX_TEXT_LENGTH
    )
    #: The facts do not answer it: the person on the ticket answers.
    to_person: bool = False

    @pydantic.model_validator(mode='after')
    def _one(self) -> typing.Self:
        if (self.answer is None) == (not self.to_person):
            raise ValueError('give an answer, or to_person, not both')
        return self


class Conflict(pydantic.BaseModel):
    """A ``state_conflict`` action (PRD G8): this initiative and
    ``other`` need the same person or project, and one goes first. When
    Imbi applies it, both initiatives record it. The order of work does
    not change: the levels and the shares make it."""

    model_config = pydantic.ConfigDict(extra='forbid')

    action: typing.Literal['state_conflict']
    #: The key of the other initiative.
    other: ShortId
    #: The key of the initiative that goes first: this one or ``other``.
    first: ShortId
    #: The email of the person, or the slug of the project, that both
    #: need.
    need: str = pydantic.Field(min_length=1, max_length=320)
    #: The effect on the target date of each initiative.
    effect: str = pydantic.Field(min_length=1, max_length=4000)
    reason: str = pydantic.Field(min_length=1, max_length=4000)


class LevelRecommendation(pydantic.BaseModel):
    """A ``recommend_level`` action (PRD H1). Imbi never applies it."""

    model_config = pydantic.ConfigDict(extra='forbid')

    action: typing.Literal['recommend_level']
    level: typing.Literal['low', 'medium', 'high']
    reason: str = pydantic.Field(min_length=1, max_length=4000)


type Action = (
    NewTicket
    | TicketChange
    | TicketMove
    | PersonQuestion
    | TicketClose
    | TicketRank
    | RequestAnswer
    | Conflict
    | LevelRecommendation
)

_ACTIONS: pydantic.TypeAdapter[Action] = pydantic.TypeAdapter(
    typing.Annotated[Action, pydantic.Field(discriminator='action')]
)


def _tickets_named(action: Action) -> set[str]:
    """The short ids of the tickets that a ticket action names, to look
    up."""
    if isinstance(action, NewTicket | Conflict | LevelRecommendation):
        return set()
    after = getattr(action, 'after', None)
    prerequisites = getattr(action, 'prerequisites', [])
    return {action.ticket, *prerequisites, *([after] if after else [])}


def _parse(
    action: Row, initiative: Row | None
) -> tuple[Action | None, str | None]:
    """The action as its model, or why Imbi refuses it before it looks
    at any ticket."""
    kind = str(action.get('action'))
    if kind not in KINDS:
        return None, (
            f'{kind!r} is not an action of the PM agent. It cannot change '
            'an approval or a limit, pass a gate, answer a request, or act '
            'as a person (PRD section H)'
        )
    if initiative is None:
        return None, (
            'The daily pass proposes nothing: a wake of one initiative does'
        )
    try:
        return _ACTIONS.validate_python(action), None
    except pydantic.ValidationError as e:
        return None, '; '.join(
            f'{".".join(map(str, error["loc"]))}: {error["msg"]}'
            for error in e.errors(include_url=False)
        )


def _refusal(
    new: Action,
    initiative: Row,
    named: dict[str, Row],
    others: dict[str, Row],
    off: dict[str, str],
) -> str | None:
    """Why Imbi refuses the parsed action, or None. ``named`` maps the
    short ids of the tickets of the initiative that the actions name to
    their rows, ``others`` the keys of the other active initiatives
    that they name to their rows, and ``off`` the people who are off
    (:func:`_off`). A new ticket that is not refused takes
    one place of ``initiative['room']``, so the next one sees the
    limit."""
    if isinstance(new, LevelRecommendation):
        return None
    if isinstance(new, Conflict):
        return _conflict_refusal(new, initiative, others)
    for short_id in _tickets_named(new):
        if short_id not in named:
            return f'The ticket {short_id} is not in the initiative'
    if isinstance(new, NewTicket):
        analysis = new.action == 'create_analysis_ticket'
        # With no assignee, the ticket goes to a team of people.
        assignee = new.assignee or '@'
    else:
        origin = named[new.ticket]['origin_kind']
        analysis = origin == ticket_store.PM_ANALYSIS_ORIGIN
        assignee = getattr(new, 'assignee', None) or ''
    if (
        isinstance(new, TicketChange)
        and new.description is not None
        and len(named[new.ticket]['description'] or '')
        > pm_claims.MAX_TICKET_TEXT
    ):
        # The PM agent saw only the start: a new text would lose the rest.
        return 'The PM agent saw only the start of the description'
    # An agent assignee, or an analysis ticket, starts agent work. So
    # does a new ticket that the process can route to an agent.
    agent_work = (bool(assignee) and '@' not in assignee) or (
        isinstance(new, NewTicket) and initiative['agent_process']
    )
    if isinstance(new, TicketMove):
        # An agent can hold the stage.
        agent_work = initiative['agent_process']
    if isinstance(new, TicketMove | PersonQuestion) and (
        refusal := _flow_refusal(new, named[new.ticket])
    ):
        return refusal
    if analysis and '@' in assignee:
        return 'An analysis ticket goes to an agent'
    if until := off.get(assignee.lower()):
        return f'{assignee} is off until {until}'
    if analysis and _split(getattr(new, 'projects', '')):
        # It skips the process, so it has no gates. With no projects,
        # the runner clones no repository and the agent gets no grant
        # that is scoped to a project.
        return 'An analysis ticket has no projects: it only reads'
    implements = new.action == 'create_ticket'
    if (implements or agent_work) and initiative['waits_on']:
        return WAITS_ON
    if agent_work and initiatives.cap_reached(
        initiative['spending_cap'],
        initiative['cost_total'],
        initiative['pm_cost'],
    ):
        return CAP_REACHED
    if isinstance(new, NewTicket):
        return _stage_refusal(new, initiative) or _take_room(new, initiative)
    return None


async def _waiting(
    conn: Conn, initiative_id: uuid.UUID | None
) -> set[tuple[str, str]]:
    """The kind and the ticket of each move and question that waits for a
    person to decide."""
    cursor = await conn.execute(
        "SELECT a->'action'->>'action', a->'action'->>'ticket'"
        ' FROM tickets.initiative_proposals AS p'
        ' CROSS JOIN LATERAL jsonb_array_elements(p.actions) AS a'
        " WHERE p.initiative_id = %s AND p.status = 'pending'"
        " AND a->>'state' = 'pending'"
        " AND a->'action'->>'action' IN ('move_ticket', 'ask_person')",
        (initiative_id,),
    )
    # The stored action has the id as the model wrote it.
    return {
        (kind, _short_id(ticket)) for kind, ticket in await cursor.fetchall()
    }


def _repeat(new: Action, waiting: set[tuple[str, str]]) -> str | None:
    """Why Imbi refuses a move or a question that ``waiting`` has, also
    from an earlier action of the same proposal. Else add it."""
    if not isinstance(new, TicketMove | PersonQuestion):
        return None
    if (key := (new.action, new.ticket)) in waiting:
        return f'The same action for {new.ticket} already waits'
    waiting.add(key)
    return None


def _flow_refusal(new: TicketMove | PersonQuestion, task: Row) -> str | None:
    if isinstance(new, PersonQuestion):
        # An agent would read the comment as an instruction.
        return (
            f'An agent holds the ticket {new.ticket}'
            if task['assignee_kind'] == 'agent'
            else None
        )
    if not ticket_store.in_process(task):
        return f'The ticket {new.ticket} follows no process'
    if (stage := stages.current(task)) != new.from_stage:
        return f'The ticket {new.ticket} is in the stage {stage!r} now'
    return None


def _stage_refusal(new: NewTicket, initiative: Row) -> str | None:
    """Why a new ticket cannot start in its stage. The store checks it
    again when it makes the ticket."""
    if new.stage is None:
        return None
    if new.action == 'create_analysis_ticket':
        return 'An analysis ticket follows no process: it has no stage'
    # With no process, a blueprint can have a field with this name.
    process: list[Row] = initiative['process']
    if (at := stages.index(process, new.stage)) < 0:
        return f'The process has no stage {new.stage!r}'
    try:
        stages.check_pm_move(process, -1, at, ())
    except (stages.GateOpen, stages.StageRefused) as e:
        return str(e)
    return None


def _take_room(new: NewTicket, initiative: Row) -> str | None:
    """Take the place of a new ticket in the cadence and in the ticket
    limit, or return why there is none."""
    paced = new.action == 'create_ticket' and initiative['cadence']
    if paced and initiative['cadence_room'] <= 0:
        return (
            'The cadence allows no more tickets until '
            f'{initiative["cadence_next"]:%Y-%m-%d %H:%M %Z}'
        )
    if initiative['room'] <= 0:
        return LIMIT_REACHED
    initiative['room'] -= 1
    if paced:
        initiative['cadence_room'] -= 1
    return None


def _conflict_refusal(
    new: Conflict, initiative: Row, others: dict[str, Row]
) -> str | None:
    if new.other not in others:
        return f'{new.other} is not another active initiative'
    if new.first not in (initiative['key'], new.other):
        return 'The initiative that goes first is not one of the two'
    return None


_INITIATIVE: typing.LiteralString = (
    'SELECT i.id, i.organization_id, i.key, i.roles, i.approval, i.created_by,'
    ' i.cadence, i.cycle, i.target, i.auto_approve,'
    ' i.propose_only OR coalesce(p.propose_only, TRUE) AS propose_only,'
    ' EXISTS (SELECT 1 FROM tickets.initiative_dependencies AS d'
    ' JOIN tickets.initiatives AS o ON o.id = d.depends_on_id'
    " WHERE d.initiative_id = i.id AND o.status = 'active') AS waits_on,"
    ' i.spending_cap, i.pm_cost, (SELECT coalesce(sum(t.cost_total), 0)'
    ' FROM tickets.tickets AS t WHERE t.organization_id = i.organization_id'
    ' AND t.initiative_id = i.id) AS cost_total,'
    " CASE WHEN i.record_only THEN '[]'::jsonb ELSE i.stages END AS process,"
    # A stage of the process that an agent holds or approves.
    ' NOT i.record_only AND EXISTS (SELECT 1 FROM'
    " jsonb_array_elements(i.stages) AS s WHERE s->'holder'->>'agent'"
    " IS NOT NULL OR s->'approver'->>'agent' IS NOT NULL) AS agent_process,"
    ' coalesce(i.ticket_limit, p.ticket_limit, %s) - (SELECT count(*)'
    ' FROM tickets.tickets AS t WHERE t.organization_id = i.organization_id'
    " AND t.initiative_id = i.id AND t.status <> 'closed'"
    " AND t.origin_kind IN ('pm_agent', 'pm_analysis')) AS room"
    ' FROM tickets.initiatives AS i LEFT JOIN tickets.pm_agents AS p'
    ' ON p.organization_id = i.organization_id'
    ' WHERE i.organization_id = %s AND i.id = %s'
)


async def _initiative(
    conn: Conn, org_id: str, initiative_id: uuid.UUID | None
) -> Row | None:
    if initiative_id is None:
        return None
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(
            _INITIATIVE,
            (initiatives.DEFAULT_TICKET_LIMIT, org_id, initiative_id),
        )
        return await cursor.fetchone()


async def _set_cadence_room(
    conn: Conn,
    org_id: str,
    initiative: Row,
    at: datetime.datetime,
    states: tuple[str, ...] = ('pending', 'applied'),
) -> None:
    """Set what is left of the cadence in the period of ``at``."""
    if not (cadence := initiative['cadence']):
        return
    used = await initiative_cadence.used(
        conn, org_id, initiative['id'], cadence, at, states
    )
    initiative['cadence_room'] = cadence['limit'] - used
    initiative['cadence_next'] = initiative_cadence.period(cadence, at)[1]


async def _off(conn: Conn, actions: list[Action]) -> dict[str, str]:
    """The people that ``actions`` give a ticket to who are off now
    (PRD G3), with the last day off, by lower-case email."""
    found = await availability.of(
        conn,
        [
            assignee
            for action in actions
            if '@' in (assignee := getattr(action, 'assignee', None) or '')
        ],
    )
    return {e: a['off_until'] for e, a in found.items() if a['off_until']}


async def _conflicting(
    conn: Conn, org_id: str, initiative: Row | None, actions: list[Action]
) -> dict[str, Row]:
    """The other active initiatives that the conflicts of ``actions``
    name, by key."""
    keys = {a.other for a in actions if isinstance(a, Conflict)}
    if initiative is None or not keys:
        return {}
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(
            'SELECT id, organization_id, key FROM tickets.initiatives'
            " WHERE organization_id = %s AND status = 'active'"
            ' AND key = ANY(%s) AND id <> %s',
            (org_id, sorted(keys), initiative['id']),
        )
        return {row['key']: row for row in await cursor.fetchall()}


async def _in_initiative(
    conn: Conn,
    org_id: str,
    initiative_id: uuid.UUID | None,
    short_ids: set[str],
) -> dict[str, Row]:
    """The tickets of ``short_ids`` that are tickets of the initiative,
    by short id."""
    if initiative_id is None or not short_ids:
        return {}
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(
            'SELECT t.*, '  # noqa: S608
            + ticket_store.READ_COLUMNS
            + ' FROM tickets.tickets AS t WHERE t.organization_id = %s'
            ' AND t.initiative_id = %s AND t.short_id = ANY(%s)',
            (org_id, initiative_id, sorted(short_ids)),
        )
        return {row['short_id']: row for row in await cursor.fetchall()}


def _state(action: Row, refusal: str | None) -> str:
    if refusal:
        return 'refused'
    # A recommendation waits for nobody: a person reads it in the log.
    if action.get('action') == 'recommend_level':
        return 'recommended'
    return 'pending'


def waits(initiative: Row) -> bool:
    """Whether a proposal for the initiative waits for a decision: it
    has an approver, or propose only is on (PRD F4, H4). Never with
    auto-approve on."""
    if initiative['auto_approve']:
        return False
    approval = initiative['approval']
    return bool(
        initiative['propose_only']
        or approval.get('agent')
        or approval.get('role')
    )


async def record(
    db: graph.Graph,
    org_id: str,
    claim_id: uuid.UUID,
    summary: str,
    actions: list[Row],
    cost_usd: decimal.Decimal | None,
    by: str,
    reply: str = '',
    reasoning: str = '',
) -> tuple[pm_claims.Done, Row | None]:
    """Mark the claim done, add its cost to the initiative, and store its
    reply and its actions as a proposal, in one transaction. Return the
    claim and the proposal; no proposal when there are no actions.

    Raises:
        ClaimNotOpen: The organization has no such open claim.

    """
    # The structured output gives null for each field of another kind.
    actions = [
        {k: v for k, v in action.items() if v is not None}
        for action in actions
    ]
    async with db.pool.connection() as conn, conn.transaction():
        await relational.lock_organization_shared(conn, org_id)
        done = await pm_claims.done(conn, org_id, claim_id)
        if done is None:
            raise ClaimNotOpen(str(claim_id))
        if done.initiative_id is not None:
            # ponytail: the cost of the daily pass goes to no initiative.
            if cost_usd:
                await conn.execute(
                    'UPDATE tickets.initiatives SET pm_cost = pm_cost + %s'
                    ' WHERE organization_id = %s AND id = %s',
                    (cost_usd, org_id, done.initiative_id),
                )
            await pm_chat.finish(
                conn,
                org_id,
                done.initiative_id,
                claim_id,
                by,
                reply,
                summary,
                reasoning,
            )
        initiative = await _initiative(conn, org_id, done.initiative_id)
        now = datetime.datetime.now(datetime.UTC)
        if initiative and initiative['cadence']:
            await wakes.wake(
                conn,
                org_id,
                initiative['id'],
                initiative_cadence.REASON,
                initiative_cadence.period(initiative['cadence'], now)[1],
            )
        if not actions:
            return done, None
        if initiative:
            await _set_cadence_room(conn, org_id, initiative, now)
        parsed = [_parse(action, initiative) for action in actions]
        named = await _in_initiative(
            conn,
            org_id,
            done.initiative_id,
            set[str]().union(*(_tickets_named(n) for n, _ in parsed if n)),
        )
        others = await _conflicting(
            conn, org_id, initiative, [n for n, _ in parsed if n]
        )
        off = await _off(conn, [n for n, _ in parsed if n])
        waiting = await _waiting(conn, done.initiative_id)
        checked: list[Row] = [
            {
                'action': action,
                'state': _state(action, reason),
                'reason': reason,
                'ticket': None,
            }
            for action, (new, why) in zip(actions, parsed, strict=True)
            for reason in [
                why
                if new is None or initiative is None
                else _refusal(new, initiative, named, others, off)
                or _repeat(new, waiting)
            ]
        ]
        # The key of a ticket has the cycle of its proposal, so a retry
        # after a new cycle finds the ticket that it made.
        if initiative and (cycle := _cycle(initiative)) > 1:
            for item in checked:
                item['cycle'] = cycle
        pending = any(item['state'] == 'pending' for item in checked)
        status = (
            'pending'
            if pending and initiative is not None and waits(initiative)
            else 'applied'
        )
        async with conn.cursor(row_factory=rows.dict_row) as cursor:
            await cursor.execute(
                'INSERT INTO tickets.initiative_proposals (organization_id,'
                ' initiative_id, claim, summary, actions, cost_usd, status,'
                ' proposed_by, decided_at) VALUES (%s, %s, %s, %s, %s, %s,'
                " %s, %s, CASE WHEN %s = 'applied' THEN now() END)"
                ' RETURNING *',
                (
                    org_id,
                    done.initiative_id,
                    claim_id,
                    summary,
                    pg_json.Jsonb(checked),
                    cost_usd,
                    status,
                    by,
                    status,
                ),
            )
            return done, await cursor.fetchone()


#: The outcome of a proposal, derived from its status and the states of
#: its actions. The first ``WHEN`` that matches wins. The response, the
#: filter and the counts all read it from here.
_OUTCOME: typing.LiteralString = (
    "CASE WHEN p.status <> 'applied' THEN p.status ELSE (SELECT CASE"
    " WHEN bool_or(s = 'pending') THEN 'applying'"
    " WHEN bool_and(s = 'recommended') THEN 'recommended'"
    # A person cleared all that there was to apply.
    " WHEN bool_and(s IN ('cleared', 'recommended')) THEN 'rejected'"
    " WHEN bool_and(s IN ('applied', 'cleared', 'recommended'))"
    " THEN 'applied'"
    " WHEN bool_or(s = 'applied') THEN 'partly_applied'"
    " WHEN bool_or(s = 'failed') THEN 'failed'"
    " ELSE 'refused' END FROM (SELECT a->>'state' AS s"
    ' FROM jsonb_array_elements(p.actions) AS a) AS states) END'
)

# The proposals of one initiative, with their outcome, and whether Imbi
# applied them with nobody deciding.
_PROPOSALS: typing.LiteralString = (
    "SELECT p.*, p.status = 'applied' AND p.decided_by IS NULL"  # noqa: S608
    " AND p.outcome NOT IN ('refused', 'recommended') AS automatic"
    ' FROM (SELECT p.*, ' + _OUTCOME + ' AS outcome'
    ' FROM tickets.initiative_proposals AS p'
    ' WHERE p.organization_id = %(org)s'
    ' AND p.initiative_id = %(initiative)s) AS p WHERE TRUE'
)

#: The value of ``decided_by`` for the proposals that Imbi applied with
#: nobody deciding.
AUTOMATIC = 'auto'


@dataclasses.dataclass(frozen=True)
class Filters:
    """What a list or a count of proposals keeps. Days are in ``tz``."""

    status: str | None = None
    outcomes: tuple[str, ...] = ()
    actions: tuple[str, ...] = ()
    decided_by: str | None = None
    since: datetime.date | None = None
    until: datetime.date | None = None
    tz: str = 'UTC'
    q: str = ''
    #: Only those that the conversation shows.
    thread: bool = False


def _where(filters: Filters) -> tuple[list[typing.LiteralString], Row]:
    """The conditions on ``_PROPOSALS`` of the filters, and their
    parameters."""
    where: list[typing.LiteralString] = []
    params: Row = {'tz': filters.tz}
    if filters.status:
        where.append('status = %(status)s')
        params['status'] = filters.status
    if filters.outcomes:
        where.append('outcome = ANY(%(outcomes)s)')
        params['outcomes'] = list(filters.outcomes)
    if filters.actions:
        where.append(
            'EXISTS (SELECT 1 FROM jsonb_array_elements(actions) AS a'
            " WHERE a->'action'->>'action' = ANY(%(actions)s))"
        )
        params['actions'] = list(filters.actions)
    if filters.decided_by == AUTOMATIC:
        where.append('automatic')
    elif filters.decided_by:
        where.append('lower(decided_by) = lower(%(by)s)')
        params['by'] = filters.decided_by
    if filters.since:
        where.append(
            'created_at >= (%(since)s::date::timestamp AT TIME ZONE %(tz)s)'
        )
        params['since'] = filters.since
    if filters.until:
        where.append(
            'created_at <'
            ' ((%(until)s::date + 1)::timestamp AT TIME ZONE %(tz)s)'
        )
        params['until'] = filters.until
    if filters.q:
        where.append(
            '(summary ILIKE %(q)s OR EXISTS (SELECT 1 FROM'
            ' jsonb_array_elements(actions) AS a WHERE concat_ws(chr(10),'
            " a->'action'->>'title', a->'action'->>'projects',"
            " a->'action'->>'ticket', a->>'ticket',"
            " a->'action'->>'reason', a->>'reason') ILIKE %(q)s))"
        )
        params['q'] = f'%{ticket_store.escape_like(filters.q)}%'
    if filters.thread:
        # Never one that Imbi applied with nobody asking.
        where.append(
            "(status = 'pending' OR decided_by IS NOT NULL OR EXISTS ("
            'SELECT 1 FROM tickets.pm_messages AS m'
            ' WHERE m.organization_id = p.organization_id'
            ' AND m.initiative_id = p.initiative_id'
            " AND m.claim = p.claim AND m.kind = 'person'))"
        )
    return where, params


def _filtered(
    select: typing.LiteralString, where: list[typing.LiteralString]
) -> typing.LiteralString:
    query: typing.LiteralString = (
        select + ' FROM (' + _PROPOSALS + ') AS p WHERE TRUE'  # noqa: S608
    )
    for condition in where:
        query += ' AND ' + condition
    return query


# Pending when the first page was read. A decision between two pages does
# not move a proposal, so no page repeats a row.
_LISTED_FIRST: typing.LiteralString = (
    "(status = 'pending' OR coalesce(decided_at >"
    ' coalesce(%(as_of)s::timestamptz, now()), FALSE))'
)


async def list_for(
    db: graph.Graph,
    org_id: str,
    initiative_id: uuid.UUID,
    limit: int,
    before: tuple[bool, datetime.datetime, uuid.UUID, datetime.datetime]
    | None,
    filters: Filters,
    newest: bool = False,
) -> list[Row]:
    """Return the proposals of the initiative: the pending ones first,
    then newest first. With ``newest``, newest first only."""
    first: typing.LiteralString = 'FALSE' if newest else _LISTED_FIRST
    where, params = _where(filters)
    params['as_of'] = None
    if before:
        where.append(
            '(' + first + ', created_at, id) < (%(pending)s, %(at)s, %(id)s)'
        )
        params |= dict(
            zip(('pending', 'at', 'id', 'as_of'), before, strict=True)
        )
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(
            _filtered(
                'SELECT *, ' + first + ' AS listed_first,'
                ' coalesce(%(as_of)s::timestamptz, now()) AS as_of',
                where,
            )
            + ' ORDER BY listed_first DESC, created_at DESC, id DESC'
            ' LIMIT %(limit)s',
            params
            | {'org': org_id, 'initiative': initiative_id, 'limit': limit},
        )
        return await cursor.fetchall()


_PENDING: typing.LiteralString = (
    'SELECT p.*, p.status AS outcome, FALSE AS automatic,'
    ' to_jsonb(i) AS initiative'
    ' FROM tickets.initiative_proposals AS p'
    ' JOIN tickets.initiatives AS i ON i.id = p.initiative_id'
    ' AND i.organization_id = p.organization_id'
    " WHERE p.organization_id = %s AND p.status = 'pending'"
    " AND i.status = 'active' AND (%s::uuid IS NULL OR p.id = %s)"
    ' ORDER BY p.created_at, p.id'
)


async def pending(
    db: graph.Graph, org_id: str, proposal_id: uuid.UUID | None = None
) -> list[Row]:
    """Return the proposals that wait for a decision, oldest first, each
    with its ``initiative``: those of all the active initiatives of the
    organization, or only ``proposal_id``."""
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(_PENDING, (org_id, proposal_id, proposal_id))
        return await cursor.fetchall()


async def get(
    db: graph.Graph,
    org_id: str,
    initiative_id: uuid.UUID,
    proposal_id: uuid.UUID,
) -> Row | None:
    """Return one proposal of the initiative."""
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(
            _PROPOSALS + ' AND p.id = %(id)s',
            {'org': org_id, 'initiative': initiative_id, 'id': proposal_id},
        )
        return await cursor.fetchone()


async def counts(
    db: graph.Graph,
    org_id: str,
    initiative_id: uuid.UUID,
    filters: Filters,
) -> Row:
    """Count the proposals of the initiative. ``outcomes`` takes all the
    filters but the outcomes; ``days`` all but ``since`` and ``until``,
    so a chart can show the days outside the range. ``pending`` and
    ``deciders`` take no filter."""
    by_outcome, outcome_params = _where(
        dataclasses.replace(filters, outcomes=())
    )
    by_day, day_params = _where(
        dataclasses.replace(filters, since=None, until=None)
    )
    ids: Row = {'org': org_id, 'initiative': initiative_id}
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(
            _filtered('SELECT outcome, count(*) AS count', by_outcome)
            + ' GROUP BY outcome',
            outcome_params | ids,
        )
        outcomes = {r['outcome']: r['count'] for r in await cursor.fetchall()}
        await cursor.execute(
            _filtered(
                'SELECT (created_at AT TIME ZONE %(tz)s)::date AS day,'
                ' outcome, count(*) AS count',
                by_day,
            )
            + ' GROUP BY 1, 2 ORDER BY 1, 2',
            day_params | ids,
        )
        days = await cursor.fetchall()
        await cursor.execute(
            "SELECT count(*) FILTER (WHERE status = 'pending') AS pending,"
            ' array_agg(DISTINCT lower(decided_by))'
            ' FILTER (WHERE decided_by IS NOT NULL) AS deciders'
            ' FROM tickets.initiative_proposals'
            ' WHERE organization_id = %(org)s'
            ' AND initiative_id = %(initiative)s',
            ids,
        )
        totals = await cursor.fetchone() or {}
    return {
        'outcomes': outcomes,
        'days': days,
        'pending': totals.get('pending') or 0,
        'deciders': sorted(totals.get('deciders') or []),
    }


async def decide(
    db: graph.Graph,
    org_id: str,
    initiative_id: uuid.UUID,
    proposal_id: uuid.UUID,
    by: str,
    *,
    accept: bool,
    cleared: frozenset[int] = frozenset(),
) -> Row | None:
    """Accept or reject a pending proposal for the person ``by``. A
    rejected proposal's pending actions become ``rejected``; in an
    accepted one, the pending actions at the indexes in ``cleared``
    become ``cleared``. Return the proposal; the caller applies an
    accepted one. None: no such proposal.

    Raises:
        NotPending: A person decided it already.

    """
    async with (
        db.pool.connection() as conn,
        conn.transaction(),
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await relational.lock_organization_shared(conn, org_id)
        await cursor.execute(
            'SELECT * FROM tickets.initiative_proposals'
            ' WHERE organization_id = %s AND initiative_id = %s'
            ' AND id = %s FOR UPDATE',
            (org_id, initiative_id, proposal_id),
        )
        if (row := await cursor.fetchone()) is None:
            return None
        if row['status'] != 'pending':
            raise NotPending(str(proposal_id))
        actions = row['actions']
        for index, item in enumerate(actions):
            if item['state'] != 'pending':
                continue
            if not accept:
                item['state'] = 'rejected'
            elif index in cleared:
                item['state'] = 'cleared'
        await cursor.execute(
            'UPDATE tickets.initiative_proposals SET status = %s,'
            ' decided_by = %s, decided_at = now(), actions = %s'
            ' WHERE id = %s RETURNING *',
            (
                'applied' if accept else 'rejected',
                by,
                pg_json.Jsonb(actions),
                proposal_id,
            ),
        )
        return await cursor.fetchone()


async def apply(
    db: graph.Graph,
    store: tickets.TicketStore,
    org_slug: str,
    org_id: str,
    proposal: Row,
) -> Row:
    """Apply the pending actions of the proposal in order. Save the
    result of each action when it is done. Return the proposal with the
    result of each action.

    The actions apply after the decision commits. When imbi-api stops
    between two actions, the actions that are not done stay ``pending``
    in an applied proposal, and :func:`retry` applies them.

    One apply of a proposal runs at a time, under a Postgres advisory
    lock on its id. It reads the proposal again under the lock, so it
    does not do an action that an earlier apply did. No caller waits
    for the lock: when another apply holds it, return the proposal and
    do nothing; that apply or a later :func:`retry` does the actions.

    With a cadence, the lock is on the initiative: else two applies can
    each read the same room in the period.
    """
    # A transaction lock on its own connection, open for the whole
    # apply: a commit, a rollback, or an error releases it.
    async with (
        db.pool.connection() as conn,
        conn.transaction(),
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(
            "SELECT pg_try_advisory_xact_lock(hashtextextended('pm-proposal-"
            "apply:' || coalesce((SELECT i.id::text FROM tickets.initiatives"
            ' AS i JOIN tickets.initiative_proposals AS p'
            ' ON p.initiative_id = i.id WHERE p.id = %s'
            ' AND i.cadence IS NOT NULL), %s), 0)) AS held',
            (proposal['id'], str(proposal['id'])),
        )
        locked = await cursor.fetchone()
        if not (locked and locked['held']):
            return proposal
        await cursor.execute(
            'SELECT * FROM tickets.initiative_proposals WHERE id = %s',
            (proposal['id'],),
        )
        proposal = await cursor.fetchone() or proposal
        proposal = await _apply(db, store, org_slug, org_id, proposal)
    await pm_events.publish_for(
        db,
        org_slug,
        org_id,
        proposal['initiative_id'],
        proposal['decided_by'] or 'imbi',
        'proposals',
    )
    return proposal


async def _apply(
    db: graph.Graph,
    store: tickets.TicketStore,
    org_slug: str,
    org_id: str,
    proposal: Row,
) -> Row:
    """Apply the pending actions of the proposal; see :func:`apply`."""
    actions: list[Row] = proposal['actions']
    # A recommendation is never pending, so each pending action makes or
    # changes a ticket, or records a conflict.
    pending = {
        index: action
        for index, item in enumerate(actions)
        if item['state'] == 'pending'
        for action in [_ACTIONS.validate_python(item['action'])]
        if isinstance(action, NewTicket | _TicketAction | Conflict)
    }
    # On a retry, the tickets that the earlier apply made.
    made: dict[int, str] = {
        index: item['ticket']
        for index, item in enumerate(actions)
        if item['state'] == 'applied'
        and item['action'].get('action') in _NEW_TICKET_KINDS
    }
    async with db.pool.connection() as conn:
        initiative = await _initiative(conn, org_id, proposal['initiative_id'])
        if initiative is None:  # pragma: no cover - the rows go with it
            return proposal
    for index, action in pending.items():
        item = actions[index]
        # The check again, with the tickets as they are now: a decision
        # can come after the initiative starts to wait, or after a
        # ticket moves to another initiative, and an earlier action can
        # change a ticket of a later one.
        # ponytail: no lock between this check and the writes; a ticket
        # that moves in that window is changed. Lock the rows if it
        # matters.
        if isinstance(action, Conflict):
            async with db.pool.connection() as conn:
                others = await _conflicting(conn, org_id, initiative, [action])
            if reason := _conflict_refusal(action, initiative, others):
                item.update(state='refused', reason=reason)
            else:
                await _conflict(
                    db, initiative, others[action.other], proposal, action
                )
                item['state'] = 'applied'
            proposal = await _save(db, org_id, proposal, actions)
            continue
        # A ticket that its key made before, on a retry or for the same
        # spec version: no admission check, so it uses no capacity again.
        if isinstance(action, NewTicket) and (
            existing := await store.find_by_idempotency_key(
                org_id,
                _origin_kind(action),
                str(initiative['id']),
                idempotency_key(
                    initiative['id'], action, item.get('cycle', 1)
                ),
            )
        ):
            made[index] = item['ticket'] = str(existing['short_id'])
            item['state'] = 'applied'
            proposal = await _save(db, org_id, proposal, actions)
            continue
        async with db.pool.connection() as conn:
            named = await _in_initiative(
                conn, org_id, proposal['initiative_id'], _tickets_named(action)
            )
            # Time off as it is now: a decision can come days later.
            off = await _off(conn, [action])
            # The limit can be lower now than when Imbi took the action.
            await _set_cadence_room(
                conn, org_id, initiative, proposal['created_at'], ('applied',)
            )
        if reason := _refusal(action, initiative, named, {}, off):
            item.update(state='refused', reason=reason)
        else:
            try:
                if isinstance(action, NewTicket):
                    made[index] = item['ticket'] = await _make(
                        db,
                        store,
                        org_slug,
                        org_id,
                        initiative,
                        proposal,
                        action,
                        made,
                        item.get('cycle', 1),
                    )
                else:
                    await _on_ticket(
                        db,
                        store,
                        org_slug,
                        named[action.ticket],
                        proposal,
                        item,
                        action,
                    )
                item['state'] = 'applied'
            except _Failed as e:
                item.update(state='failed', reason=str(e))
        proposal = await _save(db, org_id, proposal, actions)
    return proposal


async def retry(db: graph.Graph, store: tickets.TicketStore) -> None:
    """Apply the pending actions of each applied proposal that was
    decided more than 5 minutes ago: imbi-api stopped before its apply
    was done. The apply lock skips a proposal that another apply holds,
    and the next round tries it again. A new ticket is never made twice:
    its idempotency key has a unique index in Postgres.
    """
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(
            'SELECT * FROM tickets.initiative_proposals'
            " WHERE status = 'applied' AND initiative_id IS NOT NULL"
            " AND decided_at < now() - interval '5 minutes'"
            """ AND actions @> '[{"state": "pending"}]'"""
        )
        found = await cursor.fetchall()
    if not found:
        return
    slugs = {
        org_id: slug for slug, org_id in await clickhouse_orgs.org_slug_ids(db)
    }
    for proposal in found:
        org_id = proposal['organization_id']
        try:
            await apply(db, store, slugs[org_id], org_id, proposal)
        except Exception:  # noqa: BLE001 -- the next round tries again
            LOGGER.warning(
                'Retry of proposal %s failed', proposal['id'], exc_info=True
            )


async def _save(
    db: graph.Graph, org_id: str, proposal: Row, actions: list[Row]
) -> Row:
    """Store the actions of the proposal. Return the proposal."""
    async with (
        db.pool.connection() as conn,
        conn.transaction(),
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await relational.lock_organization_shared(conn, org_id)
        await cursor.execute(
            'UPDATE tickets.initiative_proposals SET actions = %s'
            ' WHERE id = %s RETURNING *',
            (pg_json.Jsonb(actions), proposal['id']),
        )
        return await cursor.fetchone() or proposal


def _origin_kind(new: NewTicket) -> str:
    """The origin kind of the ticket of an action."""
    if new.action == 'create_analysis_ticket':
        return ticket_store.PM_ANALYSIS_ORIGIN
    return ticket_store.PM_ORIGIN


def _cycle(initiative: Row) -> int:
    """The cycle of the coverage, 1 when the target does not repeat."""
    target: Row = initiative['target'] or {}
    return initiative['cycle'] if target.get('repeat') else 1


def idempotency_key(
    initiative_id: uuid.UUID, new: NewTicket, cycle: int = 1
) -> str:
    """The key of the ticket of an action (PRD F6): the initiative, the
    document, its version, and the action. The same work for the same
    version of a spec makes one ticket in each cycle."""
    basis = [
        str(initiative_id),
        new.document,
        new.version,
        new.action,
        ' '.join((new.part or new.title).casefold().split()),
        # Not in the first cycle, so the keys that exist stay.
        *([cycle] if cycle > 1 else []),
    ]
    digest = hashlib.sha256(json.dumps(basis).encode()).hexdigest()
    return f'pm:{digest[:40]}'


def _description(new: NewTicket) -> str:
    lines = [new.description.strip(), '']
    if new.document:
        spec = f'Spec: document {new.document}'
        if new.version is not None:
            spec += f', version {new.version}'
        lines.append(spec + (f', {new.part}' if new.part else ''))
    lines.append(f'Why: {new.reason.strip()}')
    return '\n'.join(lines)


def _requires(new: NewTicket, made: dict[int, str]) -> list[str]:
    """The short ids of the prerequisites of the action."""
    found: list[str] = []
    for value in _split(new.prerequisites):
        if (ref := _ACTION_REF.fullmatch(value)) is None:
            found.append(value)
        elif (short_id := made.get(int(ref[1]) - 1)) is None:
            raise _Failed(f'The prerequisite {value} made no ticket')
        else:
            found.append(short_id)
    return found


async def _team(
    db: graph.Graph, org_slug: str, org_id: str, projects: list[str]
) -> str | None:
    """The slug of the team that owns all the projects (PRD F8)."""
    if not projects:
        return None
    found = await tickets_api.project_slugs(db, org_slug, projects)
    owner = await teams.only_owner(db, org_id, [id_ for id_, _ in found])
    if owner is None:
        return None
    return (await teams.by_id(db, org_id, [owner])).get(owner, {}).get('slug')


async def _make(
    db: graph.Graph,
    store: tickets.TicketStore,
    org_slug: str,
    org_id: str,
    initiative: Row,
    proposal: Row,
    new: NewTicket,
    made: dict[int, str],
    cycle: int,
) -> str:
    """Make the ticket of an action. Return its short id, or the short
    id of the ticket that its key made before.

    Raises:
        _Failed: Imbi refused the ticket, with why.

    """
    analysis = new.action == 'create_analysis_ticket'
    kind = _origin_kind(new)
    origin = tickets_api.TaskOrigin(
        kind,
        str(initiative['id']),
        {
            'kind': kind,
            'initiative': initiative['key'],
            'proposal': str(proposal['id']),
        },
    )
    key = idempotency_key(initiative['id'], new, cycle)
    projects = _split(new.projects)
    person = new.assignee is None or '@' in new.assignee
    with _failures(None):
        data = tickets_api.AgentTaskCreate(
            assignee_kind='person' if person else 'agent',
            agent_slug=None if person else new.assignee,
            assignee=new.assignee if person else None,
            title=new.title,
            description=_description(new),
            requires=[
                tickets_api.TicketRequirement(short_id=short_id)
                for short_id in _requires(new, made)
            ],
            project_ids=projects,
            custom_fields={stages.FIELD: new.stage} if new.stage else {},
            initiative=initiative['key'],
            team=await _team(db, org_slug, org_id, projects),
        )
        task, _ = await tickets_api.make_task(
            db,
            store,
            org_slug,
            org_id,
            data,
            origin,
            key,
            initiative['roles'].get(OWNER_ROLE) or initiative['created_by'],
            _actor(proposal),
            hidden=analysis,
        )
    return str(task['short_id'])


def _actor(proposal: Row) -> tickets.Actor:
    """The service account of imbi-pm (PRD M5). Its changes do not wake
    the PM agent, except a move to another stage."""
    return tickets.Actor(
        'system', proposal['proposed_by'], 'api', wakes_pm=False
    )


@contextlib.contextmanager
def _failures(short_id: str | None) -> abc.Generator[None]:
    """Raise :class:`_Failed` with why, for each refusal of a ticket
    write."""
    try:
        with tickets_api.write_errors(short_id or ''):
            yield
    except fastapi.HTTPException as e:
        raise _Failed(str(e.detail)) from e
    except pydantic.ValidationError as e:
        raise _Failed(str(e.errors(include_url=False)[0]['msg'])) from e
    except (ValueError, LookupError) as e:  # the refusals of the store
        raise _Failed(f'{type(e).__name__}: {e}') from e


async def _on_ticket(
    db: graph.Graph,
    store: tickets.TicketStore,
    org_slug: str,
    task: Row,
    proposal: Row,
    item: Row,
    action: _TicketAction,
) -> None:
    """Apply a change, a move, a question, a close, a rank, or an answer
    on ``task``. Record each value before and after in
    ``item['changes']`` as it changes, so that a later failure does not
    hide a change that was made (PRD F7)."""
    item['ticket'] = short_id = action.ticket
    changes: Row = {}
    item['changes'] = changes
    actor = _actor(proposal)
    with _failures(short_id):
        if isinstance(action, TicketRank):
            ranked = await _rank(store, task, action.after, actor)
            if ranked['backlog_rank'] != task['backlog_rank']:
                changes['rank'] = {
                    'from': task['backlog_rank'],
                    'to': ranked['backlog_rank'],
                    'after': action.after,
                }
        elif isinstance(action, TicketChange):
            await _change(db, store, org_slug, task, action, actor, changes)
        elif isinstance(action, TicketMove):
            await _move(store, task, action, actor, changes)
        elif isinstance(action, PersonQuestion):
            await _ask(store, task, proposal, action, actor, changes)
        elif isinstance(action, RequestAnswer) and action.to_person:
            if not await agent_requests.to_person(
                db,
                store,
                org_slug,
                task['organization_id'],
                short_id,
                action.request,
                'pm',
                actor,
            ):
                raise _Failed('The request is not an open question for you')
            changes['request'] = {'from': 'pm', 'to': 'person'}
        elif isinstance(action, RequestAnswer):
            # The store refuses a request that is not a question for the
            # PM agent.
            await store.resolve_request(
                task['organization_id'],
                short_id,
                action.request,
                tickets.Resolution(
                    status='answered',
                    answer=action.answer,
                    constraints=None,
                    artifact_digests=None,
                ),
                actor,
            )
            changes['request'] = {'from': 'open', 'to': 'answered'}
        else:
            await _close(store, task, action.reason, actor)
            closed = await store.get(task['organization_id'], short_id)
            # An agent ticket with an open session gets a cancel, and
            # closes when its runner stops.
            for field in ('status', 'control'):
                if closed and closed[field] != task[field]:
                    changes[field] = {'from': task[field], 'to': closed[field]}


async def _rank(
    store: tickets.TicketStore,
    task: Row,
    after: str | None,
    actor: tickets.Actor,
) -> Row:
    """Rank the ticket, with the message of the rank route when ``after``
    is not in the backlog. Return the ranked ticket."""
    try:
        return await store.rank(
            task['organization_id'], task['short_id'], after, actor
        )
    except tickets.TaskNotFound as e:
        if after is None or str(e) != after:
            raise
        raise _Failed(f'{after!r} is not in the backlog') from e


async def _close(
    store: tickets.TicketStore, task: Row, reason: str, actor: tickets.Actor
) -> None:
    """Close a person ticket as ``superseded``, with the reason. An agent
    ticket gets a cancel, as the cancel route gives it."""
    if task['assignee_kind'] == 'person':
        await store.set_person_status(
            task['organization_id'],
            task['short_id'],
            'closed',
            actor,
            outcome='superseded',
            reason=reason,
        )
    else:
        await store.cancel_tree(task, actor)


async def _ask(
    store: tickets.TicketStore,
    task: Row,
    proposal: Row,
    action: PersonQuestion,
    actor: tickets.Actor,
    changes: Row,
) -> None:
    """Comment the question on ``task``, and tell the person who holds it.

    Raises:
        _Failed: Nobody answered the last question of the PM agent, or an
            agent holds the ticket now.

    """
    try:
        asked = await store.ask_holder(
            task['organization_id'],
            action.ticket,
            action.question,
            actor,
            # A proposal has one question for a ticket, so a retry of the
            # apply finds the one that it wrote.
            comment_key=f'pm:{proposal["id"]}',
        )
    except tickets.WrongAssigneeKind as e:
        raise _Failed(f'An agent holds the ticket {action.ticket}') from e
    if not asked:
        raise _Failed('The last question on the ticket has no answer yet')
    changes['question'] = {'from': None, 'to': action.question}


async def _move(
    store: tickets.TicketStore,
    task: Row,
    action: TicketMove,
    actor: tickets.Actor,
    changes: Row,
) -> None:
    """Move ``task`` to the stage of the action. Imbi can take it further:
    a stage with nothing to wait for passes at once."""

    def _seen(row: Row) -> bool:
        return stages.current(row) == action.from_stage

    with tickets_api.stage_errors(action.ticket):
        moved = await store.move_stage(
            task['organization_id'],
            action.ticket,
            action.stage,
            action.reason,
            actor,
            check=_seen,
            pm=True,
        )
    if (stage := stages.current(moved)) != action.from_stage:
        changes['stage'] = {'from': action.from_stage, 'to': stage}
    for field in ('assignee', 'agent_id', 'status'):
        if moved[field] != task[field]:
            changes[field] = {'from': task[field], 'to': moved[field]}


async def _change(
    db: graph.Graph,
    store: tickets.TicketStore,
    org_slug: str,
    task: Row,
    action: TicketChange,
    actor: tickets.Actor,
    changes: Row,
) -> None:
    org_id, short_id = task['organization_id'], task['short_id']
    text = {
        field: value
        for field in ('title', 'description')
        if (value := getattr(action, field)) and value != task[field]
    }
    if text:
        # The text of an agent ticket changes only before its agent
        # claims it, as for a person.
        await store.set_fields(org_id, short_id, text, actor, unclaimed=True)
        changes.update(
            {f: {'from': task[f], 'to': v} for f, v in text.items()}
        )
    if action.assignee:
        await _hand_off(db, store, org_slug, task, action, actor, changes)
    for prerequisite in action.prerequisites:
        with tickets_api.relation_errors():
            added = await store.add_dependency(
                org_id, short_id, prerequisite, actor
            )
        if added:
            changes.setdefault('prerequisites', {'from': None, 'to': []})
            changes['prerequisites']['to'].append(prerequisite)


async def _hand_off(
    db: graph.Graph,
    store: tickets.TicketStore,
    org_slug: str,
    task: Row,
    action: TicketChange,
    actor: tickets.Actor,
    changes: Row,
) -> None:
    """Give ``task`` to the assignee of the action, with the rules of the
    hand-off route. The reason is the note of the hand-off: To do shows
    it to the person (PRD G9).

    Raises:
        _Failed: Somebody took the unassigned ticket first.

    """
    assignee, short_id = action.assignee or '', task['short_id']
    if '@' in assignee:
        to = await tickets_api.person_assignee(db, org_slug, assignee)
    elif task['assignee_kind'] == 'agent':
        raise tickets_api.agent_ticket(short_id)
    else:
        to = await tickets_api.agent_assignee(db, org_slug, assignee)
    try:
        await store.hand_off(
            task['organization_id'],
            short_id,
            dataclasses.replace(to, note=action.reason),
            actor,
            # A person who took the ticket after the read keeps it.
            check=tickets_api.unassigned
            if tickets_api.unassigned(task)
            else None,
        )
    except tickets.TaskChanged as e:
        raise _Failed(f'Somebody took {short_id} first') from e
    changes['assignee'] = {
        'from': task['assignee'] or task['agent_id'],
        'to': assignee,
    }


async def _conflict(
    db: graph.Graph,
    initiative: Row,
    other: Row,
    proposal: Row,
    action: Conflict,
) -> None:
    """Record the conflict on both initiatives, as an event of the
    service account of imbi-pm. It does not wake the PM agent."""
    conflict = {
        'initiatives': [initiative['key'], other['key']],
        **action.model_dump(include={'first', 'need', 'effect', 'reason'}),
        'proposal': str(proposal['id']),
    }
    actor = initiatives.Actor('system', proposal['proposed_by'])
    async with db.pool.connection() as conn, conn.transaction():
        await relational.lock_organization_shared(
            conn, proposal['organization_id']
        )
        for row in (initiative, other):
            await initiatives.event(
                conn,
                row,
                'conflict.stated',
                actor,
                {'conflict': {'from': None, 'to': conflict}},
                wake=False,
            )
