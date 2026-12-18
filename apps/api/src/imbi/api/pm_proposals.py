"""The proposals of the PM agent (ADR 0040).

imbi-pm sends the actions of a claim with its done call. Imbi checks each
action against the limits on agents (PRD section H), and stores the
proposal. It applies the proposal at once when the initiative has no
approver and propose only is off. Else the proposal waits for a person,
who can clear single actions before they accept it. The rows are the
decision log of the PM agent (PRD H8, O4).

The PM agent acts under the identity of the service account of imbi-pm,
never as a person (PRD M5). A ticket that a proposal makes does not wake
the PM agent.
"""

import datetime
import decimal
import hashlib
import json
import re
import typing
import uuid

import fastapi
import psycopg
import pydantic
from psycopg import rows
from psycopg.types import json as pg_json

from imbi.api import initiatives, pm_claims, teams, tickets
from imbi.api.endpoints import tickets as tickets_api
from imbi.api.tickets import store as ticket_store
from imbi.common import graph, relational

type Row = dict[str, typing.Any]
type Conn = psycopg.AsyncConnection[typing.Any]

#: The actions that Imbi applies.
KINDS = ('create_ticket', 'create_analysis_ticket')

#: Actions that a later release applies (plan slice 3.3).
LATER = frozenset(
    {'change_ticket', 'close_ticket', 'rank_ticket', 'recommend_level'}
)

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


def _split(value: str) -> list[str]:
    return [part for part in (p.strip() for p in value.split(',')) if part]


class NewTicket(pydantic.BaseModel):
    """A ``create_ticket`` or ``create_analysis_ticket`` action (PRD F5).
    Other fields are refused: the PM agent does not set the owner, an
    approval, or a gate."""

    model_config = pydantic.ConfigDict(extra='forbid')

    action: typing.Literal['create_ticket', 'create_analysis_ticket']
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
    #: The spec that the ticket serves: the id of a document of the
    #: initiative, its version, and the part of it.
    document: str | None = None
    version: int | None = None
    part: str | None = None
    reason: str = pydantic.Field(min_length=1, max_length=4000)

    @pydantic.field_validator('assignee', 'document', 'part')
    @classmethod
    def _blank(cls, value: str | None) -> str | None:
        return (value or '').strip() or None


def _refusal(action: Row, initiative: Row | None) -> str | None:
    """Why Imbi refuses the action, or None."""
    kind = str(action.get('action'))
    if kind in LATER:
        return f'Imbi does not apply {kind} actions yet'
    if kind not in KINDS:
        return (
            f'{kind!r} is not an action of the PM agent. It cannot change '
            'an approval or a limit, pass a gate, answer a request, or act '
            'as a person (PRD section H)'
        )
    if initiative is None:
        return 'The daily pass makes no tickets: a wake of one initiative does'
    try:
        new = NewTicket.model_validate(action)
    except pydantic.ValidationError as e:
        return '; '.join(
            f'{".".join(map(str, error["loc"]))}: {error["msg"]}'
            for error in e.errors(include_url=False)
        )
    if new.action == 'create_analysis_ticket' and (
        new.assignee is None or '@' in new.assignee
    ):
        return 'An analysis ticket goes to an agent'
    if new.action == 'create_analysis_ticket' and _split(new.projects):
        # It skips the process, so it has no gates. With no projects,
        # the runner clones no repository and the agent gets no grant
        # that is scoped to a project.
        return 'An analysis ticket has no projects: it only reads'
    if new.action == 'create_ticket' and initiative['waits_on']:
        return WAITS_ON
    return None


_INITIATIVE: typing.LiteralString = (
    'SELECT i.id, i.key, i.roles, i.approval, i.created_by,'
    ' i.propose_only OR coalesce(p.propose_only, TRUE) AS propose_only,'
    ' EXISTS (SELECT 1 FROM tickets.initiative_dependencies AS d'
    ' JOIN tickets.initiatives AS o ON o.id = d.depends_on_id'
    " WHERE d.initiative_id = i.id AND o.status = 'active') AS waits_on"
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
        await cursor.execute(_INITIATIVE, (org_id, initiative_id))
        return await cursor.fetchone()


def waits(initiative: Row) -> bool:
    """Whether a proposal for the initiative waits for a decision: it
    has an approver, or propose only is on (PRD F4, H4)."""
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
) -> Row | None:
    """Mark the claim done, and store its actions as a proposal, in one
    transaction. Return the proposal. None: no actions.

    Raises:
        ClaimNotOpen: The organization has no such open claim.

    """
    async with db.pool.connection() as conn, conn.transaction():
        await relational.lock_organization_shared(conn, org_id)
        done = await pm_claims.done(conn, org_id, claim_id)
        if done is None:
            raise ClaimNotOpen(str(claim_id))
        if not actions:
            return None
        initiative = await _initiative(conn, org_id, done.initiative_id)
        checked = [
            {
                'action': action,
                'state': 'refused' if reason else 'pending',
                'reason': reason,
                'ticket': None,
            }
            for action in actions
            for reason in [_refusal(action, initiative)]
        ]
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
            return await cursor.fetchone()


async def list_for(
    db: graph.Graph,
    org_id: str,
    initiative_id: uuid.UUID,
    limit: int,
    before: tuple[datetime.datetime, uuid.UUID] | None,
) -> list[Row]:
    """Return the proposals of the initiative, newest first."""
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(
            'SELECT * FROM tickets.initiative_proposals'
            ' WHERE organization_id = %s AND initiative_id = %s'
            ' AND (created_at, id) < (%s, %s)'
            ' ORDER BY created_at DESC, id DESC LIMIT %s',
            (org_id, initiative_id, *(before or initiatives.NEWEST), limit),
        )
        return await cursor.fetchall()


async def decide(
    db: graph.Graph,
    org_id: str,
    initiative_id: uuid.UUID,
    proposal_id: uuid.UUID,
    by: str,
    *,
    accept: bool,
) -> Row | None:
    """Accept or reject a pending proposal for the person ``by``. A
    rejected proposal's pending actions become ``rejected``. Return the
    proposal; the caller applies an accepted one. None: no such
    proposal.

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
        if not accept:
            for item in actions:
                if item['state'] == 'pending':
                    item['state'] = 'rejected'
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
    cleared: frozenset[int] = frozenset(),
) -> Row:
    """Apply the pending actions of the proposal, except the indexes in
    ``cleared``, in order. Save the result of each action when it is
    done. Return the proposal with the result of each action.

    ponytail: the actions apply after the decision commits. When imbi-api
    stops between two actions, the actions that are not done stay
    ``pending`` in an applied proposal; the idempotency keys make a retry
    safe if one is added (#1620).
    """
    async with db.pool.connection() as conn:
        initiative = await _initiative(conn, org_id, proposal['initiative_id'])
    if initiative is None:  # pragma: no cover - the rows go with it
        return proposal
    actions: list[Row] = proposal['actions']
    made: dict[int, str] = {}
    for index, item in enumerate(actions):
        if item['state'] != 'pending':
            continue
        if index in cleared:
            item['state'] = 'cleared'
        elif (
            item['action'].get('action') == 'create_ticket'
            and initiative['waits_on']
        ):
            # The initiative can start to wait after the record.
            item.update(state='refused', reason=WAITS_ON)
        else:
            try:
                made[index] = item['ticket'] = await _make(
                    db,
                    store,
                    org_slug,
                    org_id,
                    initiative,
                    proposal,
                    item,
                    made,
                )
                item['state'] = 'applied'
            except _Failed as e:
                item.update(state='failed', reason=str(e))
        proposal = await _save(db, org_id, proposal, actions)
    return proposal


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


def idempotency_key(initiative_id: uuid.UUID, new: NewTicket) -> str:
    """The key of the ticket of an action (PRD F6): the initiative, the
    document, its version, and the action. The same work for the same
    version of a spec makes one ticket."""
    basis = [
        str(initiative_id),
        new.document,
        new.version,
        new.action,
        ' '.join((new.part or new.title).casefold().split()),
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
    item: Row,
    made: dict[int, str],
) -> str:
    """Make the ticket of an action. Return its short id, or the short
    id of the ticket that its key made before.

    Raises:
        _Failed: Imbi refused the ticket, with why.

    """
    new = NewTicket.model_validate(item['action'])
    analysis = new.action == 'create_analysis_ticket'
    kind = (
        ticket_store.PM_ANALYSIS_ORIGIN if analysis else ticket_store.PM_ORIGIN
    )
    origin = tickets_api.TaskOrigin(
        kind,
        str(initiative['id']),
        {
            'kind': kind,
            'initiative': initiative['key'],
            'proposal': str(proposal['id']),
        },
    )
    key = idempotency_key(initiative['id'], new)
    projects = _split(new.projects)
    person = new.assignee is None or '@' in new.assignee
    try:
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
            tickets.Actor(
                'system', proposal['proposed_by'], 'api', wakes_pm=False
            ),
            hidden=analysis,
        )
    except pydantic.ValidationError as e:
        raise _Failed(str(e.errors(include_url=False)[0]['msg'])) from e
    except fastapi.HTTPException as e:
        raise _Failed(str(e.detail)) from e
    return str(task['short_id'])
